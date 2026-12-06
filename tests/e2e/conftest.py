"""End-to-end fixtures: the stub server (uvicorn), which serves both the API and the web
frontend (ui/, mounted by api/web.py).

Run with `uv run pytest -m e2e` (once: `uv run playwright install chromium`). The
default `uv run pytest` skips these tests (`-m "not e2e"` in pyproject.toml).

The server runs in a subprocess with a clean environment: no provider keys, no `.env`
(ENV_FILE points at an empty file), LangSmith tracing off, the disk cache off and chat
history and the knowledge base in temp files, so nothing leaves the machine.
"""

import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
STARTUP_SECONDS = 60


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def clean_env(tmp: Path, **extra: str) -> dict[str, str]:
    """os.environ without settings, keys or tracing variables, plus offline settings."""
    from core.config import Settings

    drop = {name.upper() for name in Settings.model_fields} | {"VIRTUAL_ENV"}
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in drop and not k.upper().startswith(("LANGSMITH_", "LANGCHAIN_"))
    }
    env_file = tmp / ".env"
    env_file.touch()
    env.update(
        ENV_FILE=str(env_file),
        CHAT_DB=str(tmp / "chat.sqlite"),
        CHECKPOINT_DB=str(tmp / "checkpoints.sqlite"),
        CHROMA_DIR=str(tmp / "chroma"),
        CACHE_ENABLED="false",
        LANGSMITH_TRACING="false",
        PYTHONUNBUFFERED="1",
        **extra,
    )
    return env


def wait_until_up(url: str, proc: subprocess.Popen, log: Path) -> None:
    deadline = time.monotonic() + STARTUP_SECONDS
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited with {proc.returncode}:\n{log.read_text()[-3000:]}")
        try:
            if httpx.get(url, timeout=1).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"{url} did not come up in {STARTUP_SECONDS}s:\n{log.read_text()[-3000:]}")


def start(cmd: list[str], env: dict[str, str], health_url: str, log: Path) -> subprocess.Popen:
    with log.open("w") as out:
        proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        wait_until_up(health_url, proc, log)
    except Exception:
        proc.kill()
        raise
    return proc


def stop(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture(scope="session")
def e2e_tmp(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("e2e")


@pytest.fixture(scope="session")
def api_url(e2e_tmp: Path) -> Iterator[str]:
    """The stub server (tests/e2e/stub_app.py) on a free port: API and frontend."""
    port = free_port()
    cmd = [sys.executable, "-m", "uvicorn", "tests.e2e.stub_app:app", "--port", str(port), "--log-level", "warning"]
    url = f"http://127.0.0.1:{port}"
    results = e2e_tmp / "eval-results"
    results.mkdir(exist_ok=True)
    env = clean_env(e2e_tmp, EVAL_RESULTS_DIR=str(results))
    proc = start(cmd, env, f"{url}/health", e2e_tmp / "api.log")
    yield url
    stop(proc)


@pytest.fixture
def eval_results(e2e_tmp: Path, api_url: str) -> Iterator[Path]:
    """The folder the stub server's Evaluation page reads; emptied before and after a test."""
    folder = e2e_tmp / "eval-results"
    for f in folder.iterdir():
        f.unlink()
    yield folder
    for f in folder.iterdir():
        f.unlink()


@pytest.fixture(scope="session")
def base_url(api_url: str) -> str:
    """pytest-playwright's base URL. The API serves the frontend itself (api/web.py), so
    `page.goto("/")` opens the page."""
    return api_url
