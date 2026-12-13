import gzip

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from routers import terrain_v2


@pytest.mark.parametrize(
    ("accept", "coding", "status"),
    [
        ("gzip, br", "br", "ok"),
        ("br;q=0, gzip", "gzip", "ok"),
        ("identity", "identity", "ok"),
        ("gzip", "gzip", "build-miss"),
        ("gzip", "gzip", "source-nodata"),
    ],
)
def test_remote_tile(monkeypatch, accept, coding, status):
    import brotli

    monkeypatch.setattr(
        terrain_v2, "_remote_tiles", terrain_v2.TTLCache(maxsize=2, ttl=60)
    )
    raw = bytes(range(256)) * 512
    body = {"br": brotli.compress(raw), "gzip": gzip.compress(raw), "identity": raw}[
        coding
    ]

    def origin(request):
        assert request.headers["accept-encoding"] == coding
        assert request.url.query == b"v=1"
        headers = {
            "X-Terrain-Data-Status": status,
            "X-Terrain-Source": "persistent-cache",
            "X-Terrain-Dataset-Version": "v1",
            "Cache-Control": "no-store",
        }
        if coding != "identity":
            headers["Content-Encoding"] = coding
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(body))

    monkeypatch.setattr(terrain_v2, "TERRAIN_REMOTE_BASE_URL", "https://example.org")
    monkeypatch.setattr(terrain_v2, "TERRAIN_REMOTE_DATASET_VERSION", "v1")
    monkeypatch.setattr(terrain_v2, "IS_DEVELOPMENT", False)
    app = FastAPI()
    app.include_router(terrain_v2.router)
    with (
        httpx.Client(transport=httpx.MockTransport(origin)) as upstream,
        TestClient(app) as client,
    ):
        app.state.terrain_client = upstream
        response = client.get(
            "/api/v2/terrain/hand/v1/1/0/0.u16?v=1", headers={"Accept-Encoding": accept}
        )
        repeat = client.get(
            "/api/v2/terrain/hand/v1/1/0/0.u16?v=1", headers={"Accept-Encoding": accept}
        )
        assert repeat.content == raw
        assert repeat.headers["x-terrain-proxy"] == (
            "memory" if status == "ok" else "remote"
        )
    assert response.content == raw
    assert int(response.headers["content-length"]) == len(body)
    assert response.headers["vary"] == "Accept-Encoding"
    assert response.headers["cache-control"] == (
        "public, max-age=86400" if status == "ok" else "no-store"
    )
