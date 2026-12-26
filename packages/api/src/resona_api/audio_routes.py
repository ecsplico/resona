"""OpenAI-compatible /v1/audio/* endpoints and /v1/engines discovery.

``POST /v1/audio/transcriptions`` is an adapter onto the job path: it stores the
upload, admits an audio job exactly like ``POST /v1/jobs`` (same settings
snapshot, candidates and policy checks) and waits up to
``RESONA_SYNC_WAIT_SECONDS`` for an approved worker to finish it. On timeout it
answers 504 with the job ID and a ``Location`` header; the job keeps running.
The hub never transcribes content itself.
"""
import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Annotated

from decouple import config
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from resona_job_core import Candidate, JobResult, PolicyDenied, cloud_asr_endpoint_id
from sqlmodel import Session, select
from starlette.concurrency import run_in_threadpool

from . import engine_registry as reg
from . import clock, jobs_routes, schemas, storage
from .auth import Principal, client_principal
from .db.engine import engine as db_engine
from .db.models import Job, JobStatus, Organization, Worker
from .errors import api_error, validation_message
from .openapi import CLIENT
from .privacy import admit_speech, cloud_endpoint_allowed
from .recommendations import recommendations
from .settings_store import current_settings

log = logging.getLogger(__name__)
router = APIRouter(tags=[CLIENT])

SYNC_WAIT_SECONDS: float = config("RESONA_SYNC_WAIT_SECONDS", default=60.0, cast=float)
SYNC_POLL_SECONDS = 0.25
RESPONSE_FORMATS = frozenset({"json", "text", "verbose_json"})
# OpenAI SDKs always send a model; ``whisper-1`` means "the default", not an override.
_DEFAULT_MODEL_ALIASES = frozenset({"", "whisper-1"})
_TERMINAL = frozenset({JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED})


def _http_error(exc: Exception, engine: str | None = None) -> HTTPException:
    """Map a registry or provider error to an HTTPException (``engine``: the
    resolved engine, named in a local engine's load failure)."""
    from resona_tts_local.errors import EngineUnavailableError as LocalEngineUnavailable

    if isinstance(exc, LocalEngineUnavailable):
        return HTTPException(status_code=503,
                             detail=f"local TTS engine '{engine}' is not available: {exc}")
    if isinstance(exc, (reg.EngineNotFoundError, reg.CapabilityError,
                        reg.PrivacyViolationError)):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, reg.EngineUnavailableError):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, reg.NoEngineError):
        return HTTPException(status_code=409, detail=str(exc))
    name = type(exc).__name__
    if name == "MissingAPIKeyError":
        return HTTPException(status_code=503, detail=str(exc))
    if name == "ProviderHTTPError":
        return HTTPException(status_code=502, detail=str(exc))
    if name == "CloudTTSError":
        return HTTPException(status_code=400, detail=str(exc))
    raise exc


def _policy_denied(exc: PolicyDenied) -> JSONResponse:
    """A denied stage never reaches an engine or provider; report it as 403."""
    return JSONResponse(
        status_code=403,
        content={"error": "policy_denied", "message": f"{exc.stage}: {exc.reason}"},
    )


def _org_engines(session: Session, organization_id: str, languages: list[str] | None = None) -> dict:
    """Engines this organization can actually use.

    Audio/document engines: candidate tuples of the organization's execution
    profiles that at least one approved, unrevoked worker of the organization is
    both hub-approved for and reported as tested (prepared). Cloud ASR candidates
    appear only when org settings enable cloud processing and approve their
    endpoint, and only on non-private workers. ``available`` means such a worker
    is online now. Synchronous TTS engines of ``/v1/audio/speech``: the local
    engines installed in the hub (always private) and, under the same cloud rule,
    cloud providers. Nothing is probed over the network.

    Audio candidates the organization has measured for ``languages`` (default: the
    settings ``language``) carry a ``recommendation`` (``recommendations.py``).
    """
    try:
        _, settings = current_settings(session, organization_id)
    except LookupError:
        return {"engines": [], "default": None}
    online = {w.worker_id for w in jobs_routes._online_workers(session, organization_id, clock.now())}
    workers = session.exec(
        select(Worker).where(
            Worker.organization_id == organization_id,
            Worker.approved.is_(True),
            Worker.revoked_at.is_(None),
        )
    ).all()
    offered: dict[Candidate, set[str]] = {}
    for worker in workers:
        approved = {Candidate.model_validate(c) for c in json.loads(worker.approved_capabilities or "[]")}
        tested = {Candidate.model_validate(c) for c in json.loads(worker.reported_capabilities or "[]")}
        for candidate in approved & tested:
            cloud = cloud_asr_endpoint_id(candidate.engine) is not None
            if cloud and worker.approved_private:
                continue
            offered.setdefault(candidate, set()).add(worker.id)

    engines: dict[tuple[str, str], dict] = {}
    for profile_name, profile in sorted(settings.execution_profiles.items()):
        for kind in ("audio", "document"):
            for candidate in profile.candidates(kind):
                worker_ids = offered.get(candidate)
                if not worker_ids or not cloud_endpoint_allowed(settings, candidate.engine):
                    continue
                cloud = cloud_asr_endpoint_id(candidate.engine) is not None
                entry = engines.setdefault((candidate.engine, kind), {
                    "name": candidate.engine,
                    "kind": "cloud" if cloud else "local",
                    "job_kind": kind,
                    "capabilities": ["stt"] if kind == "audio" else ["document"],
                    "private": not cloud,
                    "available": False,
                    "models": [],
                    "candidates": [],
                })
                entry["available"] = entry["available"] or bool(worker_ids & online)
                if candidate.model not in entry["models"]:
                    entry["models"].append(candidate.model)
                listed = next(
                    (c for c in entry["candidates"] if c["candidate"] == candidate.model_dump(mode="json")), None
                )
                if listed is None:
                    listed = {"candidate": candidate.model_dump(mode="json"), "execution_profiles": []}
                    entry["candidates"].append(listed)
                listed["execution_profiles"].append(profile_name)
    audio = [Candidate.model_validate(c["candidate"]) for (_, kind), e in engines.items() if kind == "audio"
             for c in e["candidates"]]
    recommended = recommendations(session, organization_id, settings, audio, languages or [settings.language])
    for (_, kind), entry in engines.items():
        for listed in entry["candidates"]:
            recommendation = recommended.get(Candidate.model_validate(listed["candidate"])) if kind == "audio" else None
            if recommendation is not None:
                listed["recommendation"] = recommendation
    speech = [
        {
            "name": e.name,
            "kind": e.kind,
            "job_kind": "speech",
            "capabilities": ["tts"],
            "private": e.private,
            "available": e.available,
            "models": e.models,
            "candidates": [],
        }
        for e in reg.speech_catalogue()
        if (e.kind != "local-tts" or e.available) and (e.private or settings.cloud_enabled)
    ]
    default_profile = settings.execution_profiles.get(settings.default_execution_profile)
    default = next(
        (
            c.engine
            for c in (default_profile.candidates("audio") if default_profile is not None else [])
            if (c.engine, "audio") in engines
        ),
        None,
    )
    return {"engines": [*engines.values(), *speech], "default": default}


_LANGUAGE = re.compile(r"^[a-z]{2,3}$")


def _languages(raw: str | None) -> list[str] | None:
    if raw is None or not raw.strip():
        return None
    languages = [part.strip().lower() for part in raw.split(",") if part.strip()]
    if not languages or len(languages) > 10 or not all(_LANGUAGE.match(lang) for lang in languages):
        raise api_error(422, "invalid_request", "languages must be up to 10 comma-separated language codes")
    return languages


@router.get(
    "/v1/engines", tags=["Engines"], operation_id="engines_list", response_model=schemas.EngineList,
    response_model_exclude_unset=True,
    responses=schemas.error_responses({422: ["invalid_request"]}),
)
def list_engines(
    principal: Principal = Depends(client_principal),
    languages: str | None = Query(
        default=None,
        description="Comma-separated language codes for the recommendations (default: the organization language)",
    ),
):
    """Engines the caller's organization can use: tested, approved and policy-filtered.

    Measured audio candidates carry a ``recommendation`` role for ``languages``."""
    wanted = _languages(languages)
    with Session(db_engine) as session:
        return _org_engines(session, principal.organization_id, wanted)


def _form_bool(value: str | None, *, default: bool, name: str = "private") -> bool:
    if value is None:
        return default
    lowered = value.strip().lower()
    if lowered in ("true", "1", "yes"):
        return True
    if lowered in ("false", "0", "no"):
        return False
    raise api_error(422, "invalid_request", f"{name} must be true or false")


def _job_request(fields: dict[str, str], upload_id: str) -> tuple[jobs_routes.JobRequest, str]:
    """Map OpenAI form fields onto a canonical audio JobRequest; returns it with the response format.

    ``prompt`` and ``temperature`` are accepted for compatibility and ignored: jobs
    carry only typed options, never free-form engine arguments.
    """
    response_format = fields.get("response_format") or "json"
    if response_format not in RESPONSE_FORMATS:
        raise api_error(422, "invalid_request",
                        f"response_format must be one of {', '.join(sorted(RESPONSE_FORMATS))}")
    model = (fields.get("model") or "").strip()
    body = {
        "kind": "audio",
        "upload_id": upload_id,
        "execution_profile": fields.get("execution_profile") or None,
        "language": fields.get("language") or None,
        "engine": fields.get("engine") or None,
        "model": None if model in _DEFAULT_MODEL_ALIASES else model,
        "profile": fields.get("profile") or None,
        "private": _form_bool(fields.get("private"), default=True),
        "webhook": (fields.get("webhook") or "").strip() or None,
    }
    if fields.get("diarize") is not None:
        # Part of the request, so the Idempotency-Key hash tells a diarized replay apart;
        # left out when not sent so keys recorded before diarization keep matching, and so
        # the execution profile's ``diarize`` default applies.
        body["options"] = {"diarize": _form_bool(fields["diarize"], default=False, name="diarize")}
    try:
        return jobs_routes.JobRequest.model_validate(body), response_format
    except ValidationError as exc:
        raise api_error(422, "invalid_request", validation_message(exc)) from None


def _load_job(job_id: int) -> Job:
    with Session(db_engine) as session:
        return session.get(Job, job_id)


def _read_result(job: Job) -> JobResult:
    with Session(db_engine) as session:
        storage_id = session.get(Organization, job.organization_id).storage_id
    path = storage.result_path(storage_id, job.id)
    try:
        return JobResult.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        raise api_error(410, "content_unavailable", "result content is unavailable") from None


def _job_error(job: Job) -> JSONResponse:
    code = job.error_code or "job_failed"
    message = job.error_message or code
    if job.status == JobStatus.CANCELLED:
        return JSONResponse({"error": "job_cancelled", "message": message, "job_id": job.id}, status_code=409)
    if code == "policy_denied":
        return JSONResponse({"error": code, "message": message, "job_id": job.id}, status_code=403)
    return JSONResponse({"error": code, "message": message, "job_id": job.id}, status_code=502)


def _openai_response(result: JobResult, response_format: str):
    text = result.markdown
    if response_format == "text":
        return PlainTextResponse(text)
    payload: dict = {"text": text}
    if response_format == "verbose_json":
        # ``speaker`` only on diarized results; other segments keep the pre-diarization shape.
        segments = [seg.model_dump(exclude_none=True) for seg in result.segments]
        payload.update({
            "language": result.language,
            "duration": segments[-1]["end"] if segments else 0.0,
            "segments": segments,
        })
    if result.structured:
        payload["structured"] = result.structured
    return JSONResponse(payload)


_TRANSCRIPTION_ERRORS = schemas.error_responses(schemas.merge_codes(schemas.UPLOAD, schemas.ADMISSION, {
    400: ["invalid_idempotency_key"],
    404: ["job_not_found"],
    409: ["job_cancelled"],
    410: ["content_unavailable"],
    502: ["job_failed"],
    504: ["timeout"],
}), model=schemas.JobErrorBody)
_TRANSCRIPTION_ERRORS[502]["description"] = (
    "The job failed: `error` is the job's own error code (open set, e.g. `unsupported_input`), "
    "`job_failed` when it has none."
)
_TRANSCRIPTION_ERRORS[504]["description"] = (
    "Error: `timeout`. The job keeps running; `job_id` and the `Location` header name it."
)


@router.post(
    "/v1/audio/transcriptions", tags=["Audio"], operation_id="audio_transcriptions_create",
    response_model=schemas.TranscriptionResponse,
    responses={
        200: {"content": {"text/plain": {"schema": {"type": "string"}}},
              "description": "The transcript: JSON, or plain text with `response_format=text`."},
        **_TRANSCRIPTION_ERRORS,
    },
)
async def create_transcription(
    request: Request,
    principal: Principal = Depends(client_principal),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    """OpenAI-compatible speech-to-text as a bounded wait on a queued audio job.

    Multipart fields: ``file`` plus OpenAI ``model``, ``language``,
    ``response_format`` (json|text|verbose_json), ``prompt``/``temperature``
    (ignored) and Resona ``engine``, ``execution_profile``, ``profile``,
    ``private`` (default true), ``diarize`` (label speakers, needs a worker that
    diarizes; default: the execution profile's ``diarize``), ``webhook`` (name of an
    active webhook endpoint notified when the job ends). Admission is identical to
    ``POST /v1/jobs``.
    """
    organization_id = principal.organization_id
    with Session(db_engine) as session:
        stored, fields = await jobs_routes.receive_upload(request, session, organization_id)
    upload_id = stored["upload_id"]
    response_format = "json"

    def build() -> tuple[jobs_routes.JobRequest, dict]:
        nonlocal response_format
        req, response_format = _job_request(fields, upload_id)
        diarize = bool((req.options or {}).get("diarize"))
        return req, jobs_routes.snapshot_options(jobs_routes.AudioOptions(diarize=diarize))

    job_id = await admit_sync_job(organization_id, upload_id, idempotency_key, build)
    outcome = await wait_sync_job(job_id)
    if isinstance(outcome, JSONResponse):
        return outcome
    return _openai_response(outcome, response_format)


async def admit_sync_job(
    organization_id: str, upload_id: str, idempotency_key: str | None,
    build: Callable[[], tuple[jobs_routes.JobRequest, dict]],
) -> int:
    """Admit the job of a synchronous adapter route; returns its ID.

    ``build`` maps the route's parameters onto ``(JobRequest, snapshot options)``.
    Without an ``Idempotency-Key`` a ``sync-<uuid>`` key is generated. Any failure
    (invalid key or request, admission error) discards the unconsumed upload.
    """
    key = (idempotency_key or "").strip() or f"sync-{uuid.uuid4().hex}"
    try:
        if len(key) > jobs_routes.MAX_IDEMPOTENCY_KEY_CHARS or not key.isprintable():
            raise api_error(400, "invalid_idempotency_key", "Idempotency-Key is too long or not printable")
        req, options = build()
        _, body = await run_in_threadpool(jobs_routes._admit, organization_id, key, req, options)
    except BaseException:
        await run_in_threadpool(jobs_routes.discard_upload, organization_id, upload_id)
        raise
    return int(body["job_id"])


async def wait_sync_job(job_id: int) -> JobResult | JSONResponse:
    """Wait up to :data:`SYNC_WAIT_SECONDS` for a job: its result, or the error response
    (504 ``timeout`` with ``Location`` while the job keeps running, else the job's error)."""
    deadline = time.monotonic() + SYNC_WAIT_SECONDS
    while True:
        job = await run_in_threadpool(_load_job, job_id)
        if job is None:
            raise api_error(404, "job_not_found", "job not found")
        if job.status in _TERMINAL:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return JSONResponse(
                {
                    "error": "timeout",
                    "message": f"job {job_id} did not finish within {SYNC_WAIT_SECONDS:g} s; it keeps running",
                    "job_id": job_id,
                },
                status_code=504,
                headers={"Location": f"/v1/jobs/{job_id}"},
            )
        await asyncio.sleep(min(SYNC_POLL_SECONDS, remaining))

    if job.status != JobStatus.COMPLETED:
        return _job_error(job)
    return await run_in_threadpool(_read_result, job)


class SpeechRequest(BaseModel):
    """Request body for POST /v1/audio/speech."""

    model: str | None = None
    input: str
    voice: str | None = None
    response_format: str = "mp3"
    speed: float | None = None  # local engines: 0.25–4.0 (_check_local_speed)
    engine: str | None = None
    private: bool = True
    language: str | None = None


# OpenAI's range. Piper stretches by 1/speed without a bound: 0.01 asked for
# minutes of audio and gigabytes of memory, a negative speed for noise. Checked
# for local engines only, so the published schema (and the cloud path) stay as
# they were; cloud providers apply their own limits.
_LOCAL_SPEED = TypeAdapter(Annotated[float, Field(ge=0.25, le=4.0)])


def _check_local_speed(speed: float | None) -> None:
    """Reject ``speed`` outside 0.25–4.0 with the route's own validation error
    (422, ``detail[].loc == ["body", "speed"]``)."""
    if speed is None:
        return
    try:
        _LOCAL_SPEED.validate_python(speed)
    except ValidationError as exc:
        raise RequestValidationError(
            [{**err, "loc": ("body", "speed")} for err in exc.errors(include_url=False)]
        ) from None


def _first_chunk(chunks: Iterator[bytes]) -> bytes:
    """The first non-empty chunk (b"" when the engine sends none)."""
    for chunk in chunks:
        if chunk:
            return chunk
    return b""


def _relay(engine: str, first: bytes, chunks: Iterator[bytes]) -> Iterator[bytes]:
    """Send ``first``, then the rest as the engine produces it.

    The status line went out with ``first``: a later engine error ends the body
    early and is logged (engine and error only, never the text).
    """
    if first:
        yield first
    try:
        for chunk in chunks:
            if chunk:
                yield chunk
    except Exception as exc:  # noqa: BLE001 — nothing to report to the client any more
        log.warning("speech stream from %s ended early: %s: %s", engine, type(exc).__name__, exc)


@router.post(
    "/v1/audio/speech", tags=["Audio"], operation_id="audio_speech_create", response_class=Response,
    responses={
        200: {"content": {"audio/*": {"schema": {"type": "string", "format": "binary"}}},
              "description": (
                  "The synthesized audio; the content type follows the engine and `response_format`. "
                  "Engines that can stream (ElevenLabs, local Piper and Kokoro) send it while it is "
                  "synthesized, so the body may arrive chunked (`Transfer-Encoding: chunked`, no "
                  "`Content-Length`). An engine error after the first chunk ends the body early.")},
        **schemas.error_responses({
            400: [schemas.DETAIL],
            403: ["policy_denied"],
            409: [schemas.DETAIL],
            422: [schemas.VALIDATION],
            502: [schemas.DETAIL],
            503: [schemas.DETAIL],
        }),
    },
)
def create_speech(
    body: SpeechRequest,
    principal: Principal = Depends(client_principal),
):
    """OpenAI-compatible text-to-speech (local or cloud engines).

    Engines that can stream send the audio while it is synthesized (chunked
    body); the others send it once it is complete. Errors before the first
    audio byte are answered with the status codes below.
    """
    try:
        with Session(db_engine) as session:
            info = admit_speech(
                session,
                principal.organization_id,
                private=body.private,
                engine=body.engine,
            )
    except PolicyDenied as exc:
        return _policy_denied(exc)
    except reg.EngineError as exc:
        raise _http_error(exc)
    if info.kind == "local-tts":
        _check_local_speed(body.speed)
    request = {
        "model": body.model,
        "voice": body.voice,
        "response_format": body.response_format,
        "speed": body.speed,
        "language": body.language,
    }
    try:
        stream = reg.stream_tts(info, body.input, **request)
        if stream is None:
            result = reg.run_tts(info, body.input, **request)
        else:
            first = _first_chunk(stream["chunks"])
    except Exception as exc:
        raise _http_error(exc, info.name)
    if stream is None:
        return StreamingResponse(
            iter([result["audio"]]), media_type=result["content_type"]
        )
    return StreamingResponse(
        _relay(info.name, first, stream["chunks"]), media_type=stream["content_type"]
    )
