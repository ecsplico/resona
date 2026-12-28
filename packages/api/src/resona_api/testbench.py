"""Testbench domain logic: candidate discovery, run admission, result capture and scoring.

A testbench item is a contributed recording or scan kept persistently under
``storage.testbench_dir``. A run is one job of one candidate over the item's bytes.
The collector copies a finished job's result into ``run-<id>.json`` before the
24-hour result retention (and the later job-row purge) can remove it, then records
seconds, device and, when the item has a reference text, WER/CER. Runs therefore
outlive their jobs. Nothing here runs inference: jobs wait for approved private
pull workers like any other job.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from resona_eval import metrics
from resona_job_core import Candidate, JobResult, OrganizationSettings, cloud_asr_endpoint_id
from sqlalchemy import exists, func
from sqlmodel import Session, select

from . import broker, clock, jobs_routes, storage
from .db.models import Job, JobStatus, Organization, TestbenchItem, TestbenchRun, Worker
from .errors import api_error
from .jobs_routes import CONTENT_UNAVAILABLE
from .settings_store import current_settings

log = logging.getLogger(__name__)

DRAFT = "draft"
BENCH = "bench"
ACTIVE = ("queued", "processing")
ITEM_STATUSES = ("awaiting_draft", "needs_correction", "corrected")
MAX_RUN_CANDIDATES = 16
MAX_REFERENCE_CHARS = 1_000_000
MAX_LABEL_CHARS = 120
RATING_MIN, RATING_MAX = 1, 5
MAX_RATING_NOTE_CHARS = 2000
MAX_RERUN_ITEMS = 500


# -- helpers --------------------------------------------------------------

def kind_of(candidate: Candidate) -> str:
    """Docling candidates run documents, every other engine runs audio."""
    return "document" if candidate.engine == "docling" else "audio"


def candidate_json(candidate: Candidate) -> str:
    return json.dumps(candidate.model_dump(mode="json"), sort_keys=True)


def storage_id_of(session: Session, organization_id: str) -> str:
    return session.get(Organization, organization_id).storage_id


def testbench_enabled(session: Session, organization_id: str) -> bool:
    try:
        _, settings = current_settings(session, organization_id)
    except LookupError:
        return False
    return settings.testbench_enabled


def _is_cloud(candidate: Candidate) -> bool:
    return cloud_asr_endpoint_id(candidate.engine) is not None


# -- candidates -----------------------------------------------------------

def offered_candidates(session: Session, organization_id: str) -> list[dict[str, Any]]:
    """Tuples an approved, unrevoked private worker of the organization both is approved for and
    reported as tested (the same rule as ``/v1/engines``), without the execution-profile filter.

    Cloud engines are left out: testbench jobs are private and never egress. ``workers_online``
    counts the offering workers seen within the online window.
    """
    online = {w.worker_id for w in jobs_routes._online_workers(session, organization_id, clock.now())}
    workers = session.exec(
        select(Worker).where(
            Worker.organization_id == organization_id,
            Worker.approved.is_(True),
            Worker.approved_private.is_(True),
            Worker.revoked_at.is_(None),
        )
    ).all()
    offered: dict[Candidate, set[str]] = {}
    for worker in workers:
        approved = {Candidate.model_validate(c) for c in json.loads(worker.approved_capabilities or "[]")}
        tested = {Candidate.model_validate(c) for c in json.loads(worker.reported_capabilities or "[]")}
        for candidate in approved & tested:
            if not _is_cloud(candidate):
                offered.setdefault(candidate, set()).add(worker.id)
    ordered = sorted(
        offered,
        key=lambda c: (kind_of(c), c.engine, c.model, c.accelerator, c.ocr_engine or "", c.model_revision or ""),
    )
    return [
        {
            "kind": kind_of(candidate),
            "candidate": candidate.model_dump(mode="json"),
            "workers_online": len(offered[candidate] & online),
        }
        for candidate in ordered
    ]


def draft_candidate(settings: OrganizationSettings, kind: str, offered: list[dict[str, Any]]) -> Candidate:
    """The candidate of an item's draft run.

    The first available candidate of the kind (the default execution profile's order first),
    else the first private candidate of the default execution profile, else of any profile.
    """
    available = [Candidate.model_validate(e["candidate"]) for e in offered if e["kind"] == kind]
    default = settings.execution_profiles.get(settings.default_execution_profile)
    preferred = [c for c in (default.candidates(kind) if default is not None else []) if not _is_cloud(c)]
    for candidate in preferred:
        if candidate in available:
            return candidate
    if available:
        return available[0]
    if preferred:
        return preferred[0]
    for _, profile in sorted(settings.execution_profiles.items()):
        for candidate in profile.candidates(kind):
            if not _is_cloud(candidate):
                return candidate
    raise api_error(422, "no_candidates", "no private candidate is configured for this kind of content")


# -- runs -----------------------------------------------------------------

def queue_run(session: Session, item: TestbenchItem, candidate: Candidate, role: str) -> TestbenchRun:
    """Admit a testbench job for ``item`` pinned to ``candidate`` and record the run.

    Runs inside the caller's write transaction and does not commit.
    """
    storage_id = storage_id_of(session, item.organization_id)
    job = jobs_routes.admit_testbench_job(
        session,
        item.organization_id,
        kind=item.kind,
        language=item.language,
        candidate=candidate,
        source=storage.testbench_item_path(storage_id, item.id),
        sha256=item.sha256,
        media_type=item.content_type,
    )
    run = TestbenchRun(
        item_id=item.id,
        organization_id=item.organization_id,
        role=role,
        candidate=candidate_json(candidate),
        job_id=job.id,
        status="queued",
        created_at=clock.now(),
    )
    session.add(run)
    session.flush()
    return run


def purge_runs(session: Session, storage_id: str, runs: list[TestbenchRun]) -> list[Path]:
    """Delete ``runs`` and cancel their jobs that are still active, in the caller's write transaction.

    Returns the paths to remove after the commit: the runs' captured results and the
    directories of the cancelled jobs. Terminal jobs are left to retention.
    """
    leftovers: list[Path] = []
    for run in runs:
        job = session.get(Job, run.job_id) if run.job_id is not None else None
        if job is not None and job.status in (JobStatus.PENDING, JobStatus.PROCESSING):
            leftovers.append(storage.job_dir(storage_id, job.id))
            broker.purge_job(session, job)
        leftovers.append(storage.testbench_run_path(storage_id, run.id))
        session.delete(run)
    # No relationship orders the unit of work: delete the runs before a caller deletes their item,
    # otherwise the item's ON DELETE CASCADE removes them first and the run DELETE matches nothing.
    session.flush()
    return leftovers


def remove_paths(paths: list[Path]) -> None:
    for path in paths:
        if path.is_dir():
            storage.remove_tree(path)
        else:
            storage.remove_file(path)


# -- result capture and scoring -------------------------------------------

def hypothesis_text(kind: str, result: JobResult) -> str:
    """The text a run is scored on: ASR text for audio, Markdown for documents."""
    return result.markdown if kind == "document" else result.raw_text


def load_run_result(storage_id: str, run: TestbenchRun) -> JobResult | None:
    """The result a completed run captured, or None when it has none or the file is unreadable."""
    if run.status != "completed":
        return None
    try:
        return JobResult.model_validate_json(storage.testbench_run_path(storage_id, run.id).read_bytes())
    except (OSError, ValueError):
        return None


Score = tuple[float | None, float | None]
"""WER and CER of a run; both None without a reference or a readable result."""


def _score(kind: str, reference: str | None, result: JobResult | None) -> Score:
    if reference is None or result is None:
        return None, None
    scored = metrics.score(reference, hypothesis_text(kind, result), markdown=kind == "document")
    return scored["wer"], scored["cer"]


def _completed_runs(session: Session, item_id: int) -> list[TestbenchRun]:
    return list(session.exec(
        select(TestbenchRun).where(TestbenchRun.item_id == item_id, TestbenchRun.status == "completed")
    ).all())


def set_reference(session: Session, item_id: int, text: str) -> bool:
    """Save ``text`` as the item's reference and score every completed run against it.

    Scoring reads the results and can take seconds, so it runs before the write lock; a run
    completed meanwhile is scored in another round. False when the item no longer exists.
    """
    scores: dict[int, Score] = {}
    while True:
        item = session.get(TestbenchItem, item_id)
        if item is None:
            return False
        storage_id = storage_id_of(session, item.organization_id)
        for run in _completed_runs(session, item_id):
            if run.id not in scores:
                scores[run.id] = _score(item.kind, text, load_run_result(storage_id, run))
        with broker._immediate(session):
            item = session.get(TestbenchItem, item_id)
            if item is None:
                return False
            runs = _completed_runs(session, item_id)
            if any(run.id not in scores for run in runs):
                continue
            for run in runs:
                run.wer, run.cer = scores[run.id]
                session.add(run)
            item.reference_text = text
            item.reference_set_at = clock.now()
            session.add(item)
            return True


def _primary_device(result: JobResult, kind: str) -> str | None:
    primary = "asr" if kind == "audio" else "layout"
    stage = next((s for s in result.provenance.stages if s.stage == primary), None)
    if stage is None and result.provenance.stages:
        stage = result.provenance.stages[0]
    return stage.accelerator if stage is not None else None


@dataclass
class _Outcome:
    """What an active run becomes: its new column values and, for a captured result, the
    staged and final file and the reference the result was scored against."""

    values: dict[str, Any]
    capture: tuple[Path, Path] | None = None
    reference: str | None = None


def _ended(status: str, code: str | None, completed_at) -> _Outcome:
    return _Outcome({"status": status, "error_code": code, "completed_at": completed_at})


def _capture(session: Session, run: TestbenchRun, job: Job, storage_id: str) -> _Outcome | None:
    """Stage a copy of the completed job's result as the run's own file and compute its metrics.

    None when the item was deleted (with its runs) since the run was read.
    """
    now = clock.now()
    item = session.get(TestbenchItem, run.item_id)
    if item is None:
        return None
    try:
        if job.error_code == CONTENT_UNAVAILABLE:
            raise OSError("result content was not restored")
        raw = storage.result_path(storage_id, job.id).read_bytes()
        result = JobResult.model_validate_json(raw)
    except (OSError, ValueError):
        return _ended("failed", "result_unavailable", now)
    outcome = _ended("completed", None, job.completed_at or now)
    outcome.reference = item.reference_text
    wer, cer = _score(item.kind, outcome.reference, result)
    outcome.values.update(
        seconds=round(sum(stage.seconds for stage in result.provenance.stages), 3),
        device=_primary_device(result, item.kind),
        runtime_version=result.provenance.runtime_version,
        wer=wer,
        cer=cer,
    )
    final = storage.testbench_run_path(storage_id, run.id)
    outcome.capture = (storage.stage_bytes(final, raw), final)
    return outcome


def _outcome(session: Session, run: TestbenchRun) -> _Outcome | None:
    """What ``run``'s job makes of it, or None when the row is already in line. Changes no row."""
    storage_id = storage_id_of(session, run.organization_id)
    job = session.get(Job, run.job_id) if run.job_id is not None else None
    if job is None:
        return _ended("failed", "job_lost", clock.now())
    if job.error_code == broker.JOB_DELETED:
        return _ended("cancelled", "cancelled", clock.now())
    if job.status == JobStatus.COMPLETED:
        return _capture(session, run, job, storage_id)
    if job.status == JobStatus.FAILED:
        return _ended("failed", job.error_code or "failed", job.completed_at or clock.now())
    if job.status == JobStatus.CANCELLED:
        return _ended("cancelled", job.error_code or "cancelled", job.completed_at or clock.now())
    wanted = "processing" if job.status == JobStatus.PROCESSING else "queued"
    return None if run.status == wanted else _Outcome({"status": wanted})


def _collect_one(session: Session, run_id: int) -> bool:
    """Bring one active run in line with its job; True when the row changed.

    Reading, copying and scoring the result happen before the write lock. Under it the run
    must still be active and, for a scored result, the item's reference unchanged.
    """
    while True:
        run = session.get(TestbenchRun, run_id)
        if run is None or run.status not in ACTIVE:
            return False
        outcome = _outcome(session, run)
        if outcome is None:
            return False
        try:
            with broker._immediate(session):
                run = session.get(TestbenchRun, run_id)
                if run is None or run.status not in ACTIVE:
                    return False
                if outcome.capture is not None:
                    if session.get(TestbenchItem, run.item_id).reference_text != outcome.reference:
                        continue
                    os.replace(*outcome.capture)
                for name, value in outcome.values.items():
                    setattr(run, name, value)
                session.add(run)
        finally:
            if outcome.capture is not None:
                storage.remove_file(outcome.capture[0])
        if outcome.capture is not None:
            storage.sync_committed_dir(outcome.capture[1].parent)
        return True


def collect(session: Session, *, organization_id: str | None = None, item_id: int | None = None) -> int:
    """Capture finished jobs of active runs (optionally of one organization or item).

    Each changed run is settled in its own write transaction. Cheap when nothing changed, so
    the read routes call it lazily and the maintenance pass calls it for everything. Returns
    the number of runs whose state changed.
    """
    query = select(TestbenchRun.id).where(TestbenchRun.status.in_(ACTIVE))
    if organization_id is not None:
        query = query.where(TestbenchRun.organization_id == organization_id)
    if item_id is not None:
        query = query.where(TestbenchRun.item_id == item_id)
    changed = sum(_collect_one(session, run_id) for run_id in session.exec(query).all())
    session.commit()
    return changed


def rate(run: TestbenchRun, score: int | None, note: str | None) -> None:
    """Set (or with ``score`` None clear) the manual rating of a completed run."""
    if run.status != "completed":
        raise api_error(409, "run_not_completed", "only a completed run can be rated")
    run.rating = score
    run.rating_note = (note or None) if score is not None else None
    run.rated_at = clock.now() if score is not None else None


def queue_reruns(
    session: Session,
    organization_id: str,
    candidates: list[Candidate],
    *,
    item_ids: list[int] | None,
    corrected_only: bool,
) -> tuple[list[TestbenchRun], int]:
    """Queue a bench run per (item, candidate of the item's kind) in the caller's write transaction.

    Items are ``item_ids`` or every item of the organization (only corrected ones with
    ``corrected_only``). A pair that already has an active run is skipped. Returns the new
    runs and the number of skipped pairs.
    """
    offered = offered_candidates(session, organization_id)
    allowed = {(e["kind"], Candidate.model_validate(e["candidate"])) for e in offered}
    by_kind: dict[str, list[Candidate]] = {}
    for candidate in candidates:
        kind = kind_of(candidate)
        if (kind, candidate) not in allowed:
            raise api_error(422, "unavailable_candidate",
                            f"{candidate.engine}/{candidate.model} on {candidate.accelerator} is not available")
        by_kind.setdefault(kind, []).append(candidate)
    query = select(TestbenchItem).where(
        TestbenchItem.organization_id == organization_id, TestbenchItem.kind.in_(list(by_kind))
    )
    if item_ids is not None:
        query = query.where(TestbenchItem.id.in_(item_ids))
    if corrected_only:
        query = query.where(TestbenchItem.reference_text.is_not(None))
    items = session.exec(query.order_by(TestbenchItem.id)).all()
    if item_ids is not None and len({item.id for item in items}) != len(set(item_ids)):
        raise api_error(404, "item_not_found", "testbench item not found or not of a requested candidate's kind")
    if len(items) > MAX_RERUN_ITEMS:
        raise api_error(422, "too_many_items", f"at most {MAX_RERUN_ITEMS} items per request; pass item_ids")
    runs = item_runs(session, [item.id for item in items])
    created: list[TestbenchRun] = []
    skipped = 0
    for item in items:
        active = {run.candidate for run in runs[item.id] if run.status in ACTIVE}
        for candidate in by_kind[item.kind]:
            key = candidate_json(candidate)
            if key in active:
                skipped += 1
                continue
            active.add(key)
            created.append(queue_run(session, item, candidate, BENCH))
    return created, skipped


# -- views ----------------------------------------------------------------

class Views:
    """Serializes items and runs; computes the queue context at most once per request."""

    def __init__(self, session: Session, organization_id: str) -> None:
        self._session = session
        self._organization_id = organization_id
        self._ctx: jobs_routes.QueueContext | None = None
        self.storage_id = storage_id_of(session, organization_id)

    def _queue_reason(self, run: TestbenchRun) -> str | None:
        if run.status != "queued" or run.job_id is None:
            return None
        job = self._session.get(Job, run.job_id)
        if job is None:
            return None
        if self._ctx is None:
            self._ctx = jobs_routes._queue_context(self._session, self._organization_id, clock.now())
        return jobs_routes._queue_reason(job, self._ctx)

    def run_summary(self, run: TestbenchRun) -> dict[str, Any]:
        return {
            "id": run.id,
            "role": run.role,
            "candidate": json.loads(run.candidate),
            "status": run.status,
            "queue_reason": self._queue_reason(run),
            "error_code": run.error_code,
            "seconds": run.seconds,
            "device": run.device,
            "wer": run.wer,
            "cer": run.cer,
            "runtime_version": run.runtime_version,
            "rating": run.rating,
            "rating_note": run.rating_note,
            "rated_at": jobs_routes._iso(run.rated_at),
            "created_at": jobs_routes._iso(run.created_at),
            "completed_at": jobs_routes._iso(run.completed_at),
        }

    def run_detail(self, item: TestbenchItem, run: TestbenchRun, *, alignment: bool = True) -> dict[str, Any]:
        out = self.run_summary(run)
        result = load_run_result(self.storage_id, run)
        text = hypothesis_text(item.kind, result) if result is not None else None
        out["text"] = text
        out["warnings"] = list(result.warnings) if result is not None else []
        out["models"] = [
            {"stage": s.stage, "engine": s.engine, "model": s.model, "model_revision": s.model_revision}
            for s in (result.provenance.stages if result is not None else [])
        ]
        if alignment:
            out["alignment"] = (
                metrics.word_alignment(item.reference_text, text, markdown=item.kind == "document")
                if text is not None and item.reference_text is not None
                else None
            )
        return out

    @staticmethod
    def _draft(runs: list[TestbenchRun]) -> TestbenchRun | None:
        return next((r for r in sorted(runs, key=lambda r: r.id) if r.role == DRAFT), None)

    def item_summary(self, item: TestbenchItem, runs: list[TestbenchRun]) -> dict[str, Any]:
        draft = self._draft(runs)
        if item.reference_text is not None:
            status = "corrected"
        elif draft is not None and draft.status == "completed":
            status = "needs_correction"
        else:
            status = "awaiting_draft"
        return {
            "id": item.id,
            "kind": item.kind,
            "language": item.language,
            "label": item.label,
            "content_type": item.content_type,
            "size": item.size,
            "created_by": item.created_by_credential_id,
            "status": status,
            "draft_status": draft.status if draft is not None else None,
            "run_count": len(runs),
            "created_at": jobs_routes._iso(item.created_at),
            "reference_set_at": jobs_routes._iso(item.reference_set_at),
        }

    def item_detail(self, item: TestbenchItem, runs: list[TestbenchRun]) -> dict[str, Any]:
        ordered = sorted(runs, key=lambda r: r.id)
        draft = self._draft(ordered)
        return {
            **self.item_summary(item, ordered),
            "sha256": item.sha256,
            "reference": item.reference_text,
            "draft": self.run_detail(item, draft, alignment=False) if draft is not None else None,
            "runs": [self.run_summary(r) for r in ordered],
        }


def item_runs(session: Session, item_ids: list[int]) -> dict[int, list[TestbenchRun]]:
    grouped: dict[int, list[TestbenchRun]] = {item_id: [] for item_id in item_ids}
    if item_ids:
        for run in session.exec(select(TestbenchRun).where(TestbenchRun.item_id.in_(item_ids))).all():
            grouped[run.item_id].append(run)
    return grouped


def completed_draft():
    """SQL condition: the item's draft run has completed."""
    return exists().where(
        TestbenchRun.item_id == TestbenchItem.id,
        TestbenchRun.role == DRAFT,
        TestbenchRun.status == "completed",
    )


def counts(session: Session, organization_id: str) -> dict[str, int]:
    items = session.exec(
        select(func.count()).select_from(TestbenchItem).where(TestbenchItem.organization_id == organization_id)
    ).one()
    corrected = session.exec(
        select(func.count()).select_from(TestbenchItem).where(
            TestbenchItem.organization_id == organization_id, TestbenchItem.reference_text.is_not(None)
        )
    ).one()
    runs = session.exec(
        select(func.count()).select_from(TestbenchRun).where(TestbenchRun.organization_id == organization_id)
    ).one()
    return {"items": items, "corrected": corrected, "runs": runs}


def leaderboard(session: Session, organization_id: str) -> dict[str, Any]:
    """Per (candidate, runtime version): mean WER/CER/seconds and mean manual rating.

    WER/CER/seconds come from completed bench runs on corrected items; draft runs are
    excluded there because the reference started as the draft's output, which favours it.
    Ratings come from every rated completed run (drafts included: a manual score is not
    biased by the reference). A (candidate, runtime version) counts once per item: its
    latest scored run for the metrics, its latest rated run for the rating.
    """
    corrected = set(
        session.exec(
            select(TestbenchItem.id).where(
                TestbenchItem.organization_id == organization_id, TestbenchItem.reference_text.is_not(None)
            )
        ).all()
    )
    runs = session.exec(
        select(TestbenchRun)
        .where(TestbenchRun.organization_id == organization_id, TestbenchRun.status == "completed")
        .order_by(TestbenchRun.id)
    ).all()
    scored: dict[tuple[str, str | None, int], TestbenchRun] = {}
    rated: dict[tuple[str, str | None, int], TestbenchRun] = {}
    for run in runs:
        key = (run.candidate, run.runtime_version, run.item_id)
        if run.role == BENCH and run.item_id in corrected and run.wer is not None:
            scored[key] = run
        if run.rating is not None:
            rated[key] = run
    groups: dict[tuple[str, str | None], tuple[list[TestbenchRun], list[TestbenchRun]]] = {}
    for (candidate, version, _), run in scored.items():
        groups.setdefault((candidate, version), ([], []))[0].append(run)
    for (candidate, version, _), run in rated.items():
        groups.setdefault((candidate, version), ([], []))[1].append(run)

    def mean(values: list[float]) -> float | None:
        return round(sum(values) / len(values), 6) if values else None

    rows = []
    for (candidate, version), (metric_runs, rated_runs) in groups.items():
        parsed = Candidate.model_validate_json(candidate)
        rows.append({
            "kind": kind_of(parsed),
            "candidate": json.loads(candidate),
            "runtime_version": version,
            "items": len(metric_runs),
            "wer_mean": mean([r.wer for r in metric_runs if r.wer is not None]),
            "cer_mean": mean([r.cer for r in metric_runs if r.cer is not None]),
            "seconds_mean": mean([r.seconds for r in metric_runs if r.seconds is not None]),
            "rated": len(rated_runs),
            "rating_mean": mean([float(r.rating) for r in rated_runs]),
        })
    rows.sort(key=lambda r: (r["wer_mean"] is None, r["wer_mean"] if r["wer_mean"] is not None else 0.0,
                             -(r["rating_mean"] or 0.0), r["kind"],
                             json.dumps(r["candidate"], sort_keys=True), r["runtime_version"] or ""))
    return {"corrected_items": len(corrected), "items": rows}


__all__ = [
    "ACTIVE",
    "BENCH",
    "DRAFT",
    "ITEM_STATUSES",
    "MAX_LABEL_CHARS",
    "MAX_RATING_NOTE_CHARS",
    "MAX_REFERENCE_CHARS",
    "MAX_RERUN_ITEMS",
    "MAX_RUN_CANDIDATES",
    "RATING_MAX",
    "RATING_MIN",
    "Views",
    "candidate_json",
    "collect",
    "completed_draft",
    "counts",
    "draft_candidate",
    "item_runs",
    "kind_of",
    "leaderboard",
    "load_run_result",
    "offered_candidates",
    "purge_runs",
    "queue_reruns",
    "queue_run",
    "rate",
    "remove_paths",
    "set_reference",
    "storage_id_of",
    "testbench_enabled",
]
