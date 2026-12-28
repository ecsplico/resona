"""Authenticated uploads hold no database connection while their body streams."""
import asyncio

import httpx
import pytest
from fastapi import FastAPI

from resona_api import audio_routes, jobs_routes, listen_prerecorded, testbench_routes
from resona_api.db.engine import engine

MULTIPART = {"Content-Type": "multipart/form-data; boundary=b"}
MULTIPART_HEAD = b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n\r\n'
MULTIPART_TAIL = b"\r\n--b--\r\n"


@pytest.fixture(scope="module")
def upload_app():
    app = FastAPI()
    for module in (jobs_routes, listen_prerecorded, testbench_routes):
        app.include_router(module.router)
    return app


@pytest.fixture(autouse=True)
def short_waits(monkeypatch):
    monkeypatch.setattr(audio_routes, "SYNC_WAIT_SECONDS", 0.0)  # no worker answers /v1/listen
    monkeypatch.setattr(engine.pool, "_timeout", 0.5)  # an exhausted pool fails fast


def _client(app, headers: dict[str, str]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub", headers=headers)


class _StalledUpload:
    """An upload that stops after its first chunk until :meth:`finish`."""

    def __init__(self, client: httpx.AsyncClient, route: str, wav: bytes):
        self._stalled, self._resume = asyncio.Event(), asyncio.Event()
        multipart = route != "/v1/listen"
        first = (MULTIPART_HEAD if multipart else b"") + wav[:100]
        rest = wav[100:] + (MULTIPART_TAIL if multipart else b"")
        headers = MULTIPART if multipart else {"Content-Type": "audio/wav"}

        async def body():
            yield first
            self._stalled.set()  # the route consumed ``first`` and waits for more
            await self._resume.wait()
            yield rest

        self._request = asyncio.create_task(client.post(route, content=body(), headers=headers))

    async def stalled(self) -> None:
        waiting = asyncio.create_task(self._stalled.wait())
        await asyncio.wait({waiting, self._request}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        waiting.cancel()
        assert self._stalled.is_set(), self._request

    async def finish(self) -> httpx.Response:
        self._resume.set()
        return await asyncio.wait_for(self._request, 10)


@pytest.mark.parametrize(("route", "status"), [
    ("/v1/uploads", 201),
    ("/v1/listen", 504),  # stored and queued as a job; no worker takes it
    ("/v1/testbench/items", 201),
])
def test_a_stalled_authenticated_upload_holds_no_connection(
    upload_app, fresh_org, store_settings, client_headers, wav_bytes, route, status,
):
    store_settings(fresh_org, testbench_enabled=True)

    async def scenario():
        async with _client(upload_app, client_headers(fresh_org)) as client:
            upload = _StalledUpload(client, route, wav_bytes)
            await upload.stalled()
            assert engine.pool.checkedout() == 0
            response = await upload.finish()
            assert response.status_code == status, response.text

    asyncio.run(scenario())


def test_more_stalled_uploads_than_pool_connections_leave_other_requests_working(
    upload_app, fresh_org, client_headers, wav_bytes,
):
    async def scenario():
        async with _client(upload_app, client_headers(fresh_org)) as client:
            uploads = []
            for _ in range(engine.pool.size() + engine.pool._max_overflow + 1):
                uploads.append(_StalledUpload(client, "/v1/uploads", wav_bytes))
                await uploads[-1].stalled()
            assert (await client.get("/v1/jobs")).status_code == 200
            responses = await asyncio.gather(*(upload.finish() for upload in uploads))
            assert [r.status_code for r in responses] == [201] * len(uploads)

    asyncio.run(scenario())
