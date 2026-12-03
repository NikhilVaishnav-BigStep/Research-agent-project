"""End-to-end fixtures: the stub API (uvicorn) and the Streamlit UI as real servers.

Run with `uv run pytest -m e2e` (once: `uv run playwright install chromium`). The
default `uv run pytest` skips these tests (`-m "not e2e"` in pyproject.toml).

Both servers run in subprocesses with a clean environment: no provider keys, no
`.env` (ENV_FILE points at an empty file), LangSmith tracing off, the disk cache off
and chat history in a temp file, so nothing leaves the machine.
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


def start_ui(tmp: Path, api_url: str, name: str) -> tuple[subprocess.Popen, str]:
    port = free_port()
    cmd = [
        sys.executable, "-m", "streamlit", "run", "ui/app.py",
        "--server.port", str(port),
        "--server.headless", "true",
        "--browser.gatherUsageStats", "false",
    ]  # fmt: skip
    url = f"http://127.0.0.1:{port}"
    proc = start(cmd, clean_env(tmp, API_URL=api_url), f"{url}/_stcore/health", tmp / f"{name}.log")
    return proc, url


@pytest.fixture(scope="session")
def e2e_tmp(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("e2e")


@pytest.fixture(scope="session")
def api_url(e2e_tmp: Path) -> Iterator[str]:
    """The stub API (tests/e2e/stub_app.py) on a free port."""
    port = free_port()
    cmd = [sys.executable, "-m", "uvicorn", "tests.e2e.stub_app:app", "--port", str(port), "--log-level", "warning"]
    url = f"http://127.0.0.1:{port}"
    proc = start(cmd, clean_env(e2e_tmp), f"{url}/health", e2e_tmp / "api.log")
    yield url
    stop(proc)


@pytest.fixture(scope="session")
def ui_url(e2e_tmp: Path, api_url: str) -> Iterator[str]:
    """The Streamlit UI, talking to the stub API."""
    proc, url = start_ui(e2e_tmp, api_url, "ui")
    yield url
    stop(proc)


@pytest.fixture(scope="session")
def ui_without_api_url(e2e_tmp: Path) -> Iterator[str]:
    """A second UI whose API_URL points at a port nothing listens on."""
    proc, url = start_ui(e2e_tmp, f"http://127.0.0.1:{free_port()}", "ui-no-api")
    yield url
    stop(proc)


@pytest.fixture(scope="session")
def base_url(ui_url: str) -> str:
    """pytest-playwright's base URL: `page.goto("/")` opens the UI."""
    return ui_url
