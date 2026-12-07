"""Shared e2e stack: B2B + Moderation + B2C as real uvicorn processes."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
JWT_SECRET = "dev-secret-change-me"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_ready(url: str, proc: subprocess.Popen) -> None:
    deadline = time.time() + 30
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"service for {url} exited early with {proc.returncode}")
        try:
            httpx.get(url, timeout=1)
            return
        except httpx.HTTPError:
            time.sleep(0.2)
    raise RuntimeError(f"{url} did not start")


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("e2e")
    ports = {"b2b": _free_port(), "moderation": _free_port(), "b2c": _free_port()}
    url = {name: f"http://127.0.0.1:{port}" for name, port in ports.items()}
    base_env = {**os.environ, "JWT_SECRET": JWT_SECRET}
    envs = {
        "b2b": {
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp}/b2b.db",
            "MODERATION_BASE_URL": url["moderation"],
            "MODERATION_SERVICE_KEY": "dev-service-key",
            # Deliver inventory events (SKU_OUT_OF_STOCK) to the live B2C in this stack.
            "B2C_BASE_URL": url["b2c"],
            "B2C_SERVICE_KEY": "dev-service-key",
        },
        "moderation": {
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp}/moderation.db",
            "B2B_BASE_URL": url["b2b"],
            "B2B_SERVICE_KEY": "moderation-service-key",
        },
        "b2c": {
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp}/b2c.db",
            "B2B_BASE_URL": url["b2b"],
            "B2B_SERVICE_KEY": "b2c-service-key",
            "SERVICE_KEY": "dev-service-key",
            "CANCEL_WORKER_ENABLED": "false",
        },
    }
    procs = []
    try:
        for name in ("b2b", "moderation", "b2c"):
            proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(ports[name]), "--log-level", "warning"],
                cwd=ROOT / "services" / name,
                env={**base_env, **envs[name]},
            )
            procs.append(proc)
            _wait_ready(url[name] + "/openapi.json", proc)
        yield {
            **url,
            "b2b_db": str(tmp / "b2b.db"),
            "b2c_db": str(tmp / "b2c.db"),
            "b2b_proc": procs[0],
            "jwt_secret": JWT_SECRET,
        }
    finally:
        for proc in procs:
            proc.terminate()
        for proc in procs:
            proc.wait(timeout=10)
