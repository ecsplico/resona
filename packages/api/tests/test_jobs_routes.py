"""Behavioral tests for the client job routes (/v1/uploads, /v1/jobs...)."""

import asyncio
import hashlib
import io
import json
import sqlite3
import uuid
import zipfile
from contextlib import closing
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session, select

from resona_job_core import Candidate, Endpoint, default_settings
from resona_job_core.features import known_features
from resona_api import clock, jobs_routes, listen_prerecorded, releases, storage
from resona_api.admin import approve_worker, enroll_worker, revoke_credential, revoke_worker
from resona_api.releases import hub_release_id
from release_approval import approve_release
from resona_api.auth import hash_token
from resona_api.db.engine import engine
from resona_api.db.models import Credential, Job, JobStatus, Organization, Upload
from resona_api.errors import install_error_handlers

MAC_AUDIO = Candidate(engine="mlx-whisper", model="mlx-community/whisper-large-v3-mlx", accelerator="metal")
DEEPGRAM = Endpoint(id="cloud-asr:deepgram", kind="cloud_asr", model="nova-3")
PDF = b"%PDF-1.4\n% synthetic\n"


@pytest.fixture
def http(test_app):
    with TestClient(test_app) as c:
        yield c


def error_code(response) -> str:
    body = response.json()
    return body.get("error") or body["detail"]["error"]


def upload(http, headers, data, *, name="a.wav", ctype="audio/wav"):
    return http.post("/v1/uploads", files={"file": (name, data, ctype)}, headers=headers)


def submit(http, headers, body, *, key=None):
    return http.post("/v1/jobs", json=body, headers={**headers, "Idempotency-Key": key or uuid.uuid4().hex})


def new_job(http, headers, data, **fields) -> int:
    upload_id = upload(http, headers, data).json()["upload_id"]
    resp = submit(http, headers, {"kind": "audio", "upload_id": upload_id, **fields})
    assert resp.status_code == 202, resp.text
    return resp.json()["job_id"]


def make_worker(org_id, *, capabilities=(MAC_AUDIO,)):
    with Session(engine) as session:
        worker_id, token = enroll_worker(session, "jobs-worker", org_id)
        approve_worker(session, worker_id, private=True,
                       capabilities=[c.model_dump(mode="json") for c in capabilities]
                       ).runtime_version = hub_release_id()
        session.commit()
    approve_release(org_id)
    return worker_id, {"Authorization": f"Bearer {token}", "X-Resona-Worker-Protocol": "1"}


def claim(http, headers, caps=(MAC_AUDIO,)):
    return http.post("/v1/workers/claim?wait=0",
                     json={"capabilities": [c.model_dump(mode="json") for c in caps]}, headers=headers)


def post_result(http, job_id, headers, lease, markdown="# Hallo Welt", raw_markdown=None):
    result = {
        "schema_version": 1, "kind": "audio", "raw_text": "Hallo Welt",
        "markdown": markdown, "provenance": {"stages": []},
    }
    if raw_markdown is not None:
        result["raw_markdown"] = raw_markdown
    body = json.dumps(result).encode()
    return http.post(f"/v1/workers/jobs/{job_id}/result", content=body, headers={
        **headers, "X-Resona-Lease": lease, "Content-Type": "application/json",
        "X-Resona-Result-Sha256": hashlib.sha256(body).hexdigest(),
    })


def storage_id(org_id) -> str:
    with Session(engine) as session:
        return session.get(Organization, org_id).storage_id


def job_row(job_id) -> Job:
    with Session(engine) as session:
        return session.get(Job, job_id)


# ── Roundtrip ────────────────────────────────────────────────────────────────

def test_upload_submit_claim_result_roundtrip(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    up = upload(http, headers, wav_bytes)
    assert up.status_code == 201
    assert up.json()["sha256"] == hashlib.sha256(wav_bytes).hexdigest()
    assert up.json()["size"] == len(wav_bytes)

    resp = submit(http, headers, {"kind": "audio", "upload_id": up.json()["upload_id"]})
    assert resp.status_code == 202
    assert resp.json()["status"] == "pending"
    job_id = resp.json()["job_id"]
    view = http.get(f"/v1/jobs/{job_id}", headers=headers).json()
    assert view["queue_reason"] == "no_capable_worker"
    assert view["private"] is True and view["execution_profile"] == "private-auto"
    assert storage.job_input_path(storage_id(fresh_org), job_id).is_file()
    assert error_code(http.get(f"/v1/jobs/{job_id}/result", headers=headers)) == "not_ready"

    _, worker = make_worker(fresh_org)
    granted = claim(http, worker)
    assert granted.status_code == 200
    claimed = granted.json()
    assert claimed["job_id"] == job_id
    assert claimed["input_sha256"] == hashlib.sha256(wav_bytes).hexdigest()
    snapshot = claimed["execution_snapshot"]
    assert snapshot["candidate"] == MAC_AUDIO.model_dump(mode="json")
    assert snapshot["language"] == "de" and snapshot["policy"]["private"] is True
    downloaded = http.get(f"/v1/workers/jobs/{job_id}/input",
                          headers={**worker, "X-Resona-Lease": claimed["lease_token"]})
    assert downloaded.content == wav_bytes

    assert post_result(http, job_id, worker, claimed["lease_token"]).status_code == 200
    result = http.get(f"/v1/jobs/{job_id}/result", headers=headers)
    assert result.status_code == 200
    assert result.json()["markdown"] == "# Hallo Welt"
    view = http.get(f"/v1/jobs/{job_id}", headers=headers).json()
    assert view["status"] == "completed" and view["result_available"] is True
    assert not storage.job_input_path(storage_id(fresh_org), job_id).exists()


def _heartbeat(http, worker, reported):
    beat = http.post("/v1/workers/heartbeat", headers=worker, json={
        "worker_protocol": 1, "runtime_version": hub_release_id(), "ready": bool(reported),
        "reported_capabilities": [c.model_dump(mode="json") for c in reported],
    })
    assert beat.status_code == 200


def test_queue_reason_waiting_capacity_when_capable_worker_online(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    job_id = new_job(http, headers, wav_bytes)
    _, worker = make_worker(fresh_org)
    _heartbeat(http, worker, [MAC_AUDIO])
    assert http.get(f"/v1/jobs/{job_id}", headers=headers).json()["queue_reason"] == "waiting_capacity"


def test_queue_reason_ignores_approved_tuples_the_worker_does_not_offer(http, fresh_org, client_headers, wav_bytes):
    # An approved CUDA worker started without a GPU heartbeats with no tuples: it cannot
    # claim, so the job waits for another worker (no_capable_worker), not for its capacity.
    headers = client_headers(fresh_org)
    job_id = new_job(http, headers, wav_bytes)
    _, worker = make_worker(fresh_org)
    _heartbeat(http, worker, [])
    assert http.get(f"/v1/jobs/{job_id}", headers=headers).json()["queue_reason"] == "no_capable_worker"
    assert claim(http, worker, caps=()).status_code == 204


# ── Diarization ──────────────────────────────────────────────────────────────

def _beat(http, worker, *, diarize):
    resp = http.post("/v1/workers/heartbeat", headers=worker, json={
        "worker_protocol": 1, "runtime_version": hub_release_id(), "ready": True,
        "reported_capabilities": [MAC_AUDIO.model_dump(mode="json")], "diarize": diarize,
    })
    assert resp.status_code == 200, resp.text


def _claim(http, worker, *, diarize):
    return http.post("/v1/workers/claim?wait=0", headers=worker, json={
        "capabilities": [MAC_AUDIO.model_dump(mode="json")], "diarize": diarize})


def test_diarize_job_waits_for_and_goes_only_to_a_diarizing_worker(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    job_id = new_job(http, headers, wav_bytes, options={"diarize": True})
    assert json.loads(job_row(job_id).execution_snapshot)["options"]["diarize"] is True
    _, worker = make_worker(fresh_org)

    _beat(http, worker, diarize=False)
    assert http.get(f"/v1/jobs/{job_id}", headers=headers).json()["queue_reason"] == "no_capable_worker"
    assert _claim(http, worker, diarize=False).status_code == 204
    row = job_row(job_id)
    assert (row.status, row.attempt, row.worker_id) == (JobStatus.PENDING, 0, None)

    _beat(http, worker, diarize=True)
    assert http.get(f"/v1/jobs/{job_id}", headers=headers).json()["queue_reason"] == "waiting_capacity"
    granted = _claim(http, worker, diarize=True)
    assert granted.status_code == 200 and granted.json()["job_id"] == job_id
    assert granted.json()["execution_snapshot"]["options"]["diarize"] is True


def test_plain_audio_job_snapshot_omits_diarize_and_any_worker_claims_it(http, fresh_org, client_headers, wav_bytes):
    # Workers predating diarize validate options with extra="forbid": a false flag is never sent.
    headers = client_headers(fresh_org)
    job_id = new_job(http, headers, wav_bytes, options={"diarize": False})
    assert "diarize" not in json.loads(job_row(job_id).execution_snapshot)["options"]
    _, worker = make_worker(fresh_org)
    assert _claim(http, worker, diarize=True).json()["job_id"] == job_id


def test_execution_profile_diarize_default_applies_only_when_the_job_leaves_it_out(
        http, fresh_org, client_headers, store_settings, wav_bytes):
    profiles = {name: p.model_dump(mode="json") for name, p in default_settings().execution_profiles.items()}
    profiles["mac-private"]["diarize"] = True
    store_settings(fresh_org, execution_profiles=profiles)
    headers = client_headers(fresh_org)

    def snapshot_options(**fields) -> dict:
        job_id = new_job(http, headers, wav_bytes, execution_profile="mac-private", **fields)
        return json.loads(job_row(job_id).execution_snapshot)["options"]

    assert snapshot_options()["diarize"] is True
    assert snapshot_options(options={"vad_filter": False})["diarize"] is True
    assert "diarize" not in snapshot_options(options={"diarize": False})
    # Other profiles keep the plain default.
    job_id = new_job(http, headers, wav_bytes, execution_profile="private-auto")
    assert "diarize" not in json.loads(job_row(job_id).execution_snapshot)["options"]



def _post_segments(http, job_id, worker, lease, segments):
    result = {"schema_version": 1, "kind": "audio", "raw_text": "Hallo Welt", "markdown": "Hallo Welt",
              "segments": segments, "provenance": {"stages": []}}
    body = json.dumps(result).encode()
    return http.post(f"/v1/workers/jobs/{job_id}/result", content=body, headers={
        **worker, "X-Resona-Lease": lease, "Content-Type": "application/json",
        "X-Resona-Result-Sha256": hashlib.sha256(body).hexdigest(),
    })


def test_result_carries_speaker_only_when_the_worker_sent_one(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    _, worker = make_worker(fresh_org)
    plain = new_job(http, headers, wav_bytes)
    lease = _claim(http, worker, diarize=True).json()["lease_token"]
    assert _post_segments(http, plain, worker, lease, [{"start": 0.0, "end": 1.0, "text": "Hallo"}]).status_code == 200
    assert http.get(f"/v1/jobs/{plain}/result", headers=headers).json()["segments"] == [
        {"start": 0.0, "end": 1.0, "text": "Hallo"}]

    diarized = new_job(http, headers, wav_bytes, options={"diarize": True})
    lease = _claim(http, worker, diarize=True).json()["lease_token"]
    sections = [{"start": 0.0, "end": 1.0, "text": "Hallo", "speaker": 1},
                {"start": 1.0, "end": 2.0, "text": "Welt", "speaker": 2}]
    assert _post_segments(http, diarized, worker, lease, sections).status_code == 200
    assert http.get(f"/v1/jobs/{diarized}/result", headers=headers).json()["segments"] == sections


# ── Release-dependent options ────────────────────────────────────────────────

CUDA_DOC = Candidate(engine="docling", model="docling-standard", accelerator="cuda", ocr_engine="rapidocr")


def _doc_beat(http, worker, *, release, features):
    body = {"worker_protocol": 1, "runtime_version": release, "ready": True,
            "reported_capabilities": [CUDA_DOC.model_dump(mode="json")]}
    if features is not None:
        body["features"] = sorted(features)
    resp = http.post("/v1/workers/heartbeat", headers=worker, json=body)
    assert resp.status_code == 200, resp.text


def _old_release_worker(http, org_id) -> dict:
    """An approved worker on a staged, promoted 0.1.0 release that reports no features."""
    release_id = f"0.1.0+t{uuid.uuid4().hex[:10]}"
    manifest = {
        "release_id": release_id, "created_at": "2026-11-01T10:00:00Z",
        "wheels": [{"name": "resona-worker", "version": release_id, "sha256": "b" * 64}],
        "images": [{"name": "ghcr.io/ecsplico/resona-hub", "digest": "sha256:" + "a" * 64}],
        "models": [], "worker_protocol": 1,
    }
    with Session(engine) as session:
        releases.stage_release(session, json.dumps(manifest).encode())
    approve_release(org_id, release_id=release_id)
    _, headers = make_worker(org_id, capabilities=(CUDA_DOC,))
    _doc_beat(http, headers, release=release_id, features=None)
    return headers


def _doc_job(http, headers, options=None) -> int:
    resp = _submit_document(http, headers, execution_profile="linux-cuda",
                            **({"options": options} if options is not None else {}))
    assert resp.status_code == 202, resp.text
    return resp.json()["job_id"]


def _doc_claim(http, worker):
    resp = http.post("/v1/workers/claim?wait=0", headers=worker,
                     json={"capabilities": [CUDA_DOC.model_dump(mode="json")]})
    return resp.json()["job_id"] if resp.status_code == 200 else None


def test_job_with_an_option_unknown_to_a_worker_release_waits_for_one_that_knows_it(
    http, fresh_org, client_headers
):
    headers = client_headers(fresh_org)
    newer = _doc_job(http, headers, {"remove_repeated_headers": True})  # option added in 0.2.1
    plain = _doc_job(http, headers, {"ocr": "auto"})

    old = _old_release_worker(http, fresh_org)
    view = http.get(f"/v1/jobs/{newer}", headers=headers).json()
    assert (view["status"], view["queue_reason"]) == ("pending", "worker_outdated")
    assert http.get(f"/v1/jobs/{plain}", headers=headers).json()["queue_reason"] == "waiting_capacity"

    assert _doc_claim(http, old) == plain  # the older job is skipped, never touched
    assert _doc_claim(http, old) is None
    row = job_row(newer)
    assert (row.status, row.attempt, row.worker_id) == (JobStatus.PENDING, 0, None)
    assert http.get(f"/v1/jobs/{newer}", headers=headers).json()["queue_reason"] == "worker_outdated"

    _, new = make_worker(fresh_org, capabilities=(CUDA_DOC,))
    _doc_beat(http, new, release=hub_release_id(), features=known_features())
    assert http.get(f"/v1/jobs/{newer}", headers=headers).json()["queue_reason"] == "waiting_capacity"
    assert _doc_claim(http, new) == newer
    later_plain = _doc_job(http, headers)
    assert _doc_claim(http, new) == later_plain


def test_reported_features_decide_over_the_release(http, fresh_org, client_headers):
    # A worker that reports features is judged by them, not by its version.
    headers = client_headers(fresh_org)
    job_id = _doc_job(http, headers, {"remove_repeated_headers": True})
    _, worker = make_worker(fresh_org, capabilities=(CUDA_DOC,))
    _doc_beat(http, worker, release=hub_release_id(), features=known_features() - {"document.remove_repeated_headers"})
    assert http.get(f"/v1/jobs/{job_id}", headers=headers).json()["queue_reason"] == "worker_outdated"
    assert _doc_claim(http, worker) is None
    _doc_beat(http, worker, release=hub_release_id(), features=known_features())
    assert _doc_claim(http, worker) == job_id



def test_result_expires_after_retention(http, fresh_org, client_headers, wav_bytes, monkeypatch):
    headers = client_headers(fresh_org)
    job_id = new_job(http, headers, wav_bytes)
    _, worker = make_worker(fresh_org)
    lease = claim(http, worker).json()["lease_token"]
    assert post_result(http, job_id, worker, lease).status_code == 200
    later = clock.now() + timedelta(hours=25)
    monkeypatch.setattr(clock, "now", lambda: later)
    resp = http.get(f"/v1/jobs/{job_id}/result", headers=headers)
    assert resp.status_code == 410
    assert error_code(resp) == "result_expired"


# ── Idempotency and upload consumption ───────────────────────────────────────

def test_idempotent_replay_returns_same_job_and_changed_body_conflicts(http, fresh_org, client_headers,
                                                                      wav_bytes):
    headers = client_headers(fresh_org)
    upload_id = upload(http, headers, wav_bytes).json()["upload_id"]
    body = {"kind": "audio", "upload_id": upload_id}
    first = submit(http, headers, body, key="key-1")
    replay = submit(http, headers, body, key="key-1")
    assert first.status_code == replay.status_code == 202
    assert replay.json()["job_id"] == first.json()["job_id"]

    changed = submit(http, headers, {**body, "language": "en"}, key="key-1")
    assert changed.status_code == 409
    assert error_code(changed) == "idempotency_conflict"
    assert len(http.get("/v1/jobs", headers=headers).json()["items"]) == 1


def test_replay_after_reupload_of_same_file_returns_same_job(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    first_upload = upload(http, headers, wav_bytes).json()["upload_id"]
    first = submit(http, headers, {"kind": "audio", "upload_id": first_upload}, key="key-2")
    second_upload = upload(http, headers, wav_bytes).json()["upload_id"]
    replay = submit(http, headers, {"kind": "audio", "upload_id": second_upload}, key="key-2")
    assert replay.status_code == 202
    assert replay.json()["job_id"] == first.json()["job_id"]

    other_file = upload(http, headers, wav_bytes + b"\x00\x00").json()["upload_id"]
    conflict = submit(http, headers, {"kind": "audio", "upload_id": other_file}, key="key-2")
    assert conflict.status_code == 409 and error_code(conflict) == "idempotency_conflict"



def test_missing_idempotency_key_is_400(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    upload_id = upload(http, headers, wav_bytes).json()["upload_id"]
    resp = http.post("/v1/jobs", json={"kind": "audio", "upload_id": upload_id}, headers=headers)
    assert resp.status_code == 400
    assert error_code(resp) == "idempotency_key_required"


def test_upload_is_consumed_by_exactly_one_job(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    upload_id = upload(http, headers, wav_bytes).json()["upload_id"]
    assert submit(http, headers, {"kind": "audio", "upload_id": upload_id}).status_code == 202
    second = submit(http, headers, {"kind": "audio", "upload_id": upload_id})
    assert second.status_code == 404
    assert error_code(second) == "upload_not_found"


def _link_upload(http, link, data, *, name="a.wav", ctype="audio/wav"):
    return http.post("/v1/upload-links/upload", files={"file": (name, data, ctype)},
                     headers={link["token_header"]: link["token"]})


def test_upload_link_delivers_one_file_into_the_minting_org(http, fresh_org, org_b, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    link = http.post("/v1/upload-links", headers=headers).json()
    up = _link_upload(http, link, wav_bytes)
    assert up.status_code == 201
    assert up.json()["sha256"] == hashlib.sha256(wav_bytes).hexdigest()

    again = _link_upload(http, link, wav_bytes)
    assert again.status_code == 401 and error_code(again) == "invalid_upload_link"

    other = submit(http, client_headers(org_b), {"kind": "audio", "upload_id": up.json()["upload_id"]})
    assert other.status_code == 404
    assert submit(http, headers, {"kind": "audio", "upload_id": up.json()["upload_id"]}).status_code == 202


def _uploads(org_id) -> list[Upload]:
    with Session(engine) as session:
        return list(session.exec(select(Upload).where(Upload.organization_id == org_id)).all())


def _before_store(monkeypatch, action) -> None:
    """Run ``action`` once, after the next upload was received and before it is stored."""
    store = jobs_routes.store_upload

    def late(*args, **kwargs):
        monkeypatch.setattr(jobs_routes, "store_upload", store)
        action()
        return store(*args, **kwargs)

    monkeypatch.setattr(jobs_routes, "store_upload", late)


@pytest.mark.parametrize("data, status", [(b"\xc3\x28 not media", 415), (b"", 422), (b"RIFF" + b"x" * 5000, 413)])
def test_upload_link_survives_a_rejected_attempt(http, fresh_org, client_headers, wav_bytes, monkeypatch,
                                                 data, status):
    link = http.post("/v1/upload-links", headers=client_headers(fresh_org)).json()
    with monkeypatch.context() as patch:
        if status == 413:
            patch.setattr(jobs_routes, "MAX_UPLOAD_BYTES", 1000)
        assert _link_upload(http, link, data).status_code == status
    assert _uploads(fresh_org) == [] and _upload_files(fresh_org) == []
    assert _link_upload(http, link, wav_bytes).status_code == 201
    assert _link_upload(http, link, wav_bytes).status_code == 401


@pytest.fixture
def short_busy_timeout():
    """Writers give up waiting for the write lock after 50 ms instead of 5 s."""
    def on_checkout(dbapi_connection, _record, _proxy):
        dbapi_connection.execute("PRAGMA busy_timeout=50")

    event.listen(engine, "checkout", on_checkout)
    yield
    event.remove(engine, "checkout", on_checkout)
    engine.dispose()  # pooled connections keep the shortened timeout


def test_upload_link_survives_a_busy_hub(fresh_org, client_headers, wav_bytes, monkeypatch, short_busy_timeout):
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(jobs_routes.router)
    http = TestClient(app)
    link = http.post("/v1/upload-links", headers=client_headers(fresh_org)).json()

    # The lock is taken in the hub's worker thread and released here.
    with closing(sqlite3.connect(engine.url.database, timeout=0, isolation_level=None,
                                 check_same_thread=False)) as holder:
        _before_store(monkeypatch, lambda: holder.execute("BEGIN IMMEDIATE"))
        refused = _link_upload(http, link, wav_bytes)
        assert holder.in_transaction  # the upload got as far as storing the file
    assert refused.status_code == 503 and error_code(refused) == "hub_busy"
    assert _uploads(fresh_org) == [] and _upload_files(fresh_org) == []
    assert _link_upload(http, link, wav_bytes).status_code == 201
    assert _link_upload(http, link, wav_bytes).status_code == 401


class _StalledUpload:
    """An upload whose body stops after ``head`` until :meth:`finish` sends the rest."""

    def __init__(self, client: httpx.AsyncClient, url: str, headers: dict[str, str], head: bytes):
        self._stalled, self._resume, self._rest = asyncio.Event(), asyncio.Event(), b""

        async def body():
            yield head
            self._stalled.set()  # the route consumed ``head`` and waits for more
            await self._resume.wait()
            yield self._rest

        self._request = asyncio.create_task(client.post(url, content=body(), headers=headers))

    async def stalled(self) -> "_StalledUpload":
        waiting = asyncio.create_task(self._stalled.wait())
        await asyncio.wait({waiting, self._request}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        waiting.cancel()
        assert self._stalled.is_set(), self._request
        return self

    async def finish(self, rest: bytes) -> httpx.Response:
        self._rest = rest
        self._resume.set()
        return await asyncio.wait_for(self._request, 10)

    async def disconnect(self) -> None:
        self._request.cancel()
        await asyncio.wait({self._request}, timeout=10)


MULTIPART = {"Content-Type": "multipart/form-data; boundary=b"}
MULTIPART_HEAD = b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n\r\n'
MULTIPART_TAIL = b"\r\n--b--\r\n"


def _async_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub")


def test_upload_link_runs_two_uploads_at_a_time(http, test_app, fresh_org, client_headers, wav_bytes):
    link, other = (http.post("/v1/upload-links", headers=client_headers(fresh_org)).json() for _ in range(2))
    url = "/v1/upload-links/upload"
    token = {link["token_header"]: link["token"]}
    whole = {"files": {"file": ("a.wav", wav_bytes, "audio/wav")}}

    async def scenario():
        async with _async_client(test_app) as client:
            def stall():
                return _StalledUpload(client, url, {**token, **MULTIPART}, MULTIPART_HEAD + wav_bytes).stalled()

            async def refused():
                response = await client.post(url, headers=token, **whole)
                assert response.status_code == 429 and error_code(response) == "upload_link_busy"
                assert response.headers["Retry-After"] == "5"

            first, second = await stall(), await stall()
            await refused()
            elsewhere = await client.post(url, headers={other["token_header"]: other["token"]}, **whole)
            assert elsewhere.status_code == 201  # the limit is per link

            two_files = b"\r\n" + MULTIPART_HEAD + wav_bytes + MULTIPART_TAIL
            assert (await second.finish(two_files)).status_code == 422  # a failed upload frees its slot
            third = await stall()
            await refused()
            await third.disconnect()  # and so does a client that goes away

            retry = await client.post(url, headers=token, **whole)
            assert retry.status_code == 201, retry.text  # while the first attempt still hangs
            late = await first.finish(MULTIPART_TAIL)
            assert late.status_code == 401 and error_code(late) == "invalid_upload_link"

    asyncio.run(scenario())
    assert len(_uploads(fresh_org)) == len(_upload_files(fresh_org)) == 2
    assert jobs_routes._link_uploads == {}


@pytest.mark.parametrize("route", ["/v1/uploads", "/v1/upload-links/upload", "/v1/listen"])
def test_a_stalled_upload_holds_no_database_connection(fresh_org, client_headers, monkeypatch, route):
    app = FastAPI()
    app.include_router(jobs_routes.router)
    app.include_router(listen_prerecorded.router)
    headers = client_headers(fresh_org)
    if route == "/v1/upload-links/upload":
        link = TestClient(app).post("/v1/upload-links", headers=headers).json()
        headers = {link["token_header"]: link["token"]}
    module, name = ((listen_prerecorded, "receive_raw_audio") if route == "/v1/listen"
                    else (jobs_routes, "receive_upload"))
    receive, sessions = getattr(module, name), []

    def recorded(request, session, *args, **kwargs):
        sessions.append(session)
        return receive(request, session, *args, **kwargs)

    monkeypatch.setattr(module, name, recorded)

    async def scenario():
        async with _async_client(app) as client:
            stalled = await _StalledUpload(client, route, {**headers, **MULTIPART}, MULTIPART_HEAD).stalled()
            [session] = sessions
            assert not session.in_transaction()
            assert engine.pool.checkedout() == 0
            assert (await stalled.finish(b"")).status_code in (415, 422)

    asyncio.run(scenario())


def test_concurrent_uploads_with_one_link_store_one_file(http, fresh_org, client_headers, wav_bytes, monkeypatch):
    link = http.post("/v1/upload-links", headers=client_headers(fresh_org)).json()
    rivals = []
    _before_store(monkeypatch, lambda: rivals.append(_link_upload(http, link, wav_bytes)))
    late = _link_upload(http, link, wav_bytes)
    assert [r.status_code for r in rivals] == [201]
    assert late.status_code == 401 and error_code(late) == "invalid_upload_link"
    [row] = _uploads(fresh_org)
    assert row.id == rivals[0].json()["upload_id"]
    assert [path.name for path in _upload_files(fresh_org)] == [f"{row.id}.bin"]


def test_upload_link_revoked_while_uploading_stores_nothing(http, fresh_org, client_headers, wav_bytes, monkeypatch):
    link = http.post("/v1/upload-links", headers=client_headers(fresh_org)).json()

    def revoke():
        with Session(engine) as session:
            cred = session.exec(select(Credential).where(Credential.organization_id == fresh_org)).one()
            revoke_credential(session, cred.id)
            session.commit()

    _before_store(monkeypatch, revoke)
    response = _link_upload(http, link, wav_bytes)
    assert response.status_code == 401 and error_code(response) == "invalid_upload_link"
    assert _uploads(fresh_org) == [] and _upload_files(fresh_org) == []


def test_upload_link_expiring_while_uploading_still_stores(http, fresh_org, client_headers, wav_bytes, monkeypatch):
    link = http.post("/v1/upload-links", headers=client_headers(fresh_org)).json()
    later = clock.now() + jobs_routes.UPLOAD_LINK_TTL + timedelta(seconds=1)
    _before_store(monkeypatch, lambda: monkeypatch.setattr(clock, "now", lambda: later))
    assert _link_upload(http, link, wav_bytes).status_code == 201
    assert _link_upload(http, link, wav_bytes).status_code == 401


def test_failed_directory_sync_leaves_no_upload(http, fresh_org, client_headers, wav_bytes, monkeypatch):
    headers = client_headers(fresh_org)
    renamed = []

    def fail(directory):
        renamed.extend(path.name for path in directory.iterdir())
        raise OSError("sync failed")

    monkeypatch.setattr(storage, "sync_dir", fail)
    with pytest.raises(OSError, match="sync failed"):
        upload(http, headers, wav_bytes)
    assert len(renamed) == 1 and renamed[0].endswith(".bin")  # the failure came after the rename
    assert _uploads(fresh_org) == [] and _upload_files(fresh_org) == []


def test_upload_link_refused_after_expiry_or_credential_revocation(http, fresh_org, client_headers,
                                                                  wav_bytes, monkeypatch):
    headers = client_headers(fresh_org)
    expiring = http.post("/v1/upload-links", headers=headers).json()
    revoked = http.post("/v1/upload-links", headers=headers).json()
    with Session(engine) as session:
        cred = session.exec(select(Credential).where(Credential.organization_id == fresh_org)).one()
        revoke_credential(session, cred.id)
        session.commit()
    assert _link_upload(http, revoked, wav_bytes).status_code == 401

    later = clock.now() + jobs_routes.UPLOAD_LINK_TTL + timedelta(seconds=1)
    monkeypatch.setattr(clock, "now", lambda: later)
    assert _link_upload(http, expiring, wav_bytes).status_code == 401


def test_upload_link_minting_needs_a_client_credential(http, fresh_org, worker_headers, wav_bytes):
    assert http.post("/v1/upload-links").status_code == 401
    assert http.post("/v1/upload-links", headers=worker_headers(fresh_org)).status_code == 403
    assert http.post("/v1/upload-links/upload", files={"file": ("a.wav", wav_bytes, "audio/wav")}).status_code == 401


def test_upload_kind_must_match_job_kind(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    upload_id = upload(http, headers, wav_bytes).json()["upload_id"]
    resp = submit(http, headers, {"kind": "document", "upload_id": upload_id})
    assert resp.status_code == 422


def test_adts_aac_upload_is_admitted_as_audio_job(http, fresh_org, client_headers):
    # The Android app records ADTS (a killed recording stays readable): frame sync 0xFFF1.
    headers = client_headers(fresh_org)
    frame = bytes([0xFF, 0xF1, 0x50, 0x40, 0x0C, 0x9F, 0xFC]) + b"\x00" * 93
    up = upload(http, headers, frame * 20, name="recording.aac", ctype="audio/aac")
    assert up.status_code == 201
    assert submit(http, headers, {"kind": "audio", "upload_id": up.json()["upload_id"]}).status_code == 202


def test_document_upload_is_admitted_as_document_job(http, fresh_org, client_headers):
    headers = client_headers(fresh_org)
    up = upload(http, headers, PDF, name="scan.pdf", ctype="application/pdf")
    assert up.status_code == 201
    resp = submit(http, headers, {"kind": "document", "upload_id": up.json()["upload_id"],
                                  "options": {"languages": ["de"], "ocr": "auto"}})
    assert resp.status_code == 202
    snapshot = json.loads(job_row(resp.json()["job_id"]).execution_snapshot)
    assert snapshot["kind"] == "document"
    assert snapshot["options"] == {"languages": ["de"], "ocr": "auto"}


def _submit_document(http, headers, **fields):
    upload_id = upload(http, headers, PDF, name="scan.pdf", ctype="application/pdf").json()["upload_id"]
    return submit(http, headers, {"kind": "document", "upload_id": upload_id, **fields})


def _snapshot_ocr_engines(resp) -> list[str]:
    snapshot = json.loads(job_row(resp.json()["job_id"]).execution_snapshot)
    return [c["ocr_engine"] for c in snapshot["candidates"]]


@pytest.mark.parametrize(
    "profile, fields",
    [
        ("private-auto", {"options": {"ocr": "off", "image_scale": 2.0}}),
        ("private-auto", {"options": {"ocr": "off", "ocr_min_confidence": 0.6}}),
        ("mac-private", {"options": {"ocr_min_confidence": 0.6}}),
        ("tesseract-cpu", {"options": {"ocr_min_confidence": 0.6}}),
        ("linux-cuda", {"options": {"languages": ["de", "ko"]}}),
        ("linux-cuda", {"language": "ko"}),
    ],
)
def test_document_options_that_no_candidate_can_run_are_rejected_at_submission(
    http, fresh_org, client_headers, store_settings, profile, fields
):
    profiles = {name: p.model_dump(mode="json") for name, p in default_settings().execution_profiles.items()}
    profiles["tesseract-cpu"] = {"document": [{"engine": "docling", "model": "docling-standard",
                                               "accelerator": "cpu", "ocr_engine": "tesseract"}]}
    store_settings(fresh_org, execution_profiles=profiles)
    headers = client_headers(fresh_org)

    resp = _submit_document(http, headers, execution_profile=profile, **fields)

    assert resp.status_code == 422
    assert error_code(resp) == "invalid_options"
    assert http.get("/v1/jobs", headers=headers).json()["items"] == []


def test_confidence_threshold_keeps_only_the_rapidocr_candidate(http, fresh_org, client_headers):
    resp = _submit_document(http, client_headers(fresh_org), execution_profile="private-auto",
                            options={"ocr_min_confidence": 0.6})

    assert resp.status_code == 202
    assert _snapshot_ocr_engines(resp) == ["rapidocr"]


def test_korean_document_is_routed_to_the_ocrmac_candidate(http, fresh_org, client_headers):
    resp = _submit_document(http, client_headers(fresh_org), execution_profile="private-auto",
                            options={"languages": ["ko"]})

    assert resp.status_code == 202
    assert _snapshot_ocr_engines(resp) == ["ocrmac"]


DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_DOCX_MAIN = DOCX_TYPE + ".main+xml"


def _package(parts: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, body in parts.items():
            archive.writestr(name, body)
    return buffer.getvalue()


def _ooxml(main_part: str, main_type: str) -> bytes:
    types = (
        '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        f'<Override PartName="/{main_part}" ContentType="{main_type}"/></Types>'
    )
    return _package({"[Content_Types].xml": types, main_part: "<document/>"})


def _submit_docx(http, headers, **fields):
    up = upload(http, headers, _ooxml("word/document.xml", _DOCX_MAIN), name="brief.docx", ctype=DOCX_TYPE)
    assert up.status_code == 201, up.text
    return submit(http, headers, {"kind": "document", "upload_id": up.json()["upload_id"], **fields})


def test_docx_is_a_document_job_for_every_docling_candidate(http, fresh_org, client_headers):
    # Korean rules out RapidOCR for a PDF; a DOCX runs no OCR, so the RapidOCR candidate still serves it.
    resp = _submit_docx(http, client_headers(fresh_org), execution_profile="linux-cuda", language="ko",
                        options={"ocr": "off"})

    assert resp.status_code == 202, resp.text
    assert _snapshot_ocr_engines(resp) == ["rapidocr"]


@pytest.mark.parametrize(
    "options",
    [{"ocr": "auto"}, {"ocr_engine": "rapidocr"}, {"page_start": 2}, {"page_end": 1}, {"image_scale": 2.0},
     {"ocr_min_confidence": 0.5}],
)
def test_page_and_ocr_options_are_refused_for_docx(http, fresh_org, client_headers, options):
    headers = client_headers(fresh_org)

    resp = _submit_docx(http, headers, execution_profile="private-auto", options=options)

    assert resp.status_code == 422
    assert error_code(resp) == "invalid_options"
    assert "DOCX" in str(resp.json())
    assert http.get("/v1/jobs", headers=headers).json()["items"] == []


@pytest.mark.parametrize(
    "data",
    [
        _ooxml("xl/workbook.xml", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"),
        _ooxml("ppt/presentation.xml",
               "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"),
        _ooxml("word/document.xml", "application/vnd.ms-word.document.macroEnabled.main+xml"),  # .docm
        _package({"mimetype": "application/vnd.oasis.opendocument.text", "content.xml": "<office/>"}),  # .odt
        _package({"word/document.xml": "<document/>"}),  # no [Content_Types].xml
        b"PK\x03\x04" + b"\x00" * 60,  # ZIP magic, no archive
    ],
    ids=["xlsx", "pptx", "docm", "odt", "no-content-types", "truncated"],
)
def test_other_zip_containers_stay_unsupported(http, fresh_org, client_headers, data):
    resp = upload(http, client_headers(fresh_org), data, name="file.bin", ctype="application/octet-stream")

    assert resp.status_code == 415 and error_code(resp) == "unsupported_media"


# ── Form OMR ─────────────────────────────────────────────────────────────────

OMR = Candidate(engine="omr", model="opencv", accelerator="cpu")
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _omr_bundle(**extra: str) -> bytes:
    return _package({"scan.pdf": PDF.decode(), "forms/phq-9/form.json": "{}", **extra})


def _submit_omr(http, headers, data=None, **fields):
    up = upload(http, headers, data or _omr_bundle(), name="job.omr.zip", ctype="application/zip")
    assert up.status_code == 201, up.text
    return submit(http, headers, {"kind": "omr", "upload_id": up.json()["upload_id"], **fields})


def test_omr_bundle_is_an_omr_job_on_the_omr_candidate(http, fresh_org, client_headers):
    headers = client_headers(fresh_org)

    resp = _submit_omr(http, headers, execution_profile="mac-private", options={"forms": ["phq-9"], "pen": "blue"})

    assert resp.status_code == 202, resp.text
    job = job_row(resp.json()["job_id"])
    snapshot = json.loads(job.execution_snapshot)
    assert job.kind == snapshot["kind"] == "omr"
    assert [Candidate.model_validate(c) for c in snapshot["candidates"]] == [OMR]
    assert snapshot["options"]["forms"] == ["phq-9"] and snapshot["options"]["pen"] == "blue"
    assert http.get(f"/v1/jobs/{job.id}", headers=headers).json()["kind"] == "omr"

    _, worker = make_worker(fresh_org, capabilities=(OMR,))
    beat = http.post("/v1/workers/heartbeat", headers=worker, json={
        "worker_protocol": 1, "runtime_version": hub_release_id(), "ready": True,
        "reported_capabilities": [OMR.model_dump(mode="json")], "features": sorted(known_features())})
    assert beat.status_code == 200, beat.text
    assert http.get(f"/v1/jobs/{job.id}", headers=headers).json()["queue_reason"] == "waiting_capacity"
    granted = claim(http, worker, caps=(OMR,))
    assert granted.status_code == 200, granted.text
    assert granted.json()["job_id"] == job.id


def _omr_worker(http, org_id, release: str) -> dict:
    """An approved OMR worker heartbeating ``release``, without approving any release."""
    with Session(engine) as session:
        worker_id, token = enroll_worker(session, "omr-worker", org_id)
        approve_worker(session, worker_id, private=True, capabilities=[OMR.model_dump(mode="json")])
        session.commit()
    worker = {"Authorization": f"Bearer {token}", "X-Resona-Worker-Protocol": "1"}
    beat = http.post("/v1/workers/heartbeat", headers=worker, json={
        "worker_protocol": 1, "runtime_version": release, "ready": True,
        "reported_capabilities": [OMR.model_dump(mode="json")], "features": sorted(known_features())})
    assert beat.status_code == 200, beat.text
    return worker


def test_omr_job_runs_on_a_known_release_without_a_cpu_platform_approval(http, fresh_org, client_headers):
    # The OMR candidate is cpu, but mac-private is evaluated (and approved) on mac-metal only.
    release = approve_release(fresh_org, execution_profiles=["mac-private"], platforms=["mac-metal"])
    headers = client_headers(fresh_org)
    resp = _submit_omr(http, headers, execution_profile="mac-private")
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["job_id"]

    unknown = _omr_worker(http, fresh_org, f"9.9.9+t{uuid.uuid4().hex[:10]}")
    assert http.get(f"/v1/jobs/{job_id}", headers=headers).json()["queue_reason"] == "release_not_approved"
    assert claim(http, unknown, caps=(OMR,)).status_code != 200

    known = _omr_worker(http, fresh_org, release)
    assert http.get(f"/v1/jobs/{job_id}", headers=headers).json()["queue_reason"] == "waiting_capacity"
    granted = claim(http, known, caps=(OMR,))
    assert granted.status_code == 200, granted.text
    assert granted.json()["job_id"] == job_id


def test_numbered_png_scans_make_an_omr_bundle(http, fresh_org, client_headers):
    data = _package({"scan-001.png": "png", "scan-002.png": "png", "forms/a/form.json": "{}"})

    assert _submit_omr(http, client_headers(fresh_org), data).status_code == 202


def test_omr_job_needs_an_omr_candidate_in_its_profile(http, fresh_org, client_headers, store_settings):
    profiles = {name: p.model_dump(mode="json") for name, p in default_settings().execution_profiles.items()}
    profiles["mac-private"]["omr"] = []
    store_settings(fresh_org, execution_profiles=profiles)

    resp = _submit_omr(http, client_headers(fresh_org), execution_profile="mac-private")

    assert resp.status_code == 422 and error_code(resp) == "no_candidates"


@pytest.mark.parametrize(
    "data, kind",
    [(PDF, "omr"), (PNG, "omr"), (_ooxml("word/document.xml", _DOCX_MAIN), "omr"),
     (_omr_bundle(), "document"), (_omr_bundle(), "audio")],
    ids=["pdf-as-omr", "png-as-omr", "docx-as-omr", "bundle-as-document", "bundle-as-audio"],
)
def test_omr_kind_and_bundle_upload_must_match(http, fresh_org, client_headers, data, kind):
    headers = client_headers(fresh_org)
    up = upload(http, headers, data, name="file.bin", ctype="application/octet-stream")
    assert up.status_code == 201, up.text

    resp = submit(http, headers, {"kind": kind, "upload_id": up.json()["upload_id"]})

    assert resp.status_code == 422 and error_code(resp) == "kind_mismatch"


@pytest.mark.parametrize(
    "parts",
    [{"scan.pdf": "x"}, {"forms/a/form.json": "{}"}, {"scan.pdf": "x", "forms/form.json": "{}"},
     {"scan-1.jpg": "x", "forms/a/form.json": "{}"}],
    ids=["no-forms", "no-scan", "form-outside-a-form-dir", "jpeg-scan"],
)
def test_zip_without_the_bundle_layout_is_unsupported(http, fresh_org, client_headers, parts):
    resp = upload(http, client_headers(fresh_org), _package(parts), name="job.zip", ctype="application/zip")

    assert resp.status_code == 415 and error_code(resp) == "unsupported_media"


@pytest.mark.parametrize(
    "options",
    [{"forms": []}, {"forms": ["Not A Slug!"]}, {"pen": "red"}, {"dpi": 50}, {"page_start": 3, "page_end": 2},
     {"weak_below": 1.5}, {"ocr": "off"}],
)
def test_invalid_omr_options_are_rejected(http, fresh_org, client_headers, options):
    headers = client_headers(fresh_org)

    resp = _submit_omr(http, headers, options=options)

    assert resp.status_code == 422 and error_code(resp) == "invalid_options"
    assert http.get("/v1/jobs", headers=headers).json()["items"] == []


# ── Admission policy and settings resolution ─────────────────────────────────

def _cloud_profile_settings():
    profiles = {name: p.model_dump(mode="json") for name, p in default_settings().execution_profiles.items()}
    profiles["cloud"] = {"audio": [{"engine": "deepgram", "model": "nova-3", "accelerator": "external"}],
                         "document": []}
    return profiles


def test_private_job_with_cloud_only_candidate_is_policy_denied(http, fresh_org, client_headers,
                                                                store_settings, wav_bytes):
    store_settings(fresh_org, cloud_enabled=True, endpoints=[DEEPGRAM.model_dump(mode="json")],
                   execution_profiles=_cloud_profile_settings())
    headers = client_headers(fresh_org)
    upload_id = upload(http, headers, wav_bytes).json()["upload_id"]
    denied = submit(http, headers, {"kind": "audio", "upload_id": upload_id, "execution_profile": "cloud"})
    assert denied.status_code == 403
    assert error_code(denied) == "policy_denied"
    assert http.get("/v1/jobs", headers=headers).json()["items"] == []

    allowed = submit(http, headers, {"kind": "audio", "upload_id": upload_id,
                                     "execution_profile": "cloud", "private": False})
    assert allowed.status_code == 202


def test_non_private_job_denied_when_org_cloud_disabled(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    upload_id = upload(http, headers, wav_bytes).json()["upload_id"]
    resp = submit(http, headers, {"kind": "audio", "upload_id": upload_id, "private": False})
    assert resp.status_code == 403
    assert error_code(resp) == "policy_denied"


def test_private_job_with_cloud_llm_postprocess_is_policy_denied(http, fresh_org, client_headers,
                                                                 store_profile, wav_bytes):
    store_profile(fresh_org, "cloud-polish", {
        "name": "cloud-polish", "steps": [{"type": "llm", "model": "gpt-4o-mini", "prompt": "x"}],
    })
    headers = client_headers(fresh_org)
    upload_id = upload(http, headers, wav_bytes).json()["upload_id"]
    resp = submit(http, headers, {"kind": "audio", "upload_id": upload_id, "profile": "cloud-polish"})
    assert resp.status_code == 403
    assert error_code(resp) == "policy_denied"


def test_stored_postprocess_profile_is_snapshotted(http, fresh_org, client_headers, store_profile, wav_bytes):
    store_profile(fresh_org, "dictation", {"name": "dictation", "steps": []})
    revision = store_profile(fresh_org, "dictation", {"name": "dictation", "steps": [
        {"type": "replacements", "rules": [{"pattern": "Komma", "replacement": ","}]},
    ]})
    headers = client_headers(fresh_org)
    job_id = new_job(http, headers, wav_bytes, profile="dictation")
    postprocess = json.loads(job_row(job_id).execution_snapshot)["postprocess"]
    assert postprocess["name"] == "dictation" and postprocess["revision"] == revision
    assert set(postprocess) == {"name", "revision", "sha256"}


LOCAL_LLM = Endpoint(id="local-llm", kind="local_llm", model="qwen-local", url="http://127.0.0.1:9/v1")
SECRET_PROMPT = "Rewrite the dictation of patient Erika Mustermann carefully."


def _llm_profile_job(http, org, client_headers, store_settings, store_profile, wav_bytes) -> int:
    store_settings(org, endpoints=[LOCAL_LLM.model_dump(mode="json")])
    store_profile(org, "polish", {"name": "polish", "steps": [
        {"type": "llm", "name": "polish", "prompt": SECRET_PROMPT, "endpoint": "local-llm"},
    ]})
    return new_job(http, client_headers(org), wav_bytes, profile="polish")


def test_llm_profile_prompt_lives_in_leased_artifact_not_snapshot(http, fresh_org, client_headers,
                                                                 store_settings, store_profile, wav_bytes):
    job_id = _llm_profile_job(http, fresh_org, client_headers, store_settings, store_profile, wav_bytes)
    stored = job_row(job_id).execution_snapshot
    assert SECRET_PROMPT not in stored and "prompt" not in stored
    meta = json.loads(stored)["postprocess"]
    profile_file = storage.postprocess_path(storage_id(fresh_org), job_id)
    assert profile_file.is_file()

    _, worker = make_worker(fresh_org)
    assert error_code(http.get(f"/v1/workers/jobs/{job_id}/postprocess", headers=worker)) == "stale_lease"
    claimed = claim(http, worker).json()
    assert SECRET_PROMPT not in json.dumps(claimed["execution_snapshot"])
    lease = {**worker, "X-Resona-Lease": claimed["lease_token"]}
    resp = http.get(f"/v1/workers/jobs/{job_id}/postprocess", headers={**worker, "X-Resona-Lease": "wrong"})
    assert resp.status_code == 409
    resp = http.get(f"/v1/workers/jobs/{job_id}/postprocess", headers=lease)
    assert resp.status_code == 200
    assert hashlib.sha256(resp.content).hexdigest() == meta["sha256"]
    assert json.loads(resp.content)["steps"][0]["prompt"] == SECRET_PROMPT

    assert post_result(http, job_id, worker, claimed["lease_token"]).status_code == 200
    assert not profile_file.exists()


def test_cancel_removes_postprocess_artifact(http, fresh_org, client_headers, store_settings,
                                             store_profile, wav_bytes):
    job_id = _llm_profile_job(http, fresh_org, client_headers, store_settings, store_profile, wav_bytes)
    profile_file = storage.postprocess_path(storage_id(fresh_org), job_id)
    assert profile_file.is_file()
    resp = http.post(f"/v1/jobs/{job_id}/cancel", headers=client_headers(fresh_org))
    assert resp.json()["status"] == "cancelled"
    assert not profile_file.exists()


def test_job_instructions_live_in_leased_artifact_not_snapshot(http, fresh_org, client_headers,
                                                              store_settings, store_profile, wav_bytes):
    store_settings(fresh_org, endpoints=[LOCAL_LLM.model_dump(mode="json")])
    store_profile(fresh_org, "polish", {"name": "polish", "instructions": "profile default", "steps": [
        {"type": "llm", "name": "polish", "prompt": SECRET_PROMPT, "endpoint": "local-llm"},
    ]})
    secret = "Keep the name Erika Mustermann exactly as written."
    job_id = new_job(http, client_headers(fresh_org), wav_bytes, profile="polish", instructions=f"  {secret}\n")
    stored = job_row(job_id).execution_snapshot
    assert secret not in stored

    document = storage.postprocess_path(storage_id(fresh_org), job_id).read_bytes()
    assert json.loads(document)["instructions"] == secret  # the job's replace the profile's
    assert hashlib.sha256(document).hexdigest() == json.loads(stored)["postprocess"]["sha256"]
    # Workers predating instructions would drop them: the snapshot marks the job for claim-time checks.
    assert json.loads(stored)["postprocess"]["instructions"] is True


@pytest.mark.parametrize("profile", [None, "rules"])
def test_instructions_without_an_llm_step_are_422(http, fresh_org, client_headers, store_profile, wav_bytes,
                                                  profile):
    store_profile(fresh_org, "rules", {"name": "rules", "steps": [
        {"type": "replacements", "rules": [{"pattern": "Komma", "replacement": ","}]},
    ]})
    headers = client_headers(fresh_org)
    upload_id = upload(http, headers, wav_bytes).json()["upload_id"]
    body = {"kind": "audio", "upload_id": upload_id, "instructions": "Keep names."}
    if profile:
        body["profile"] = profile
    resp = submit(http, headers, body)
    assert resp.status_code == 422
    assert error_code(resp) == "invalid_instructions"
    assert http.get("/v1/jobs", headers=headers).json()["items"] == []


def test_unknown_profiles_are_404_and_unapproved_override_422(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    upload_id = upload(http, headers, wav_bytes).json()["upload_id"]
    base = {"kind": "audio", "upload_id": upload_id}
    assert submit(http, headers, {**base, "execution_profile": "nope"}).status_code == 404
    assert submit(http, headers, {**base, "profile": "nope"}).status_code == 404
    assert submit(http, headers, {**base, "engine": "faster-whisper"}).status_code == 422
    assert submit(http, headers, {**base, "options": {"temperature": 1}}).status_code == 422


def test_engine_override_narrows_candidates(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    job_id = new_job(http, headers, wav_bytes, engine="mlx-whisper")
    snapshot = json.loads(job_row(job_id).execution_snapshot)
    assert snapshot["candidates"] == [MAC_AUDIO.model_dump(mode="json")]


def test_settings_change_does_not_alter_existing_job(http, fresh_org, client_headers, store_settings,
                                                     wav_bytes):
    headers = client_headers(fresh_org)
    old = new_job(http, headers, wav_bytes)
    store_settings(fresh_org, language="en")
    new = new_job(http, headers, wav_bytes)
    assert json.loads(job_row(old).execution_snapshot)["language"] == "de"
    assert json.loads(job_row(new).execution_snapshot)["language"] == "en"


# ── Organization isolation ───────────────────────────────────────────────────

def test_other_org_gets_404_and_cannot_list_or_consume(http, fresh_org, client_headers, wav_bytes):
    a = client_headers(fresh_org)
    other = f"org-{uuid.uuid4().hex[:12]}"
    from resona_api.admin import create_organization
    with Session(engine) as session:
        create_organization(session, other)
    b = client_headers(other)

    job_id = new_job(http, a, wav_bytes)
    for method, path in (("GET", f"/v1/jobs/{job_id}"), ("GET", f"/v1/jobs/{job_id}/result"),
                         ("POST", f"/v1/jobs/{job_id}/cancel"), ("DELETE", f"/v1/jobs/{job_id}")):
        resp = http.request(method, path, headers=b)
        assert resp.status_code == 404, (method, path)
    assert http.get("/v1/jobs", headers=b).json()["items"] == []

    foreign_upload = upload(http, a, wav_bytes).json()["upload_id"]
    resp = submit(http, b, {"kind": "audio", "upload_id": foreign_upload})
    assert resp.status_code == 404
    assert job_row(job_id).status == JobStatus.PENDING


# ── Listing ──────────────────────────────────────────────────────────────────

def test_list_is_newest_first_with_cursor_pagination(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    ids = [new_job(http, headers, wav_bytes) for _ in range(3)]
    first = http.get("/v1/jobs?limit=2", headers=headers).json()
    assert [item["job_id"] for item in first["items"]] == [ids[2], ids[1]]
    assert first["next_cursor"]
    second = http.get(f"/v1/jobs?limit=2&cursor={first['next_cursor']}", headers=headers).json()
    assert [item["job_id"] for item in second["items"]] == [ids[0]]
    assert second["next_cursor"] is None
    assert http.get("/v1/jobs?limit=101", headers=headers).status_code == 422
    assert http.get("/v1/jobs?cursor=!!", headers=headers).status_code == 422


# ── Cancel and delete ────────────────────────────────────────────────────────

def test_cancel_pending_job_removes_input(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    job_id = new_job(http, headers, wav_bytes)
    resp = http.post(f"/v1/jobs/{job_id}/cancel", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"
    assert not storage.job_input_path(storage_id(fresh_org), job_id).exists()
    _, worker = make_worker(fresh_org)
    assert claim(http, worker).status_code == 204


def test_cancel_processing_job_fences_lease(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    job_id = new_job(http, headers, wav_bytes)
    _, worker = make_worker(fresh_org)
    lease = claim(http, worker).json()["lease_token"]
    resp = http.post(f"/v1/jobs/{job_id}/cancel", headers=headers)
    assert resp.status_code == 200 and resp.json()["status"] == "processing"
    late = post_result(http, job_id, worker, lease)
    assert late.status_code == 409
    assert error_code(late) == "stale_lease"
    assert job_row(job_id).status != JobStatus.COMPLETED


def test_delete_pending_job_removes_everything_at_once(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    job_id = new_job(http, headers, wav_bytes)

    assert http.delete(f"/v1/jobs/{job_id}", headers=headers).status_code == 204

    assert http.get(f"/v1/jobs/{job_id}", headers=headers).status_code == 404
    assert job_row(job_id) is None
    assert not storage.job_dir(storage_id(fresh_org), job_id).exists()
    _, worker = make_worker(fresh_org)
    assert claim(http, worker).status_code == 204


def test_delete_processing_job_fences_lease_and_denies_reads_immediately(
    http, fresh_org, client_headers, wav_bytes
):
    headers = client_headers(fresh_org)
    job_id = new_job(http, headers, wav_bytes)
    _, worker = make_worker(fresh_org)
    lease = claim(http, worker).json()["lease_token"]
    fenced = {**worker, "X-Resona-Lease": lease}

    assert http.delete(f"/v1/jobs/{job_id}", headers=headers).status_code == 204

    for path in (f"/v1/jobs/{job_id}", f"/v1/jobs/{job_id}/result", f"/v1/jobs/{job_id}/result/markdown"):
        assert http.get(path, headers=headers).status_code == 404, path
    assert http.post(f"/v1/jobs/{job_id}/cancel", headers=headers).status_code == 404
    assert http.delete(f"/v1/jobs/{job_id}", headers=headers).status_code == 404
    assert job_id not in [item["job_id"] for item in http.get("/v1/jobs", headers=headers).json()["items"]]
    assert not storage.job_dir(storage_id(fresh_org), job_id).exists()
    for method, path in (
        ("get", f"/v1/workers/jobs/{job_id}/input"),
        ("post", f"/v1/workers/jobs/{job_id}/heartbeat"),
    ):
        late = getattr(http, method)(path, headers=fenced)
        assert (late.status_code, error_code(late)) == (409, "stale_lease"), path
    late = post_result(http, job_id, worker, lease)
    assert (late.status_code, error_code(late)) == (409, "stale_lease")
    assert job_row(job_id).status == JobStatus.CANCELLED


def test_deleted_job_tombstone_is_purged_once_its_lease_would_have_expired(
    http, fresh_org, client_headers, wav_bytes, monkeypatch
):
    from resona_api import broker

    headers = client_headers(fresh_org)
    job_id = new_job(http, headers, wav_bytes)
    _, worker = make_worker(fresh_org)
    claim(http, worker)
    http.delete(f"/v1/jobs/{job_id}", headers=headers)
    with Session(engine) as session:
        broker.sweep_leases(session)
    assert job_row(job_id) is not None  # lease still live: keep the fence

    later = clock.now() + timedelta(seconds=broker.LEASE_SECONDS + 1)
    monkeypatch.setattr(clock, "now", lambda: later)
    with Session(engine) as session:
        broker.sweep_leases(session)
    assert job_row(job_id) is None


# ── Bounded Markdown reads ───────────────────────────────────────────────────

def _completed_job(http, fresh_org, headers, wav_bytes, markdown, raw_markdown=None):
    job_id = new_job(http, headers, wav_bytes)
    _, worker = make_worker(fresh_org)
    lease = claim(http, worker).json()["lease_token"]
    assert post_result(http, job_id, worker, lease, markdown=markdown,
                       raw_markdown=raw_markdown).status_code == 200
    return job_id


def test_markdown_range_pages_through_the_result(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    markdown = "# Überschrift\n" + "äöü-" * 20_000
    job_id = _completed_job(http, fresh_org, headers, wav_bytes, markdown)

    chunks, offset = [], 0
    while offset is not None:
        page = http.get(f"/v1/jobs/{job_id}/result/markdown", params={"offset": offset}, headers=headers)
        assert page.status_code == 200
        body = page.json()
        assert len(body["text"]) <= jobs_routes.MAX_MARKDOWN_CHUNK_CHARS
        assert body["total_chars"] == len(markdown)
        assert "raw_text" not in body and "segments" not in body
        chunks.append(body["text"])
        offset = body["next_offset"]
    assert len(chunks) == 3
    assert "".join(chunks) == markdown

    small = http.get(f"/v1/jobs/{job_id}/result/markdown", params={"offset": 2, "limit": 5}, headers=headers).json()
    assert (small["text"], small["offset"], small["next_offset"]) == (markdown[2:7], 2, 7)
    assert small["kind"] == "audio"
    past = http.get(f"/v1/jobs/{job_id}/result/markdown", params={"offset": 10**7}, headers=headers).json()
    assert (past["text"], past["next_offset"]) == ("", None)
    assert past["source"] == "markdown"


def test_markdown_range_source_raw_prefers_raw_markdown(http, fresh_org, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    url = "/v1/jobs/{}/result/markdown"
    polished = _completed_job(http, fresh_org, headers, wav_bytes, "# Befund\n", raw_markdown="Kapitel Befund")
    raw = http.get(url.format(polished), params={"source": "raw", "offset": 8}, headers=headers).json()
    assert (raw["text"], raw["total_chars"], raw["source"]) == ("Befund", 14, "raw_markdown")
    final = http.get(url.format(polished), headers=headers).json()
    assert (final["text"], final["source"]) == ("# Befund\n", "markdown")

    unpolished = _completed_job(http, fresh_org, headers, wav_bytes, "nur Text")
    fallback = http.get(url.format(unpolished), params={"source": "raw"}, headers=headers).json()
    assert (fallback["text"], fallback["source"]) == ("nur Text", "markdown")
    bad = http.get(url.format(unpolished), params={"source": "raw_text"}, headers=headers)
    assert bad.status_code == 422


def test_markdown_range_limits_and_states(http, fresh_org, org_b, client_headers, wav_bytes):
    headers = client_headers(fresh_org)
    job_id = _completed_job(http, fresh_org, headers, wav_bytes, "# x")
    pending = new_job(http, headers, wav_bytes)
    not_ready = http.get(f"/v1/jobs/{pending}/result/markdown", headers=headers)
    assert (not_ready.status_code, error_code(not_ready)) == (409, "not_ready")
    too_big = {"limit": jobs_routes.MAX_MARKDOWN_CHUNK_CHARS + 1}
    assert http.get(f"/v1/jobs/{job_id}/result/markdown", params=too_big, headers=headers).status_code == 422
    assert http.get(f"/v1/jobs/{job_id}/result/markdown", params={"offset": -1}, headers=headers).status_code == 422

    other_org = client_headers(org_b)
    assert http.get(f"/v1/jobs/{job_id}/result/markdown", headers=other_org).status_code == 404


# ── Upload validation ────────────────────────────────────────────────────────

def test_oversize_upload_is_413_and_leaves_no_file(http, fresh_org, client_headers, monkeypatch):
    monkeypatch.setattr(jobs_routes, "MAX_UPLOAD_BYTES", 1000)
    headers = client_headers(fresh_org)
    resp = upload(http, headers, b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 5000)
    assert resp.status_code == 413
    assert error_code(resp) == "too_large"
    uploads = storage.org_dir(storage_id(fresh_org)) / "uploads"
    assert not uploads.exists() or list(uploads.iterdir()) == []


def test_chunked_oversize_upload_is_413(http, fresh_org, client_headers, monkeypatch):
    monkeypatch.setattr(jobs_routes, "MAX_UPLOAD_BYTES", 1000)
    boundary = "resona-test-boundary"
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\n"
            f"Content-Type: audio/wav\r\n\r\n").encode()
    tail = f"\r\n--{boundary}--\r\n".encode()

    def body():
        yield head + b"RIFF\x00\x00\x00\x00WAVE"
        for _ in range(10):
            yield b"\x00" * 500
        yield tail

    resp = http.post("/v1/uploads", content=body(), headers={
        **client_headers(fresh_org), "Content-Type": f"multipart/form-data; boundary={boundary}",
    })
    assert resp.status_code == 413


def test_empty_and_unsupported_uploads_are_rejected(http, fresh_org, client_headers):
    headers = client_headers(fresh_org)
    empty = upload(http, headers, b"")
    assert empty.status_code == 422 and error_code(empty) == "empty_upload"
    unsupported = upload(http, headers, b"\x7fELF\x02\x01\x01\x00", name="x", ctype="application/octet-stream")
    assert unsupported.status_code == 415 and error_code(unsupported) == "unsupported_media"


# How a transfer can break off: what follows the file's bytes when the body ends.
TRUNCATED = {
    "mid-file": b"",
    "before-boundary": b"\r\n",
    "inside-boundary": b"\r\n--b",
    "one-hyphen-short": b"\r\n--b-",
    "in-the-next-part": b'\r\n--b\r\nContent-Disposition: form-data; name="note"\r\n\r\nhal',
}


@pytest.mark.parametrize("rest", TRUNCATED.values(), ids=TRUNCATED)
def test_truncated_upload_is_422_and_leaves_nothing(http, fresh_org, client_headers, wav_bytes, rest):
    data = wav_bytes[:-100] if rest == b"" else wav_bytes
    resp = http.post("/v1/uploads", content=MULTIPART_HEAD + data + rest,
                     headers={**client_headers(fresh_org), **MULTIPART})
    assert resp.status_code == 422 and error_code(resp) == "invalid_upload"
    body = resp.json()
    assert (body.get("message") or body["detail"]["message"]) == "incomplete multipart body"
    assert _uploads(fresh_org) == [] and _upload_files(fresh_org) == []


def test_closing_boundary_without_trailing_crlf_is_accepted(http, fresh_org, client_headers, wav_bytes):
    resp = http.post("/v1/uploads", content=MULTIPART_HEAD + wav_bytes + b"\r\n--b--",
                     headers={**client_headers(fresh_org), **MULTIPART})
    assert resp.status_code == 201, resp.text
    assert resp.json()["sha256"] == hashlib.sha256(wav_bytes).hexdigest()


def test_upload_link_survives_a_truncated_attempt(http, fresh_org, client_headers, wav_bytes):
    link = http.post("/v1/upload-links", headers=client_headers(fresh_org)).json()
    cut = http.post("/v1/upload-links/upload", content=MULTIPART_HEAD + wav_bytes[:-100],
                    headers={link["token_header"]: link["token"], **MULTIPART})
    assert cut.status_code == 422 and error_code(cut) == "invalid_upload"
    assert _uploads(fresh_org) == [] and _upload_files(fresh_org) == []
    assert _link_upload(http, link, wav_bytes).status_code == 201


# ── Credentials ──────────────────────────────────────────────────────────────

def test_worker_token_is_403_on_client_routes(http, fresh_org, worker_headers, wav_bytes):
    headers = worker_headers(fresh_org)
    assert http.get("/v1/jobs", headers=headers).status_code == 403
    assert upload(http, headers, wav_bytes).status_code == 403


def test_missing_invalid_and_conflicting_credentials_are_401(http, fresh_org, client_headers):
    assert http.get("/v1/jobs").status_code == 401
    assert http.get("/v1/jobs", headers={"Authorization": "Bearer not-a-real-token"}).status_code == 401
    bearer = client_headers(fresh_org)["Authorization"]
    other = client_headers(fresh_org)["Authorization"].removeprefix("Bearer ")
    assert http.get("/v1/jobs", headers={"Authorization": bearer, "X-API-Key": other}).status_code == 401


def test_revoked_client_credential_is_401(http, fresh_org, client_headers):
    headers = client_headers(fresh_org)
    token = headers["Authorization"].removeprefix("Bearer ")
    with Session(engine) as session:
        cred = session.exec(select(Credential).where(Credential.secret_hash == hash_token(token))).one()
        revoke_credential(session, cred.id)
        session.commit()
    assert http.get("/v1/jobs", headers=headers).status_code == 401


def test_revoked_worker_credential_is_401(http, fresh_org):
    with Session(engine) as session:
        worker_id, token = enroll_worker(session, "pc-revoked", fresh_org)
        revoke_worker(session, worker_id)
    resp = http.post("/v1/workers/claim?wait=0", json={"capabilities": []},
                     headers={"Authorization": f"Bearer {token}", "X-Resona-Worker-Protocol": "1"})
    assert resp.status_code == 401


def test_hub_app_renders_error_body_at_top_level():
    from resona_api.app import app

    resp = TestClient(app).get("/v1/jobs")
    assert resp.status_code == 401
    body = resp.json()
    assert body["error"] == "unauthorized" and isinstance(body["message"], str)


def test_startup_removes_only_legacy_markdown_exports(tmp_path, monkeypatch):
    from resona_api.app import _remove_legacy_markdown_exports

    exports = tmp_path / "md"
    exports.mkdir()
    (exports / "2026-05-01 Mustermann (12).md").write_text("x")
    (exports / "2026-05-01 Mustermann (12).json").write_text("{}")
    (exports / "notes.md").write_text("keep")
    monkeypatch.setenv("MD_PATH", str(exports))

    assert _remove_legacy_markdown_exports() == 2
    assert [p.name for p in exports.iterdir()] == ["notes.md"]
    (exports / "notes.md").unlink()
    assert _remove_legacy_markdown_exports() == 0
    assert not exports.exists()


# ── Text (postprocess-only) jobs ─────────────────────────────────────────────

TEXT = "Befund Komma unauffällig Punkt\n".encode()
RULES = {"name": "fix", "steps": [{"type": "replacements", "rules": [
    {"pattern": r"\s*\bKomma\b", "replacement": ","}, {"pattern": r"\s*\bPunkt\b", "replacement": "."},
]}]}


def text_claim(http, headers):
    return http.post("/v1/workers/claim?wait=0", json={"capabilities": [], "text_jobs": True}, headers=headers)


def new_text_job(http, headers, profile="fix") -> int:
    up = upload(http, headers, TEXT, name="befund.md", ctype="text/markdown")
    assert up.status_code == 201, up.text
    resp = submit(http, headers, {"kind": "text", "upload_id": up.json()["upload_id"], "profile": profile})
    assert resp.status_code == 202, resp.text
    return resp.json()["job_id"]


def test_text_job_completes_through_worker_routes_on_an_unpromoted_release(
        http, fresh_org, client_headers, store_profile):
    revision = store_profile(fresh_org, "fix", RULES)
    headers = client_headers(fresh_org)
    job_id = new_text_job(http, headers)
    snapshot = json.loads(job_row(job_id).execution_snapshot)
    assert snapshot["kind"] == "text" and snapshot["candidates"] == []
    assert snapshot["postprocess"]["revision"] == revision and snapshot["policy"]["private"] is True
    assert http.get(f"/v1/jobs/{job_id}", headers=headers).json()["queue_reason"] == "no_capable_worker"

    # No promoted evaluation covers the bundled release: text jobs still run (no engine
    # output to gate). An unknown release never gets them: test_releases.py.
    with Session(engine) as session:
        worker_id, token = enroll_worker(session, "text-worker", fresh_org)
        approve_worker(session, worker_id, private=True, capabilities=[]).runtime_version = hub_release_id()
        session.commit()
    worker = {"Authorization": f"Bearer {token}", "X-Resona-Worker-Protocol": "1"}
    # A worker that does not ask for text jobs (older release) never receives one.
    assert claim(http, worker, caps=()).status_code == 204
    granted = text_claim(http, worker)
    assert granted.status_code == 200, granted.text
    claimed = granted.json()
    assert claimed["kind"] == "text" and claimed["execution_snapshot"]["candidate"] is None
    lease = {**worker, "X-Resona-Lease": claimed["lease_token"]}
    assert http.get(f"/v1/workers/jobs/{job_id}/input", headers=lease).content == TEXT

    body = json.dumps({
        "schema_version": 1, "kind": "text", "raw_text": TEXT.decode(), "language": "de",
        "markdown": "Befund, unauffällig.\n", "raw_markdown": TEXT.decode(), "provenance": {"stages": []},
    }).encode()
    done = http.post(f"/v1/workers/jobs/{job_id}/result", content=body, headers={
        **lease, "Content-Type": "application/json", "X-Resona-Result-Sha256": hashlib.sha256(body).hexdigest(),
    })
    assert done.status_code == 200, done.text
    view = http.get(f"/v1/jobs/{job_id}", headers=headers).json()
    assert (view["status"], view["kind"], view["candidate"]) == ("completed", "text", None)
    result = http.get(f"/v1/jobs/{job_id}/result", headers=headers).json()
    assert result["markdown"] == "Befund, unauffällig.\n" and result["raw_markdown"] == TEXT.decode()


def test_text_job_with_assigned_local_llm_is_claimable_only_by_that_worker(
        http, fresh_org, client_headers, store_settings, store_profile):
    assigned_id, assigned = make_worker(fresh_org)
    _, other = make_worker(fresh_org)
    store_settings(fresh_org, endpoints=[LOCAL_LLM.model_copy(update={"worker_id": assigned_id}).model_dump(mode="json")])
    store_profile(fresh_org, "polish", {"name": "polish", "steps": [
        {"type": "llm", "name": "polish", "prompt": "Fix OCR errors.", "endpoint": "local-llm"},
    ]})
    headers = client_headers(fresh_org)
    job_id = new_text_job(http, headers, profile="polish")
    for beat in (assigned, other):
        resp = http.post("/v1/workers/heartbeat", headers=beat, json={
            "worker_protocol": 1, "runtime_version": hub_release_id(), "reported_capabilities": [],
            "text_jobs": True})
        assert resp.status_code == 200, resp.text

    assert text_claim(http, other).status_code == 204
    assert job_row(job_id).status == JobStatus.PENDING
    assert http.get(f"/v1/jobs/{job_id}", headers=headers).json()["queue_reason"] == "waiting_capacity"
    assert text_claim(http, assigned).json()["job_id"] == job_id


@pytest.mark.parametrize(("extra", "code"), [
    ({}, "profile_required"),
    ({"profile": "fix", "engine": "mlx-whisper"}, "invalid_request"),
    ({"profile": "fix", "execution_profile": "mac-private"}, "invalid_request"),
])
def test_text_job_without_profile_or_with_engine_is_422(http, fresh_org, client_headers, store_profile, extra, code):
    store_profile(fresh_org, "fix", RULES)
    headers = client_headers(fresh_org)
    upload_id = upload(http, headers, TEXT, name="a.md", ctype="text/markdown").json()["upload_id"]
    resp = submit(http, headers, {"kind": "text", "upload_id": upload_id, **extra})
    assert resp.status_code == 422 and error_code(resp) == code


def _upload_files(org_id: str) -> list:
    with Session(engine) as session:
        directory = storage.upload_path(session.get(Organization, org_id).storage_id, "upl_x").parent
    return sorted(directory.iterdir()) if directory.exists() else []


def test_text_upload_is_not_an_audio_job_and_has_its_own_size_cap(
        http, fresh_org, client_headers, monkeypatch, wav_bytes):
    headers = client_headers(fresh_org)
    upload_id = upload(http, headers, TEXT, name="a.md", ctype="text/markdown").json()["upload_id"]
    resp = submit(http, headers, {"kind": "audio", "upload_id": upload_id})
    assert resp.status_code == 422 and error_code(resp) == "kind_mismatch"
    before = _upload_files(fresh_org)
    monkeypatch.setattr(jobs_routes, "MAX_TEXT_UPLOAD_BYTES", 64)
    big = TEXT * 1000
    for response in (
        upload(http, headers, big, name="a.md", ctype="text/markdown"),
        _link_upload(http, http.post("/v1/upload-links", headers=headers).json(), big,
                     name="a.md", ctype="text/markdown"),
    ):
        assert response.status_code == 413 and error_code(response) == "too_large"
        body = response.json()
        assert "64 bytes" in (body.get("message") or body["detail"]["message"])
    assert _upload_files(fresh_org) == before  # staging removed
    # The text cap never applies to media, however small it is.
    assert len(wav_bytes) > 64
    assert upload(http, headers, wav_bytes).status_code == 201


class _Sink:
    def __init__(self) -> None:
        self.written = 0

    def write(self, chunk: bytes) -> None:
        self.written += len(chunk)


def _stream(field, chunks) -> None:
    field._name = b"file"
    field._headers_finished()
    for chunk in chunks:
        field._part_data(chunk, 0, len(chunk))


def test_oversized_text_stops_at_the_text_cap_while_streaming():
    sink = _Sink()
    field = jobs_routes._FileField(sink, 1_000_000, text_limit=100)
    with pytest.raises(jobs_routes._TooLarge):
        _stream(field, [b"x" * 60] * 1000)
    # Stopped at the chunk that crossed 100 bytes, not after the whole 60 kB.
    assert sink.written == 60 and field.size == 120

    # Not text (a NUL byte, invalid UTF-8) or media by magic bytes: the media cap applies.
    for first in (b"\x00" * 60, b"\xc3\x28" * 30, b"%PDF-1.7\n" + b"x" * 51):
        sink = _Sink()
        _stream(jobs_routes._FileField(sink, 1_000_000, text_limit=100), [first] + [b"x" * 60] * 10)
        assert sink.written == 660
