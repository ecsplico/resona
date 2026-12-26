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
import urllib.request
from pathlib import Path

BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/{revision}/{family}/{lang}/{name}/{quality}/{voice}{ext}"
VOICE = re.compile(r"^(?P<family>[a-z]+)_(?P<region>[A-Z]+)-(?P<name>[^-]+)-(?P<quality>[a-z_]+)$")


def fetch(url: str, dest: Path, sha256: str) -> None:
    digest = hashlib.sha256()
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url, timeout=120) as response, tmp.open("wb") as out:
        while chunk := response.read(1 << 20):
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != sha256:
        tmp.unlink()
        sys.exit(f"{dest.name}: sha256 {digest.hexdigest()} does not match the manifest ({sha256})")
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
