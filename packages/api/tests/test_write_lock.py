"""SQLite allows one writer at a time: nothing slow may happen while the hub holds the write lock.

A disk that stalls for longer than the busy timeout once turned worker claims, heartbeats and
job creation into 500s, because commits and file writes fsynced under that lock. The load test
simulates such a disk; the others pin what keeps it green: no fsync under the lock, no lock
taken without something to change, and 503 for a lock that is held anyway.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from resona_api import broker, clock, jobs_routes, maintenance, profiles_routes, storage, worker_routes
from resona_api.admin import approve_worker, enroll_worker
from resona_api.db import engine as db_engine
from resona_api.db.engine import engine
from resona_api.db.models import Job, JobStatus, Organization, Upload, Worker
from resona_api.deps import get_db_session
from resona_api.errors import BUSY_RETRY_AFTER_SECONDS, install_error_handlers
from resona_api.releases import hub_release_id

TEXT = b"Befund Komma unauff\xc3\xa4llig Punkt\n"
RESULT = json.dumps({
    "schema_version": 1, "kind": "text", "raw_text": "Befund", "markdown": "Befund", "provenance": {"stages": []},
}).encode()


@pytest.fixture(scope="module")
def app() -> FastAPI:
    app = FastAPI()
    for module in (jobs_routes, worker_routes, profiles_routes):
        app.include_router(module.router)

    @app.get("/broken-query")
    def broken_query(session: Session = Depends(get_db_session)):
        session.execute(text("SELECT * FROM no_such_table"))

    install_error_handlers(app)
    return app


@pytest.fixture
def http(app):
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def busy_timeout():
    """Factory: writers give up waiting for the write lock after ``ms`` instead of 5 s."""
    listeners = []

    def shorten(ms: int) -> None:
        def on_checkout(dbapi_connection, _record, _proxy):
            dbapi_connection.execute(f"PRAGMA busy_timeout={ms}")

        event.listen(engine, "checkout", on_checkout)
        listeners.append(on_checkout)

    yield shorten
    for listener in listeners:
        event.remove(engine, "checkout", listener)
    engine.dispose()  # pooled connections keep the shortened timeout


@contextmanager
def lock_held():
    """Another connection holds the write lock; raises ``OperationalError`` if it is taken."""
    with closing(sqlite3.connect(engine.url.database, timeout=0, isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        yield


@pytest.fixture
def fsyncs(monkeypatch):
    """Every fsync of the hub's own code: ``(inode, whether the write lock was held)``."""
    calls: list[tuple[int, bool]] = []
    fsync = os.fsync

    def probe(fd):
        try:
            with lock_held():
                locked = False
        except sqlite3.OperationalError:
            locked = True
        calls.append((os.fstat(fd).st_ino, locked))
        fsync(fd)

    monkeypatch.setattr(os, "fsync", probe)
    return calls


def text_worker(org_id: str) -> tuple[str, dict[str, str]]:
    """An approved worker that runs text jobs on the hub's own release."""
    with Session(engine) as session:
        worker_id, token = enroll_worker(session, "text-worker", org_id)
        worker = approve_worker(session, worker_id, private=True, capabilities=[])
        worker.runtime_version = hub_release_id()
        session.commit()
    return worker_id, {"Authorization": f"Bearer {token}", "X-Resona-Worker-Protocol": "1"}


def job_request(upload_id: str) -> dict:
    return {"kind": "text", "upload_id": upload_id, "profile": "default"}


def result_headers(worker: dict[str, str], lease_token: str) -> dict[str, str]:
    return {**worker, "X-Resona-Lease": lease_token,
            "X-Resona-Result-Sha256": hashlib.sha256(RESULT).hexdigest()}


# ── load on a stalling disk ──────────────────────────────────────────────────

FSYNC_SECONDS = 0.5
BUSY_TIMEOUT_MS = 400  # below one fsync: a single one under the write lock fails a waiting writer
CLIENTS = 2
WORKERS = 2


@pytest.fixture
def stalling_disk(monkeypatch, busy_timeout):
    """Every fsync takes ``FSYNC_SECONDS``, longer than a writer waits for the lock.

    That includes the fsync SQLite itself does inside a commit with ``synchronous=FULL``,
    before it releases the write lock (https://sqlite.org/pragma.html#pragma_synchronous).
    """
    busy_timeout(BUSY_TIMEOUT_MS)
    monkeypatch.setattr(os, "fsync", lambda _fd: time.sleep(FSYNC_SECONDS))

    def on_commit(conn):
        dbapi_connection = conn.connection.dbapi_connection
        if dbapi_connection.in_transaction and dbapi_connection.execute("PRAGMA synchronous").fetchone()[0] >= 2:
            time.sleep(FSYNC_SECONDS)

    event.listen(engine, "commit", on_commit)
    yield
    event.remove(engine, "commit", on_commit)


def test_claim_heartbeat_and_job_creation_survive_a_stalling_disk(app, fresh_org, client_headers, stalling_disk):
    clients = [client_headers(fresh_org) for _ in range(CLIENTS)]
    workers = [text_worker(fresh_org)[1] for _ in range(WORKERS)]
    answers: list[tuple[str, int]] = []
    completed: set[int] = set()

    async def run() -> None:
        # Without raise_app_exceptions=False an unhandled error would surface here instead of its 500.
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://hub", timeout=None) as http:

            async def call(name: str, url: str, **kwargs) -> httpx.Response:
                response = await http.post(url, **kwargs)
                answers.append((name, response.status_code))
                return response

            async def client(headers: dict[str, str], number: int) -> None:
                stored = await call("upload", "/v1/uploads", headers=headers,
                                    files={"file": ("memo.txt", TEXT, "text/plain")})
                if stored.status_code == 201:
                    await call("job", "/v1/jobs", json=job_request(stored.json()["upload_id"]),
                               headers={**headers, "Idempotency-Key": f"load-{number}"})

            async def worker(headers: dict[str, str], stop: asyncio.Event) -> None:
                while not stop.is_set():
                    await call("heartbeat", "/v1/workers/heartbeat", headers=headers, json={
                        "worker_protocol": 1, "runtime_version": hub_release_id(), "text_jobs": True,
                    })
                    claimed = await call("claim", "/v1/workers/claim?wait=1", headers=headers,
                                         json={"capabilities": [], "text_jobs": True})
                    if claimed.status_code == 200:
                        job = claimed.json()
                        done = await call("result", f"/v1/workers/jobs/{job['job_id']}/result", content=RESULT,
                                          headers=result_headers(headers, job["lease_token"]))
                        if done.status_code == 200:
                            completed.add(job["job_id"])
                    if len(completed) == CLIENTS:
                        stop.set()

            async with asyncio.timeout(60):
                stop = asyncio.Event()
                polling = [asyncio.create_task(worker(headers, stop)) for headers in workers]
                await asyncio.gather(*(client(headers, n) for n, headers in enumerate(clients)))
                if any(status >= 500 for _, status in answers):
                    stop.set()  # already failed: do not wait for jobs that were never created
                await asyncio.gather(*polling)

    asyncio.run(run())
    assert [answer for answer in answers if answer[1] >= 500] == []
    assert len(completed) == CLIENTS


# ── no fsync under the write lock ────────────────────────────────────────────

def test_a_job_never_fsyncs_under_the_write_lock(http, fresh_org, client_headers, fsyncs):
    headers = client_headers(fresh_org)
    _, worker = text_worker(fresh_org)

    stored = http.post("/v1/uploads", headers=headers, files={"file": ("memo.txt", TEXT, "text/plain")})
    created = http.post("/v1/jobs", json=job_request(stored.json()["upload_id"]),
                        headers={**headers, "Idempotency-Key": "k"})
    assert created.status_code == 202, created.text
    claimed = http.post("/v1/workers/claim", json={"capabilities": [], "text_jobs": True}, headers=worker)
    assert claimed.status_code == 200, claimed.text
    done = http.post(f"/v1/workers/jobs/{created.json()['job_id']}/result", content=RESULT,
                     headers=result_headers(worker, claimed.json()["lease_token"]))
    assert done.status_code == 200, done.text

    assert fsyncs and not any(locked for _, locked in fsyncs)


def test_a_commit_syncs_the_write_ahead_log_after_releasing_the_lock(fresh_org, fsyncs):
    """SQLite's own fsync of the log is invisible to the probe, so its setting is pinned too:
    NORMAL leaves the log to the connection's commit."""
    worker_id, _ = text_worker(fresh_org)
    fsyncs.clear()
    with Session(engine) as session:
        assert session.connection().exec_driver_sql("PRAGMA synchronous").scalar() == 1  # NORMAL
        session.get(Worker, worker_id)
        session.commit()
        assert fsyncs == []  # nothing written, nothing to sync
        with broker._immediate(session):
            session.get(Worker, worker_id).last_seen = clock.now()
    assert fsyncs == [(os.stat(f"{engine.url.database}-wal").st_ino, False)]


# ── a commit that cannot be synced ───────────────────────────────────────────

def disk_error(*_args):
    raise OSError(errno.EIO, "Input/output error")


def no_file_descriptor(*_args):
    raise OSError(errno.EMFILE, "Too many open files")


def test_a_sync_that_fails_after_the_commit_keeps_the_job_and_its_input(
        http, fresh_org, client_headers, monkeypatch, caplog):
    """The rows are committed by then: undoing the file moves would leave a job without its input."""
    headers = client_headers(fresh_org)
    monkeypatch.setattr(db_engine, "_sync_wal", disk_error)
    stored = http.post("/v1/uploads", headers=headers, files={"file": ("memo.txt", TEXT, "text/plain")})
    assert stored.status_code == 201, stored.text
    monkeypatch.setattr(storage, "sync_dir", disk_error)
    job = {"json": job_request(stored.json()["upload_id"]), "headers": {**headers, "Idempotency-Key": "k"}}
    created = http.post("/v1/jobs", **job)
    assert created.status_code == 202, created.text
    assert http.post("/v1/jobs", **job).json() == created.json()

    job_id = created.json()["job_id"]
    with Session(engine) as session:
        storage_id = session.get(Organization, fresh_org).storage_id
        assert session.get(Job, job_id).status == JobStatus.PENDING
    assert storage.job_input_path(storage_id, job_id).read_bytes() == TEXT
    assert storage.postprocess_path(storage_id, job_id).exists()
    errors = [record.getMessage() for record in caplog.records if record.levelname == "ERROR"]
    assert any("write-ahead log" in message for message in errors)
    assert any("files" in message for message in errors)


def test_a_log_that_cannot_be_opened_fails_before_the_commit(http, fresh_org, client_headers, monkeypatch):
    """Out of file descriptors: nothing is committed, so the undone file moves match the rows."""
    headers = client_headers(fresh_org)
    memo = {"headers": headers, "files": {"file": ("memo.txt", TEXT, "text/plain")}}

    def rows(model):
        with Session(engine) as session:
            return session.exec(select(model).where(model.organization_id == fresh_org)).all()

    with Session(engine) as session:
        storage_id = session.get(Organization, fresh_org).storage_id
    uploads = storage.org_dir(storage_id) / "uploads"

    with monkeypatch.context() as patch:
        patch.setattr(db_engine, "_open_wal", no_file_descriptor)
        assert http.post("/v1/uploads", **memo).status_code == 500
    assert rows(Upload) == [] and list(uploads.iterdir()) == []

    upload_id = http.post("/v1/uploads", **memo).json()["upload_id"]
    job = {"json": job_request(upload_id), "headers": {**headers, "Idempotency-Key": "k"}}
    with monkeypatch.context() as patch:
        patch.setattr(db_engine, "_open_wal", no_file_descriptor)
        assert http.post("/v1/jobs", **job).status_code == 500
    assert rows(Job) == []
    assert [path.name for path in uploads.iterdir()] == [f"{upload_id}.bin"]

    created = http.post("/v1/jobs", **job)
    assert created.status_code == 202, created.text
    assert storage.job_input_path(storage_id, created.json()["job_id"]).read_bytes() == TEXT


def test_a_commit_that_sqlite_refuses_releases_the_lock(create_tables):
    """SQLite keeps the transaction open then, and the pool would hand it to the next request."""
    with Session(engine) as session:
        session.execute(text("PRAGMA defer_foreign_keys=ON"))
        session.add(Worker(id="wrk_refused", organization_id="no-such-org", name="refused"))
        session.flush()
        with pytest.raises(IntegrityError):
            session.commit()
    with lock_held():
        pass
    with Session(engine) as session:
        assert session.get(Worker, "wrk_refused") is None


# ── the lock is taken only to change something ───────────────────────────────

def test_an_idle_claim_and_an_idle_maintenance_pass_need_no_lock(fresh_org, busy_timeout):
    worker_id, _ = text_worker(fresh_org)

    def claim():
        with Session(engine) as session:
            return broker.try_claim(session, worker_id=worker_id, organization_id=fresh_org,
                                    capabilities=[], text_jobs=True)

    maintenance.run_once()  # removes what earlier tests left due
    assert claim() is None  # records the worker's presence once
    busy_timeout(50)
    with lock_held():
        assert claim() is None
        maintenance.run_once()


def test_a_polling_worker_keeps_its_presence_fresh(fresh_org, monkeypatch):
    worker_id, _ = text_worker(fresh_org)
    start = clock.now()

    def seen_after(intervals: float) -> float:
        monkeypatch.setattr(clock, "now", lambda: start + intervals * broker.LAST_SEEN_INTERVAL)
        with Session(engine) as session:
            broker.try_claim(session, worker_id=worker_id, organization_id=fresh_org, capabilities=[])
            seen = clock.as_utc(session.get(Worker, worker_id).last_seen)
        return (seen - start) / broker.LAST_SEEN_INTERVAL

    assert [seen_after(n) for n in (0, 0.5, 1, 1.5)] == [0, 0, 1, 1]
    assert broker.LAST_SEEN_INTERVAL < jobs_routes.WORKER_ONLINE_WINDOW


# ── admission checks again under the lock ────────────────────────────────────

@pytest.mark.parametrize("rival_key, status", [("same", 202), ("other", 404)])
def test_a_request_that_consumes_the_upload_first_wins(
        http, fresh_org, client_headers, monkeypatch, rival_key, status):
    """Another request admits the same upload after this one checked it, before it took the lock."""
    headers = client_headers(fresh_org)
    stored = http.post("/v1/uploads", headers=headers, files={"file": ("memo.txt", TEXT, "text/plain")})
    body = job_request(stored.json()["upload_id"])
    stage, rivals = storage.stage_bytes, []

    def stage_after_a_rival(final, data):
        monkeypatch.setattr(storage, "stage_bytes", stage)
        rivals.append(http.post("/v1/jobs", json=body, headers={**headers, "Idempotency-Key": rival_key}))
        return stage(final, data)

    monkeypatch.setattr(storage, "stage_bytes", stage_after_a_rival)
    response = http.post("/v1/jobs", json=body, headers={**headers, "Idempotency-Key": "same"})

    assert [r.status_code for r in rivals] == [202] and response.status_code == status, response.text
    job_id = rivals[0].json()["job_id"]
    if status == 202:
        assert response.json() == rivals[0].json()
    else:
        assert response.json()["error"] == "upload_not_found"
    with Session(engine) as session:
        storage_id = session.get(Organization, fresh_org).storage_id
        assert session.get(Job, job_id) is not None
    assert storage.job_input_path(storage_id, job_id).read_bytes() == TEXT
    assert list((storage.org_dir(storage_id) / "uploads").iterdir()) == []  # no staged profile left


# ── a lock held anyway ───────────────────────────────────────────────────────

def test_a_held_lock_is_503_with_retry_after(http, fresh_org, client_headers, admin_headers, busy_timeout):
    client, admin = client_headers(fresh_org), admin_headers(fresh_org)
    _, worker = text_worker(fresh_org)
    stored = http.post("/v1/uploads", headers=client, files={"file": ("memo.txt", TEXT, "text/plain")})
    job = {"json": job_request(stored.json()["upload_id"]), "headers": {**client, "Idempotency-Key": "k"}}
    heartbeat = {"json": {"worker_protocol": 1}, "headers": worker}

    busy_timeout(50)
    with lock_held():
        refused = [
            http.post("/v1/uploads", headers=client, files={"file": ("memo.txt", TEXT, "text/plain")}),
            http.post("/v1/jobs", **job),
            http.put("/profiles/fix", headers=admin, json={"name": "fix", "steps": []}),
            http.post("/v1/workers/heartbeat", **heartbeat),
            http.post("/v1/workers/claim", json={"capabilities": []}, headers=worker),  # its first: presence is due
        ]
    for response in refused:
        assert response.status_code == 503, f"{response.request.url}: {response.text}"
        assert response.headers["Retry-After"] == str(BUSY_RETRY_AFTER_SECONDS)
        assert response.json()["error"] == "hub_busy" and response.json()["message"]
    assert http.post("/v1/jobs", **job).status_code == 202  # the refused request changed nothing


def test_other_database_errors_stay_500(http):
    assert http.get("/broken-query").status_code == 500
