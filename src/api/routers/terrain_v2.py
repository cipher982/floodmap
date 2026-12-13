from __future__ import annotations

from pathlib import Path
from threading import Lock

import httpx
import numpy as np
from cachetools import TTLCache
from config import (
    BIRMINGHAM_HAND_COG_PATH,
    BIRMINGHAM_HAND_DATASET_VERSION,
    IS_DEVELOPMENT,
    TERRAIN_CACHE_MAX_BYTES,
    TERRAIN_CACHE_PRUNE_INTERVAL_SECONDS,
    TERRAIN_CACHE_WRITE_THROUGH,
    TERRAIN_MANIFEST_PATH,
    TERRAIN_REMOTE_BASE_URL,
    TERRAIN_REMOTE_DATASET_VERSION,
    TERRAIN_SAMPLE_CACHE_ZOOM,
    TERRAIN_TILE_CACHE_DIR,
)
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi import Path as PathParam
from pydantic import ValidationError
from terrain import (
    U16_NODATA,
    U16_TILE_BYTES,
    TerrainBatchRequest,
    TerrainLayer,
    TerrainManifest,
    TerrainRegion,
    TerrainTileRequest,
    empty_u16_tile,
    lonlat_to_tile_pixel,
    maybe_compress,
    serialize_terrain_batch,
    terrain_tile_headers,
)
from terrain_cache import TerrainTileCache
from terrain_cog import render_cog_tile_with_cache, sample_cog_point, tile_bbox_lonlat
from terrain_manifest import (
    build_builtin_hand_manifest,
    load_terrain_manifest_from_path,
)

router = APIRouter(prefix="/api/v2/terrain", tags=["terrain-v2"])
terrain_tile_cache = TerrainTileCache(TERRAIN_TILE_CACHE_DIR)
REMOTE_TIMEOUT_SECONDS = 30.0
# Bound each worker to 64 MiB of terrain payloads, without a second disk cache.
_remote_tiles = TTLCache(maxsize=512, ttl=86400)
_remote_tiles_lock = Lock()


def remote_terrain_enabled(layer: str) -> bool:
    return bool(TERRAIN_REMOTE_BASE_URL) and layer == "hand"


def remote_terrain_url(path: str, query_string: bytes = b"") -> str:
    url = f"{TERRAIN_REMOTE_BASE_URL.rstrip('/')}{path}"
    if query_string:
        url = f"{url}?{query_string.decode('utf-8')}"
    return url


def create_remote_client() -> httpx.Client:
    # Sync endpoints run in worker threads and share one connection pool per process.
    return httpx.Client(timeout=REMOTE_TIMEOUT_SECONDS, follow_redirects=True)


def tile_encoding(header: str) -> str:
    # Send a single supported coding. The origin checks substrings and ignores q=0.
    choices = {}
    for token in header.lower().split(","):
        name, _, params = token.strip().partition(";")
        name = name.strip()
        if name not in ("br", "gzip", "identity"):
            continue
        try:
            weight = float(params.strip().removeprefix("q=")) if params else 1
        except ValueError:
            continue
        if 0 < weight <= 1:
            choices[name] = weight
    return (
        max(("br", "gzip", "identity"), key=lambda k: choices.get(k, 0))
        if choices
        else "identity"
    )


def proxy_remote_terrain(path: str, request: Request) -> Response:
    is_tile = path.endswith(".u16")
    encoding = (
        tile_encoding(request.headers.get("accept-encoding", ""))
        if is_tile
        else "identity"
    )
    headers = {
        "accept": request.headers.get("accept", "*/*"),
        "accept-encoding": encoding,
    }
    url = remote_terrain_url(path, request.scope.get("query_string", b""))
    key = (url, encoding)
    if is_tile:
        with _remote_tiles_lock:
            cached = _remote_tiles.get(key)
        if cached is not None:
            body, saved_headers = cached
            return Response(
                content=body, headers={**saved_headers, "X-Terrain-Proxy": "memory"}
            )
    try:
        with request.app.state.terrain_client.stream(
            "GET", url, headers=headers
        ) as remote:
            # Preserve the stored Brotli bytes across both network hops.
            payload = b"".join(remote.iter_raw())
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503, detail="Remote terrain service unavailable"
        ) from exc

    passthrough_headers = {
        key: value
        for key, value in remote.headers.items()
        if key.lower()
        in {
            "cache-control",
            "content-type",
            "content-encoding",
            "etag",
            "vary",
            "x-cache",
            "x-terrain-data-status",
            "x-terrain-dataset-version",
            "x-terrain-layer",
            "x-terrain-render-ms",
            "x-terrain-source",
        }
    }
    passthrough_headers["Access-Control-Allow-Origin"] = "*"
    if is_tile:
        passthrough_headers["vary"] = "Accept-Encoding"
        # Apply the public site's cache policy only to confirmed, versioned data.
        if (
            not IS_DEVELOPMENT
            and remote.status_code == 200
            and 0 < len(payload) <= U16_TILE_BYTES
            and TERRAIN_REMOTE_DATASET_VERSION
            and remote.headers.get("x-terrain-dataset-version")
            == TERRAIN_REMOTE_DATASET_VERSION
            and remote.headers.get("x-terrain-data-status") == "ok"
            and remote.headers.get("x-terrain-source") == "persistent-cache"
        ):
            passthrough_headers["cache-control"] = "public, max-age=86400"
            with _remote_tiles_lock:
                _remote_tiles[key] = (payload, passthrough_headers.copy())
    passthrough_headers["X-Terrain-Proxy"] = "remote"
    return Response(
        content=payload,
        status_code=remote.status_code,
        media_type=remote.headers.get("content-type"),
        headers=passthrough_headers,
    )


def write_through_tile_cache(
    layer: str, dataset_version: str, z: int, x: int, y: int, payload: bytes
) -> None:
    terrain_tile_cache.write_tile(layer, dataset_version, z, x, y, payload, "ok")
    terrain_tile_cache.maybe_prune_to_size(
        TERRAIN_CACHE_MAX_BYTES,
        layer,
        dataset_version,
        min_interval_seconds=TERRAIN_CACHE_PRUNE_INTERVAL_SECONDS,
    )


def get_terrain_manifest() -> TerrainManifest:
    manifest = load_terrain_manifest_from_path(TERRAIN_MANIFEST_PATH)
    if manifest is not None:
        return manifest
    return build_builtin_hand_manifest(
        dataset_version=BIRMINGHAM_HAND_DATASET_VERSION,
        source_path=BIRMINGHAM_HAND_COG_PATH,
    )


def require_layer(
    manifest: TerrainManifest, layer: str, dataset_version: str
) -> TerrainLayer:
    if dataset_version != manifest.dataset_version:
        raise HTTPException(status_code=404, detail="Unknown terrain dataset version")
    terrain_layer = manifest.layers.get(layer)
    if terrain_layer is None:
        raise HTTPException(status_code=404, detail="Unknown terrain layer")
    return terrain_layer


def require_region_source_path(
    manifest: TerrainManifest, layer: str, region: TerrainRegion
) -> Path:
    source_url = region.url
    path = Path(source_url.removeprefix("file://"))
    if not path.exists():
        raise HTTPException(
            status_code=503,
            detail=f"Terrain source is not built for {region.id}",
            headers=terrain_tile_headers(
                dataset_version=manifest.dataset_version,
                layer=layer,
                source="manifest",
                cache_status="MISS",
                data_status="build-miss",
            ),
        )
    return path


def outside_coverage(layer: str, dataset_version: str) -> HTTPException:
    return HTTPException(
        status_code=404,
        detail="Tile outside terrain coverage",
        headers=terrain_tile_headers(
            dataset_version=dataset_version,
            layer=layer,
            source="manifest",
            cache_status="MISS",
            data_status="build-miss",
        ),
    )


def regions_for_tile(
    manifest: TerrainManifest, layer: str, z: int, x: int, y: int
) -> list[TerrainRegion]:
    bbox = tile_bbox_lonlat(z, x, y)
    regions = manifest.find_regions_for_bbox(layer, bbox)
    if not regions:
        raise outside_coverage(layer, manifest.dataset_version)
    return regions


def regions_for_point(
    manifest: TerrainManifest, layer: str, lon: float, lat: float
) -> list[TerrainRegion]:
    terrain_layer = manifest.layers.get(layer)
    if terrain_layer is None:
        return []
    return [region for region in terrain_layer.regions if region.contains(lon, lat)]


def render_regions_tile(
    manifest: TerrainManifest,
    layer: str,
    regions: list[TerrainRegion],
    z: int,
    x: int,
    y: int,
) -> tuple[bytes, str, float]:
    """Render a tile from all intersecting regions.

    Manifest order is priority order: earlier regions win for overlapping valid
    cells, later regions fill only nodata cells. This keeps cache keys region
    agnostic while avoiding empty seams on tiles crossing region boundaries.
    """
    mosaic: np.ndarray | None = None
    cache_statuses: list[str] = []
    elapsed_total_ms = 0.0
    encoding = manifest.layers[layer].encoding

    for region in regions:
        source_path = require_region_source_path(manifest, layer, region)
        payload, cache_status, elapsed_ms = render_cog_tile_with_cache(
            source_path, z, x, y, encoding
        )
        values = np.frombuffer(payload, dtype=np.uint16).reshape((256, 256)).copy()
        cache_statuses.append(cache_status)
        elapsed_total_ms += elapsed_ms
        if mosaic is None:
            mosaic = values
            continue
        fill_mask = (mosaic == U16_NODATA) & (values != U16_NODATA)
        mosaic[fill_mask] = values[fill_mask]

    if mosaic is None:
        return empty_u16_tile(), "MISS", elapsed_total_ms
    cache_status = (
        "HIT" if cache_statuses and all(s == "HIT" for s in cache_statuses) else "MISS"
    )
    return (
        mosaic.astype(np.uint16, copy=False).tobytes(),
        cache_status,
        elapsed_total_ms,
    )


def renderer_unavailable(
    layer: str, dataset_version: str, detail: str
) -> HTTPException:
    safe_detail = (
        "Terrain renderer unavailable" if ("/" in detail or "\\" in detail) else detail
    )
    return HTTPException(
        status_code=503,
        detail=safe_detail,
        headers=terrain_tile_headers(
            dataset_version=dataset_version,
            layer=layer,
            source="dynamic-cog",
            cache_status="MISS",
            data_status="build-miss",
        ),
    )


def sample_cached_tile(
    layer: str, dataset_version: str, lat: float, lng: float
) -> tuple[bool, int | None]:
    tile_x, tile_y, pixel_x, pixel_y = lonlat_to_tile_pixel(
        lng, lat, TERRAIN_SAMPLE_CACHE_ZOOM
    )
    cached = terrain_tile_cache.read_raw_tile(
        layer, dataset_version, TERRAIN_SAMPLE_CACHE_ZOOM, tile_x, tile_y
    )
    if cached is None:
        return False, None
    values = np.frombuffer(cached.payload, dtype=np.uint16).reshape((256, 256))
    value = int(values[pixel_y, pixel_x])
    return True, None if value == int(U16_NODATA) else value


@router.get("/{layer}/{dataset_version}/{z}/{x}/{y}.u16")
def get_terrain_tile(
    layer: str,
    dataset_version: str,
    request: Request,
    z: int = PathParam(..., ge=0, le=22),
    x: int = PathParam(..., ge=0),
    y: int = PathParam(..., ge=0),
):
    if remote_terrain_enabled(layer):
        return proxy_remote_terrain(
            f"/api/v2/terrain/{layer}/{dataset_version}/{z}/{x}/{y}.u16",
            request,
        )

    try:
        TerrainTileRequest(z=z, x=x, y=y)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422, detail=exc.errors(include_context=False)
        ) from exc
    manifest = get_terrain_manifest()
    require_layer(manifest, layer, dataset_version)
    tile_regions = regions_for_tile(manifest, layer, z, x, y)
    accept_encoding = request.headers.get("accept-encoding", "")

    cached = terrain_tile_cache.read_tile(
        layer, dataset_version, z, x, y, accept_encoding
    )
    if cached is not None:
        headers = terrain_tile_headers(
            dataset_version=dataset_version,
            layer=layer,
            source="persistent-cache",
            cache_status="HIT",
            data_status=cached.data_status,
            content_encoding=cached.content_encoding,
        )
        return Response(
            content=cached.payload,
            media_type="application/octet-stream",
            headers=headers,
        )

    try:
        payload, cache_status, elapsed_ms = render_regions_tile(
            manifest, layer, tile_regions, z, x, y
        )
    except RuntimeError as exc:
        raise renderer_unavailable(layer, dataset_version, str(exc)) from exc
    values = np.frombuffer(payload, dtype=np.uint16)
    data_status = "source-nodata" if np.all(values == U16_NODATA) else "ok"
    if TERRAIN_CACHE_WRITE_THROUGH and data_status != "source-nodata":
        write_through_tile_cache(layer, dataset_version, z, x, y, payload)
    response_payload, content_encoding = maybe_compress(payload, accept_encoding)
    headers = terrain_tile_headers(
        dataset_version=dataset_version,
        layer=layer,
        source="dynamic-cog",
        cache_status=cache_status,
        data_status=data_status,
        content_encoding=content_encoding,
    )
    headers["X-Terrain-Render-Ms"] = str(round(elapsed_ms, 2))
    return Response(
        content=response_payload,
        media_type="application/octet-stream",
        headers=headers,
    )


@router.post("/{layer}/{dataset_version}/batch.u16")
def get_terrain_tile_batch(
    layer: str,
    dataset_version: str,
    request: Request,
    batch_request: TerrainBatchRequest,
):
    manifest = get_terrain_manifest()
    require_layer(manifest, layer, dataset_version)

    unique_tiles = batch_request.unique_tiles()
    tile_payloads: list[bytes] = []
    cache_statuses: list[str] = []
    try:
        for tile in unique_tiles:
            tile_regions = regions_for_tile(manifest, layer, tile.z, tile.x, tile.y)
            cached = terrain_tile_cache.read_raw_tile(
                layer, dataset_version, tile.z, tile.x, tile.y
            )
            if cached is not None:
                tile_payloads.append(cached.payload)
                cache_statuses.append("HIT")
                continue

            tile_payload, _, _ = render_regions_tile(
                manifest, layer, tile_regions, tile.z, tile.x, tile.y
            )
            values = np.frombuffer(tile_payload, dtype=np.uint16)
            data_status = "source-nodata" if np.all(values == U16_NODATA) else "ok"
            if TERRAIN_CACHE_WRITE_THROUGH and data_status != "source-nodata":
                write_through_tile_cache(
                    layer,
                    dataset_version,
                    tile.z,
                    tile.x,
                    tile.y,
                    tile_payload,
                )
            tile_payloads.append(tile_payload)
            cache_statuses.append("MISS")
    except RuntimeError as exc:
        raise renderer_unavailable(layer, dataset_version, str(exc)) from exc
    payload = serialize_terrain_batch(unique_tiles, tile_payloads)
    accept_encoding = request.headers.get("accept-encoding", "")
    response_payload, content_encoding = maybe_compress(payload, accept_encoding)
    all_cache_hit = cache_statuses and all(status == "HIT" for status in cache_statuses)
    headers = terrain_tile_headers(
        dataset_version=dataset_version,
        layer=layer,
        source="persistent-cache-batch" if all_cache_hit else "dynamic-cog-batch",
        cache_status="HIT" if all_cache_hit else "MISS",
        content_encoding=content_encoding,
    )
    headers["X-Tile-Count"] = str(len(unique_tiles))
    return Response(
        content=response_payload,
        media_type="application/octet-stream",
        headers=headers,
    )


@router.get("/{layer}/metadata")
def get_terrain_metadata(layer: str, request: Request):
    if remote_terrain_enabled(layer):
        return proxy_remote_terrain(f"/api/v2/terrain/{layer}/metadata", request)
    manifest = get_terrain_manifest()
    terrain_layer = manifest.layers.get(layer)
    if terrain_layer is None:
        raise HTTPException(status_code=404, detail="Unknown terrain layer")
    return {
        "schema_version": manifest.schema_version,
        "dataset_version": manifest.dataset_version,
        "layer": layer,
        "encoding": terrain_layer.encoding,
        "nodata": terrain_layer.nodata,
        "regions": [
            region.model_dump(exclude={"url"}) for region in terrain_layer.regions
        ],
        "tile_template": f"/api/v2/terrain/{layer}/{manifest.dataset_version}/{{z}}/{{x}}/{{y}}.u16",
        "batch_template": f"/api/v2/terrain/{layer}/{manifest.dataset_version}/batch.u16",
    }


@router.get("/{layer}/sample")
def sample_terrain(layer: str, request: Request, lat: float, lng: float):
    if remote_terrain_enabled(layer):
        return proxy_remote_terrain(f"/api/v2/terrain/{layer}/sample", request)

    manifest = get_terrain_manifest()
    terrain_layer = manifest.layers.get(layer)
    if terrain_layer is None:
        raise HTTPException(status_code=404, detail="Unknown terrain layer")
    regions = regions_for_point(manifest, layer, lng, lat)
    if not regions:
        raise HTTPException(status_code=404, detail="Point outside terrain coverage")

    source_errors: list[Exception] = []
    for region in regions:
        try:
            source_path = require_region_source_path(manifest, layer, region)
            value = sample_cog_point(source_path, lon=lng, lat=lat)
        except HTTPException as exc:
            if exc.status_code != 503:
                raise
            source_errors.append(exc)
            continue
        except RuntimeError as exc:
            source_errors.append(exc)
            continue

        if value is None:
            continue

        height_m = value / 10.0
        return {
            "latitude": lat,
            "longitude": lng,
            "height_m": round(height_m, 2),
            "height_ft": round(height_m * 3.28084, 1),
            "encoding": terrain_layer.encoding,
            "dataset_version": manifest.dataset_version,
            "region": region.id,
            "sample_source": "source-cog",
        }

    if source_errors:
        has_cached_tile, value = sample_cached_tile(
            layer, manifest.dataset_version, lat, lng
        )
        if has_cached_tile and value is not None:
            height_m = value / 10.0
            return {
                "latitude": lat,
                "longitude": lng,
                "height_m": round(height_m, 2),
                "height_ft": round(height_m * 3.28084, 1),
                "encoding": terrain_layer.encoding,
                "dataset_version": manifest.dataset_version,
                "region": regions[0].id,
                "sample_source": f"persistent-cache-z{TERRAIN_SAMPLE_CACHE_ZOOM}",
            }
        if has_cached_tile:
            raise HTTPException(status_code=404, detail="Point has no terrain data")
        runtime_error = next(
            (error for error in source_errors if isinstance(error, RuntimeError)), None
        )
        if runtime_error is not None:
            raise renderer_unavailable(
                layer, manifest.dataset_version, str(runtime_error)
            ) from runtime_error
        raise source_errors[0]

    raise HTTPException(status_code=404, detail="Point has no terrain data")
