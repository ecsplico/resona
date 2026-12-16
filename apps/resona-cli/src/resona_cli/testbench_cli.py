"""``resona testbench``: feed the hub testbench and work it from the shell.

``add`` contributes recordings and scans; ``reference`` uploads a corrected file as an
item's ground truth; ``rerun`` benches candidates over the stored items again (e.g. after
a worker upgrade); ``rate`` scores a run's output by hand. Word diffs and the leaderboard
are in the hub's admin UI (``/admin``, Testbench tab).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

import httpx
import typer
from resona_client.client import ResonaAPIError

from .hub import EXIT_ERROR, connect_hub, fail

testbench_app = typer.Typer(
    help="Contribute recordings and scans to the hub testbench, upload corrected references, "
    "re-run candidates over stored items and rate outputs. Diffs and the leaderboard are in the admin UI (/admin).",
    no_args_is_help=True,
)

_ENABLE_HINT = (
    "an org admin enables it with the 'Enable testbench' button on the admin UI Testbench tab (/admin), "
    "or from the CLI by setting testbench_enabled to true: "
    "`resona settings get` -> edit -> `resona settings set --file settings.json`"
)


def _api_fail(e: ResonaAPIError) -> None:
    if e.code == "testbench_disabled":
        fail(f"testbench_disabled: the testbench is off for this organization; {_ENABLE_HINT}")
    fail(f"{e.code or e.status}: {e.message}")


def _expand(paths: list[Path]) -> list[Path]:
    files: list[Path] = []
    for p in paths:
        if p.is_dir():
            files.extend(sorted(c for c in p.iterdir() if c.is_file() and not c.name.startswith(".")))
        elif p.is_file():
            files.append(p)
        else:
            fail(f"not a file or directory: {p}")
    return files


@testbench_app.command("add")
def add(
    paths: list[Path] = typer.Argument(..., help="Audio/document files or directories (non-recursive)."),
    language: Optional[str] = typer.Option(None, "--language", "-l", help="Language code (default: organization language)."),
    label: Optional[str] = typer.Option(None, "--label", help="Free-text label (max 120 characters)."),
    as_json: bool = typer.Option(False, "--json", help="Print one JSON list of created items."),
):
    """Contribute files: the hub stores each original until deleted and queues a draft run.

    Needs the organization to have testbench_enabled=true.
    """
    files = _expand(paths)
    if not files:
        fail("no files to contribute")
    client = connect_hub()
    created: list[dict[str, Any]] = []
    errors = 0
    for f in files:
        try:
            item = client.testbench_contribute(f, language=language, label=label)
        except ResonaAPIError as e:
            if e.code == "testbench_disabled":
                _api_fail(e)
            typer.echo(f"{f}: {e.code or e.status}: {e.message}", err=True)
            errors += 1
            continue
        except httpx.HTTPError as e:
            fail(f"hub request failed: {e}")
        created.append(item)
        if not as_json:
            typer.echo(f"{item['id']}\t{item.get('status', '')}\t{item.get('kind', '')}\t{f}")
    if as_json:
        typer.echo(json.dumps(created, ensure_ascii=False, indent=2))
    if errors:
        raise typer.Exit(EXIT_ERROR)


@testbench_app.command("list")
def list_items(
    status: Optional[str] = typer.Option(None, "--status", help="awaiting_draft | needs_correction | corrected."),
    kind: Optional[str] = typer.Option(None, "--kind", help="audio | document."),
    limit: int = typer.Option(50, "--limit", min=1, max=100, help="Page size (max 100)."),
    cursor: Optional[str] = typer.Option(None, "--cursor", help="Cursor from a previous page."),
    as_json: bool = typer.Option(False, "--json", help="Print the page as JSON."),
):
    """List testbench items, newest first (organization admin)."""
    client = connect_hub()
    try:
        page = client.testbench_list_items(kind=kind, status=status, limit=limit, cursor=cursor)
    except ResonaAPIError as e:
        _api_fail(e)
    except httpx.HTTPError as e:
        fail(f"hub request failed: {e}")
    if as_json:
        typer.echo(json.dumps(page, ensure_ascii=False, indent=2))
        return
    for i in page["items"]:
        typer.echo(f"{i['id']}\t{i['kind']}\t{i['status']}\truns={i['run_count']}\t{i.get('label', '')}")
    if page.get("next_cursor"):
        typer.echo(f"next: resona testbench list --cursor {page['next_cursor']}", err=True)


@testbench_app.command("reference")
def reference(
    item_id: int = typer.Argument(..., help="Testbench item id."),
    path: Path = typer.Argument(..., exists=True, dir_okay=False, help="Corrected UTF-8 file (Markdown or text)."),
):
    """Store a corrected file as the item's reference; every completed run is re-scored (organization admin)."""
    client = connect_hub()
    try:
        item = client.testbench_set_reference_file(item_id, path)
    except ResonaAPIError as e:
        _api_fail(e)
    except httpx.HTTPError as e:
        fail(f"hub request failed: {e}")
    typer.echo(f"{item['id']}\t{item['status']}\treference: {len(item.get('reference') or '')} characters")


def _parse_candidate(raw: str) -> dict[str, str]:
    """``engine/model@accelerator[#ocr_engine]`` -> candidate mapping."""
    rest, _, ocr = raw.partition("#")
    head, at, accelerator = rest.rpartition("@")
    engine, slash, model = head.partition("/")
    if not (at and slash and engine and model and accelerator):
        fail(f"invalid candidate {raw!r}: expected engine/model@accelerator[#ocr_engine]")
    candidate = {"engine": engine, "model": model, "accelerator": accelerator}
    if ocr:
        candidate["ocr_engine"] = ocr
    return candidate


def _candidate_label(c: dict[str, Any]) -> str:
    label = f"{c['engine']}/{c['model']}@{c['accelerator']}"
    return f"{label}#{c['ocr_engine']}" if c.get("ocr_engine") else label


@testbench_app.command("rerun")
def rerun(
    candidates: list[str] = typer.Option(
        [], "--candidate", "-c",
        help="engine/model@accelerator[#ocr_engine], repeatable (default: every offered candidate).",
    ),
    items: list[int] = typer.Option([], "--item", "-i", help="Item id, repeatable (default: all items)."),
    include_uncorrected: bool = typer.Option(
        False, "--include-uncorrected", help="Also run items without a reference (no metrics, rating only).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the created runs as JSON."),
):
    """Bench candidates over the stored items again, e.g. after an engine upgrade (organization admin).

    Each candidate runs on the items of its kind; results keep the worker's release
    (runtime_version), so the leaderboard shows old and new releases side by side.
    """
    client = connect_hub()
    try:
        if candidates:
            chosen = [_parse_candidate(c) for c in candidates]
        else:
            chosen = [e["candidate"] for e in client.testbench_candidates()["items"]]
            if not chosen:
                fail("no candidate is offered: no approved private worker has tested one")
        out = client.testbench_rerun(chosen, item_ids=items or None, corrected_only=not include_uncorrected)
    except ResonaAPIError as e:
        _api_fail(e)
    except httpx.HTTPError as e:
        fail(f"hub request failed: {e}")
    if as_json:
        typer.echo(json.dumps(out, ensure_ascii=False, indent=2))
        return
    for run in out["items"]:
        typer.echo(f"{run['item_id']}\t{run['id']}\t{run['status']}\t{_candidate_label(run['candidate'])}")
    typer.echo(f"queued: {len(out['items'])}  skipped (already active): {out['skipped']}", err=True)


@testbench_app.command("rate")
def rate(
    item_id: int = typer.Argument(..., help="Testbench item id."),
    run_id: int = typer.Argument(..., help="Run id of that item."),
    score: Optional[int] = typer.Argument(None, min=1, max=5, help="1 (unusable) .. 5 (perfect); omit with --clear."),
    note: Optional[str] = typer.Option(None, "--note", help="What was good or wrong."),
    clear: bool = typer.Option(False, "--clear", help="Remove the rating."),
):
    """Rate how good a completed run's output is (organization admin)."""
    if clear == (score is not None):
        fail("give a score 1-5, or --clear")
    client = connect_hub()
    try:
        run = client.testbench_rate_run(item_id, run_id, None if clear else score, note)
    except ResonaAPIError as e:
        _api_fail(e)
    except httpx.HTTPError as e:
        fail(f"hub request failed: {e}")
    typer.echo(f"{run['id']}\trating: {run['rating'] if run['rating'] is not None else '-'}")


@testbench_app.command("status")
def status():
    """Show whether the testbench is enabled and how many items, corrected items and runs exist."""
    client = connect_hub()
    try:
        s = client.testbench_status()
    except ResonaAPIError as e:
        _api_fail(e)
    except httpx.HTTPError as e:
        fail(f"hub request failed: {e}")
    typer.echo(f"enabled: {str(s['enabled']).lower()}")
    typer.echo(f"items: {s['items']}  corrected: {s['corrected']}  runs: {s['runs']}")
    if not s["enabled"]:
        typer.echo(_ENABLE_HINT, err=True)
