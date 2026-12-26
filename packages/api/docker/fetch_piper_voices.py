"""Download the Piper voices of piper-voices.json into a directory (hub image build).

Each voice comes from the pinned revision of huggingface.co/rhasspy/piper-voices
and must match its SHA-256 in the manifest; any mismatch fails the build.
Stdlib only: runs in the image builder before the venv is used.

    python fetch_piper_voices.py piper-voices.json /app/piper-voices
"""
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/{revision}/{family}/{lang}/{name}/{quality}/{voice}{ext}"
ATTEMPTS = 3
BACKOFF_SECONDS = 2  # doubled after every failed attempt
RETRY_STATUS = {429, 500, 502, 503, 504}
VOICE = re.compile(r"^(?P<family>[a-z]+)_(?P<region>[A-Z]+)-(?P<name>[^-]+)-(?P<quality>[a-z_]+)$")


def download(url: str, tmp: Path, *, attempts: int = ATTEMPTS, sleep=time.sleep) -> str:
    """Write ``url`` to ``tmp``, return its SHA-256. Retries 429/5xx and broken
    connections with a short backoff; any other HTTP error fails at once."""
    for attempt in range(1, attempts + 1):
        digest = hashlib.sha256()
        try:
            with urllib.request.urlopen(url, timeout=120) as response, tmp.open("wb") as out:
                while chunk := response.read(1 << 20):
                    digest.update(chunk)
                    out.write(chunk)
            return digest.hexdigest()
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRY_STATUS or attempt == attempts:
                raise
            reason = f"HTTP {exc.code}"
        except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
            if attempt == attempts:
                raise
            reason = type(exc).__name__
        delay = BACKOFF_SECONDS * 2 ** (attempt - 1)
        print(f"{tmp.name}: {reason}, retrying in {delay} s", file=sys.stderr)
        sleep(delay)
    raise AssertionError("unreachable")


def fetch(url: str, dest: Path, sha256: str) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    actual = download(url, tmp)
    if actual != sha256:
        tmp.unlink()
        sys.exit(f"{dest.name}: sha256 {actual} does not match the manifest ({sha256})")
    tmp.rename(dest)


def main(manifest_path: str, out_dir: str) -> None:
    manifest = json.loads(Path(manifest_path).read_text())
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for voice, hashes in manifest["voices"].items():
        match = VOICE.match(voice)
        if match is None:
            sys.exit(f"{voice}: not a Piper voice id (<lang>_<REGION>-<name>-<quality>)")
        parts = match.groupdict()
        for ext, key in ((".onnx", "onnx_sha256"), (".onnx.json", "json_sha256")):
            url = BASE.format(revision=manifest["revision"], family=parts["family"],
                              lang=f"{parts['family']}_{parts['region']}", name=parts["name"],
                              quality=parts["quality"], voice=voice, ext=ext)
            fetch(url, out / f"{voice}{ext}", hashes[key])
        print(f"piper voice {voice}")


if __name__ == "__main__":
    main(*sys.argv[1:])
