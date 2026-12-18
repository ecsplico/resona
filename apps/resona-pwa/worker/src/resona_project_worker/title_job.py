"""Recording title from the hub's `title-de` model (a `kind: "text"` job).

Port of the PWA's `useTitleJob().suggestTitleRemote` and `excerptForTitle`
(`app/composables/useTitleJob.ts`, `app/utils/titleExcerpt.ts`): the model reads
the whole transcript, a long one as excerpts of start, middle and end. Best
effort: every failure returns None and the caller keeps the rule title. Logs
carry outcome codes only, never text.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from uuid import uuid4

from .hub import HubClient, HubError

log = logging.getLogger(__name__)

TITLE_PROFILE = "title-de"
# Characters of a text the model reads; a longer text goes as excerpts.
TITLE_INPUT_MAX_CHARS = 12_000
REMOTE_TITLE_MAX_CHARS = 80
TITLE_EXCERPT_SEPARATOR = "\n\n[…]\n\n"
TITLE_JOB_TIMEOUT_S = 30.0
POLL_FIRST_S = 0.5
POLL_MAX_S = 3.0
# Queue reasons no wait fixes in time (no worker serves the profile's endpoint).
UNSERVED_QUEUE_REASONS = frozenset({"no_capable_worker", "release_not_approved", "worker_outdated"})

_LAST_WORD = re.compile(r"\s\S*\Z")
_SPACE = re.compile(r"\s")
_LEADING = re.compile(r"^[\"'„“”«»\s]+")
_TRAILING = re.compile(r"[\"'„“”«».,;:\s]+\Z")


def _cut_end(s: str) -> str:
    m = _LAST_WORD.search(s)
    return (s[: m.start()] if m and m.start() > len(s) / 2 else s).strip()


def _cut_start(s: str) -> str:
    m = _SPACE.search(s)
    return (s[m.start():] if m and m.start() < len(s) / 2 else s).strip()


def excerpt_for_title(text: str, max_chars: int) -> str:
    """`text` whole when it fits `max_chars`, else excerpts of start (½), middle (¼)
    and end (¼ of the budget) joined by `TITLE_EXCERPT_SEPARATOR`, each cut at a
    word boundary when one is near."""
    trimmed = text.strip()
    if len(trimmed) <= max_chars:
        return trimmed
    budget = max_chars - 2 * len(TITLE_EXCERPT_SEPARATOR)
    head_chars = budget // 2
    middle_chars = budget // 4
    tail_chars = budget - head_chars - middle_chars
    middle_start = (len(trimmed) - middle_chars) // 2
    head = _cut_end(trimmed[:head_chars])
    middle = _cut_end(_cut_start(trimmed[middle_start:middle_start + middle_chars]))
    tail = _cut_start(trimmed[len(trimmed) - tail_chars:])
    return TITLE_EXCERPT_SEPARATOR.join((head, middle, tail))


def title_from_result(result: dict) -> str | None:
    """The title at `structured.title.title` (or a bare string at `structured.title`);
    None when missing, empty or longer than `REMOTE_TITLE_MAX_CHARS`."""
    structured = result.get("structured")
    raw = structured.get("title") if isinstance(structured, dict) else None
    if isinstance(raw, dict):
        raw = raw.get("title")
    if not isinstance(raw, str):
        return None
    title = _TRAILING.sub("", _LEADING.sub("", " ".join(raw.split())))
    return title if 0 < len(title) <= REMOTE_TITLE_MAX_CHARS else None


async def model_title(
    hub: HubClient, text: str, *, profile: str = TITLE_PROFILE, language: str | None = None,
    timeout: float = TITLE_JOB_TIMEOUT_S,
) -> str | None:
    """Runs `profile` as a private text job over `text` and returns its title, or None.
    The job is always deleted."""
    deadline = time.monotonic() + timeout
    job_id: int | None = None
    reason = "ok"
    try:
        source = excerpt_for_title(text, TITLE_INPUT_MAX_CHARS)
        if not source:
            reason = "empty"
            return None
        upload_id = await hub.upload_text(source, "title-input.md")
        job_id = await hub.create_job(
            kind="text", upload_id=upload_id, idempotency_key=f"title:{uuid4().hex}",
            profile=profile, language=language,
        )
        wait = POLL_FIRST_S
        while True:
            job = await hub.get_job(job_id)
            status = job.get("status")
            if status == "completed":
                break
            if status in ("failed", "cancelled"):
                reason = f"job_{status}:{(job.get('error') or {}).get('code') or 'unknown'}"
                return None
            if job.get("queue_reason") in UNSERVED_QUEUE_REASONS:
                reason = f"queue:{job['queue_reason']}"
                return None
            left = deadline - time.monotonic()
            if left <= 0:
                reason = "timeout"
                return None
            await asyncio.sleep(min(wait, left))
            wait = min(wait * 2, POLL_MAX_S)
        title = title_from_result(await hub.get_result(job_id))
        if title is None:
            reason = "no_title"
        return title
    except HubError as exc:
        reason = f"hub:{exc.code}"
        return None
    except Exception as exc:  # noqa: BLE001 — best effort, the rule title stays
        reason = type(exc).__name__
        return None
    finally:
        if job_id is not None:
            try:
                await hub.delete_job(job_id)
            except Exception:  # noqa: BLE001 — the hub expires jobs on its own
                pass
        log.info("model title: %s", reason)
