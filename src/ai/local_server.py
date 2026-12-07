"""
Start the local model server (Ollama) only when a question needs it.

Nothing starts Ollama ahead of time. When the local client can't reach the
server, it calls `ensure_running()`, which (for a localhost URL with
`ollama` installed) starts `ollama serve`, waits until it answers, and
stops it again when this process exits. A server that was already running,
or one started by someone else, is used as is and never stopped.

The PID of a server started here is written to PID_FILE, so start.sh can
stop it if the dashboard is killed before it can clean up.
"""
from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

PID_FILE = Path.home() / ".cache" / "market-atlas" / "ollama.pid"
LOG_FILE = Path(tempfile.gettempdir()) / "market-atlas-ollama.log"
START_TIMEOUT_S = 20.0
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

_lock = threading.Lock()
_proc: subprocess.Popen | None = None


def is_up(base_url: str, timeout: float = 1.0) -> bool:
    """True if an Ollama server answers at `base_url`."""
    try:
        httpx.get(f"{base_url}/api/tags", timeout=timeout).raise_for_status()
        return True
    except httpx.HTTPError:
        return False


def can_start(base_url: str) -> bool:
    """True if `base_url` is on this machine and `ollama` is installed."""
    return urlparse(base_url).hostname in _LOCAL_HOSTS and shutil.which("ollama") is not None


def ensure_running(base_url: str) -> str | None:
    """
    None once a server answers at `base_url`, starting one here if needed;
    otherwise a short message saying why it couldn't be started.
    """
    global _proc
    with _lock:  # one start, however many sessions ask at once
        if is_up(base_url):
            return None
        parsed = urlparse(base_url)
        if parsed.hostname not in _LOCAL_HOSTS:
            return f"Ollama isn't reachable at {base_url}. Start it there and try again."
        exe = shutil.which("ollama")
        if not exe:
            return "This question needs Ollama, but it isn't installed (`brew install ollama`)."
        if _proc is None or _proc.poll() is not None:
            with open(LOG_FILE, "ab") as log:
                _proc = subprocess.Popen(
                    [exe, "serve"],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    env=dict(os.environ, OLLAMA_HOST=parsed.netloc),
                )
            _write_pid(_proc.pid)
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline:
            if is_up(base_url):
                return None
            if _proc.poll() is not None:
                break
            time.sleep(0.25)
        return f"Ollama didn't start; see {LOG_FILE}."


def started_here() -> bool:
    """True while a server started by this process is running."""
    return _proc is not None and _proc.poll() is None


def stop() -> None:
    """Stop the server this process started, if any. Runs at exit."""
    global _proc
    proc, _proc = _proc, None
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    if proc is not None:
        _clear_pid(proc.pid)


atexit.register(stop)


def model_downloaded(model: str) -> bool | None:
    """
    Whether `model` is in Ollama's model folder, read from disk so the
    server doesn't have to run. None if the folder can't be found.
    """
    root = Path(os.environ.get("OLLAMA_MODELS") or Path.home() / ".ollama" / "models")
    manifests = root / "manifests"
    if not manifests.is_dir():
        return None
    name, _, tag = model.partition(":")
    parts = name.split("/")
    # A registry host ("hf.co/user/model") only ever comes before a "/";
    # a bare name with a dot ("qwen3.8") is a library model.
    if len(parts) == 1 or "." not in parts[0]:
        parts = ["registry.ollama.ai"] + (["library"] if len(parts) == 1 else []) + parts
    return manifests.joinpath(*parts, tag or "latest").is_file()


def _write_pid(pid: int) -> None:
    try:
        PID_FILE.parent.mkdir(parents=True, exist_ok=True)
        PID_FILE.write_text(f"{pid}\n")
    except OSError:
        pass


def _clear_pid(pid: int) -> None:
    try:
        if PID_FILE.read_text().strip() == str(pid):
            PID_FILE.unlink()
    except OSError:
        pass
