"""Shared e2e stack: B2B + Moderation + B2C as real uvicorn processes."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


class LossyLink:
    """The network between B2C and the live B2B: transparent unless a fault is armed.

    ``lose_answer(path)`` — B2B processes the next such request, B2C gets no usable answer.
    ``hold_back(path)``   — the next such request does not reach B2B until ``deliver_held()``.
    """

    def __init__(self, target: str):
        self.target = target
        self.held: list[tuple[str, dict[str, str], bytes]] = []
        self._faults: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        link = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _handle(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                headers = {k: v for k, v in self.headers.items() if k.lower() in {"content-type", "x-service-key"}}
                fault = link._take_fault(self.path)
                if fault == "hold_back":
                    link.held.append((self.path, headers, body))
                    return self._answer(504, b"{}")
                response = httpx.request(self.command, link.target + self.path, headers=headers, content=body, timeout=10)
                if fault == "lose_answer":
                    return self._answer(504, b"{}")
                return self._answer(response.status_code, response.content)

            do_GET = do_POST = _handle

            def _answer(self, status: int, content: bytes):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                if status != 204:
                    self.wfile.write(content)

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def _take_fault(self, path: str) -> str | None:
        with self._lock:
            for i, (suffix, fault) in enumerate(self._faults):
                if path.endswith(suffix):
                    del self._faults[i]
                    return fault
        return None

    def lose_answer(self, path: str) -> None:
        self._faults.append((path, "lose_answer"))

    def hold_back(self, path: str) -> None:
        self._faults.append((path, "hold_back"))

    def all_faults_happened(self) -> bool:
        return not self._faults

    def deliver_held(self) -> list[httpx.Response]:
        held, self.held = self.held, []
        return [httpx.post(self.target + path, headers=h, content=b, timeout=10) for path, h, b in held]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("e2e")
    ports = {"b2b": _free_port(), "moderation": _free_port(), "b2c": _free_port()}
    url = {name: f"http://127.0.0.1:{port}" for name, port in ports.items()}
    base_env = {**os.environ, "JWT_SECRET": JWT_SECRET}
    link = LossyLink(url["b2b"])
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
            "B2B_BASE_URL": link.url,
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
            "b2c_to_b2b": link,
            "b2c_env": envs["b2c"],
            "jwt_secret": JWT_SECRET,
        }
    finally:
        for proc in procs:
            proc.terminate()
        for proc in procs:
            proc.wait(timeout=10)
        link.close()
