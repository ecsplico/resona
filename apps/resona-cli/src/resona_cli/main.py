import sys
import os
from pathlib import Path
from typing import Optional

import typer

from .doc import doc_files
from .engines import engines_app
from .eval_cli import eval_app
from .jobs_cli import jobs_app
from .omr import omr_scan
from .postprocess import postprocess_files
from .profiles import profiles_app
from .settings_cli import settings_app
from .watch import watch_directory
from .transcribe import transcribe_files
from .speech import speak
from .testbench_cli import testbench_app
from .webhooks_cli import webhooks_app
from .worker_cli import worker_app

app = typer.Typer(help="resona CLI")

app.add_typer(engines_app, name="engines", help="Manage engine server addresses.")
app.add_typer(profiles_app, name="profiles", help="Manage postprocessing profiles.")
app.add_typer(jobs_app, name="jobs", help="Inspect and manage hub jobs.")
app.add_typer(settings_app, name="settings", help="Organization settings stored on the hub.")
app.add_typer(eval_app, name="eval", help="Evaluate execution profiles against the corpus; promote baselines.")
app.add_typer(testbench_app, name="testbench", help="Contribute recordings and scans to the hub testbench.")
app.add_typer(webhooks_app, name="webhooks", help="Register job webhook endpoints (organization admin).")
app.add_typer(worker_app, name="worker", help="Prepare, run and install an outbound pull worker for the hub.")
app.command("watch")(watch_directory)
app.command("transcribe")(transcribe_files)
app.command("doc")(doc_files)
app.command("omr")(omr_scan)
app.command("postprocess")(postprocess_files)
app.command("speech")(speak)


def _check_missing(modules):
    """Return list of modules whose import spec cannot be found."""
    import importlib.util
    return [m for m in modules if importlib.util.find_spec(m) is None]


def _require_modules(*modules: str) -> None:
    """Check each module is importable; raise typer.Exit with a reinstall hint on failure."""
    missing = _check_missing(modules)
    if missing:
        typer.echo(
            f"Missing dependencies for this command: {', '.join(missing)}.\n"
            f"These ship with the base resona-cli install — reinstall it:\n"
            f"  uv tool install --reinstall --from ./apps/resona-cli resona-cli",
            err=True,
        )
        raise typer.Exit(2)


@app.command()
def rec():
    """Launch the audio recorder TUI."""
    _require_modules("textual", "sounddevice", "soundfile")
    from .micrec import run_mic_rec_app
    run_mic_rec_app()


_ENGINE_EXTRA = {
    "whisper": "whisper", "voxtral": "voxtral", "mlx-whisper": "mlx",
    "whisper-cpp": "whisper-cpp", "lightning-mlx": "lightning-mlx", "parakeet": "parakeet",
}


def _resolve_live_engine(engine: Optional[str]) -> str:
    """Pick the in-process engine for `resona live`.

    Order: flag > RESONA_ENGINE > config.json default_engine (when pinned) >
    platform default. Validates the engine is installed and exports
    RESONA_ENGINE so the in-process transcriber singleton loads it. Exits with
    an install hint when the requested engine is not available.
    """
    from resona_asr_core.registry import installed_engines, recommended_engine
    from resona_client.config import EngineConfig

    installed = installed_engines()
    configured = EngineConfig.load().default_engine
    # "auto" means "let the platform decide" — don't treat it as a pin.
    pinned = configured if configured and configured != "auto" else None
    selected = engine or os.getenv("RESONA_ENGINE") or pinned or recommended_engine()
    if selected not in installed:
        hint = _ENGINE_EXTRA.get(selected)
        extra = (
            f"\nInstall it with:  uv tool install --reinstall --from ./apps/resona-cli "
            f"'resona-cli[{hint}]'" if hint else ""
        )
        typer.echo(
            f"Engine {selected!r} is not installed. Available: {', '.join(installed)}.{extra}",
            err=True,
        )
        raise typer.Exit(2)
    os.environ["RESONA_ENGINE"] = selected
    return selected


@app.command()
def live(
    file: Optional[str] = typer.Argument(
        None, help="Markdown document to open (prompted for a filename if omitted). "
                    "Created on first save/recording if it doesn't exist."),
    language: str = typer.Option("de", "--language", "-l", help="Transcription language (e.g. de, en)."),
    engine: Optional[str] = typer.Option(None, "--engine", "-e",
        help="Local engine to run in-process (default: fastest installed — lightning-mlx, then mlx-whisper, whisper-cpp, faster-whisper on Apple Silicon; else faster-whisper)."),
    remote: Optional[str] = typer.Option(None, "--remote", "-r",
        help="Stream to a remote server instead of running locally (forces every document into "
             "continuous Live mode — push-to-talk is local-only). Without --engine: an "
             "engine-server /ws/live (e.g. ws://host:7001). With --engine: a resona-api "
             "/v1/listen gateway (e.g. http://host:7000), where --engine picks the backend "
             "(deepgram, elevenlabs, or a local engine name)."),
    debug: bool = typer.Option(False, "--debug", help="Show a Logs tab capturing internal log output."),
):
    """Launch the Resona Live TUI.

    Each open document defaults to push-to-talk (tap F8 to record a segment,
    tap again to stop) with a per-document Live switch (ctrl+l) to flip it
    into continuous streaming transcription instead. Create more documents
    with ctrl+n, switch between them with ctrl+pagedown/ctrl+pageup.
    """
    _require_modules("textual", "sounddevice", "soundfile", "soxr", "resona_asr_core")
    import logging
    import threading
    from dotenv import load_dotenv
    import sounddevice as sd

    load_dotenv()

    # Pre-empt tqdm's lazy multiprocessing write-lock with a threading lock.
    # When the ASR model loads inside the Textual app, Textual has already
    # redirected the stdio fds; tqdm's first progress bar would otherwise try
    # to spawn multiprocessing's resource_tracker via fork_exec and crash with
    # "ValueError: bad value(s) in fds_to_keep". A threading lock spawns nothing.
    try:
        from tqdm import tqdm as _tqdm
        _tqdm.set_lock(threading.RLock())
    except Exception:
        pass

    if remote:
        _require_modules("websockets")
        if engine:
            typer.echo(f"Live (remote gateway): {remote} engine={engine}", err=True)
        else:
            typer.echo(f"Live (remote): {remote}", err=True)
    else:
        selected_engine = _resolve_live_engine(engine)
        typer.echo(f"Live engine: {selected_engine}", err=True)

    logging.root.handlers.clear()
    logging.root.addHandler(logging.NullHandler())

    sample_rate = int(os.getenv("SAMPLE_RATE", 44100))
    channels = int(os.getenv("CHANNELS", 1))
    try:
        sd.check_input_settings(device=None, samplerate=sample_rate, channels=channels)
    except Exception as e:
        sys.stderr.write(f"Error initializing audio input: {e}\n")
        raise typer.Exit(1)

    from .live_ui import LiveApp
    LiveApp(
        file=Path(file) if file else None,
        engine=selected_engine if not remote else engine,
        language=language,
        remote=remote,
        remote_engine=engine if remote else None,
        debug=debug,
    ).run()


@app.command()
def ui():
    """Launch the record-and-transcribe TUI (records, submits job, shows result)."""
    _require_modules("textual", "sounddevice", "soundfile")
    import logging
    from dotenv import load_dotenv
    import sounddevice as sd

    load_dotenv()

    logging.root.handlers.clear()
    logging.root.addHandler(logging.NullHandler())

    output_dir = os.getenv("FILE_PATH", os.path.join(os.getcwd(), "data", "files"))
    sample_rate = int(os.getenv("SAMPLE_RATE", 44100))
    channels = int(os.getenv("CHANNELS", 1))

    os.makedirs(output_dir, exist_ok=True)

    try:
        sd.check_input_settings(device=None, samplerate=sample_rate, channels=channels)
    except Exception as e:
        sys.stderr.write(f"Error initializing audio input: {e}\n")
        raise typer.Exit(1)

    from .ui import WSUIApp
    WSUIApp().run()


if __name__ == "__main__":
    app()
