"""Run AJ's ``pdm-backend`` as a scratch server on 127.0.0.1 for the integration tests.

The checkout is ``..\\pdm-backend-local`` next to the add-in repo (``PDM_BACKEND_PATH``
overrides), run with its own ``.venv`` (``PDM_BACKEND_PYTHON`` overrides). Every
instance gets its own database and vault folder under the test's scratch folder; the
checkout's ``.data`` is never used. Fixtures built on this live in ``conftest.py``.
"""

from __future__ import annotations

import importlib.util
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BACKEND_PATH = Path.home() / "source" / "repos" / "Errrniie" / "pdm-backend-local"
USERS = (("dev@local", "Dev User", "engineer"),)


def backend_path() -> Path:
    return Path(os.environ.get("PDM_BACKEND_PATH") or DEFAULT_BACKEND_PATH)


def backend_python() -> Path:
    return Path(os.environ.get("PDM_BACKEND_PYTHON") or backend_path() / ".venv" / "Scripts" / "python.exe")


def backend_problem() -> str:
    """Why the local server cannot run, or ""."""
    if not (backend_path() / "main.py").is_file():
        return f"pdm-backend not found at {backend_path()}"
    if not backend_python().is_file():
        return f"no Python for pdm-backend at {backend_python()}"
    probe = subprocess.run([str(backend_python()), "-c", "import fastapi, uvicorn, sqlmodel, multipart, alembic"],
                           capture_output=True, timeout=120)
    return "" if probe.returncode == 0 else "pdm-backend's requirements are not installed"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def closed_port_url() -> str:
    """URL of a port nothing listens on."""
    return f"http://127.0.0.1:{free_port()}"


def _wait_health(url: str, proc: subprocess.Popen, timeout: float = 60.0) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited early with code {proc.returncode}")
        try:
            with opener.open(url + "/health", timeout=1.0) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            time.sleep(0.1)
    raise RuntimeError("server did not answer /health in time")


def _env(data: Path, dev_user: str | None) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("DEV_USER", None)
    env["DB_URL"] = f"sqlite:///{(data / 'pdm.db').resolve().as_posix()}"
    env["VAULT_DIR"] = str((data / "vault").resolve())
    env["PDM_ENV"] = "development"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if dev_user is not None:
        env["DEV_USER"] = dev_user
    return env


@contextmanager
def running_server(data_dir: Path, dev_user: str | None = "dev@local") -> Iterator[str]:
    """Run the backend on a free port with ``dev_user`` as identity (None = unset -> 401)."""
    data = Path(data_dir)
    data.mkdir(parents=True, exist_ok=True)
    env = _env(data, dev_user)
    python = str(backend_python())

    def run(*args: str) -> None:
        done = subprocess.run([python, *args], cwd=backend_path(), env=env, capture_output=True, text=True, timeout=120)
        if done.returncode != 0:
            raise RuntimeError(f"{' '.join(args)} failed: {done.stderr[-2000:]}")

    run("-m", "alembic", "upgrade", "head")
    for user in USERS:
        run("add_user.py", *user)
    port = free_port()
    log = data / "server.log"
    with open(log, "wb") as out:
        proc = subprocess.Popen(
            [python, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=backend_path(), env=env, stdout=out, stderr=subprocess.STDOUT,
        )
        url = f"http://127.0.0.1:{port}"
        try:
            _wait_health(url, proc)
            yield url
        finally:
            proc.kill()
            proc.wait(timeout=10)


def load_seed_tool():
    """Import ``tools/seed_server.py`` by path."""
    path = PROJECT_ROOT / "tools" / "seed_server.py"
    spec = importlib.util.spec_from_file_location("seed_server", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["seed_server"] = module
    spec.loader.exec_module(module)
    return module
