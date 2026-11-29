"""Write (or check) ``contract/omr/*.schema.json``: the published JSON Schemas of form OMR.

One file per model in ``resona_job_core.omr.SCHEMA_FILES`` (form layout ``omr-layout/v1``,
the SurveyJS question ``omr`` extension, the result ``omr-result/v1``), serialized with
sorted keys and two-space indent. ``packages/job-core/tests/test_omr.py`` fails when they
are stale.

    uv run python scripts/gen_omr_schemas.py            # rewrite contract/omr/ (just contract)
    uv run python scripts/gen_omr_schemas.py --check    # exit 1 if any file is stale
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

DEFAULT_OUT = Path(__file__).resolve().parents[1] / "contract" / "omr"
COMMAND = "uv run python scripts/gen_omr_schemas.py"


def render(schema: dict) -> str:
    return json.dumps(schema, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def documents() -> dict[str, str]:
    from resona_job_core.omr import omr_json_schemas

    return {name: render(schema) for name, schema in omr_json_schemas().items()}


def stale(out: Path) -> list[str]:
    """File names under ``out`` that differ from the models (missing ones included)."""
    return [
        name for name, text in documents().items()
        if not (out / name).exists() or (out / name).read_text(encoding="utf-8") != text
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--check", action="store_true", help="fail if a file in --out differs from the models")
    args = parser.parse_args(argv)

    if args.check:
        names = stale(args.out)
        if names:
            print(f"{', '.join(names)} in {args.out} stale; run {COMMAND}", file=sys.stderr)
            return 1
        print(f"{args.out} matches the OMR models", file=sys.stderr)
        return 0
    args.out.mkdir(parents=True, exist_ok=True)
    for name, text in documents().items():
        (args.out / name).write_text(text, encoding="utf-8")
    print(f"wrote {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
