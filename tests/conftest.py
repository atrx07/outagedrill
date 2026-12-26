from __future__ import annotations

import http.client
import json
import threading
from typing import Any, Callable

import pytest

from outagedrill.plan import Plan, parse_plan
from outagedrill.proxy import DrillHTTPServer, create_server, server_base_url


class ProxyHandle:
    """Small HTTP client bound to a running in-process proxy."""

    def __init__(self, server: DrillHTTPServer, base_url: str) -> None:
        self.server = server
        self.base_url = base_url
        self.host, self.port = server.server_address[:2]

    def request(
        self,
        payload: Any = None,
        *,
        path: str = "/v1/chat/completions",
        method: str = "POST",
        headers: dict[str, str] | None = None,
        raw_body: bytes | None = None,
        timeout: float = 5.0,
    ) -> tuple[int, dict[str, str], bytes]:
        if raw_body is not None:
            body = raw_body
        elif payload is not None:
            body = json.dumps(payload).encode("utf-8")
        else:
            body = json.dumps({"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
        send_headers = {"Content-Type": "application/json"}
        if headers:
            send_headers.update(headers)
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=send_headers)
            response = conn.getresponse()
            data = response.read()
            response_headers = {key.lower(): value for key, value in response.getheaders()}
            return response.status, response_headers, data
        finally:
            conn.close()

    def json_request(self, payload: Any = None, **kwargs: Any) -> tuple[int, dict[str, str], Any]:
        status, headers, data = self.request(payload, **kwargs)
        return status, headers, json.loads(data.decode("utf-8"))

    def get_json(self, path: str) -> tuple[int, Any]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            return response.status, json.loads(response.read().decode("utf-8"))
        finally:
            conn.close()

    def stream(
        self,
        payload: dict[str, Any] | None = None,
        *,
        path: str = "/v1/chat/completions",
        headers: dict[str, str] | None = None,
        timeout: float = 5.0,
    ) -> tuple[int, dict[str, str], list[str]]:
        body = {"model": "test-model", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
        if payload:
            body.update(payload)
        send_headers = {"Content-Type": "application/json"}
        if headers:
            send_headers.update(headers)
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            conn.request("POST", path, body=json.dumps(body).encode("utf-8"), headers=send_headers)
            response = conn.getresponse()
            response_headers = {key.lower(): value for key, value in response.getheaders()}
            lines: list[str] = []
            while True:
                raw = response.readline()
                if not raw:
                    break
                lines.append(raw.decode("utf-8", errors="replace"))
            return response.status, response_headers, lines
        finally:
            conn.close()

    def drop_request(self, payload: Any = None, *, path: str = "/v1/chat/completions") -> str:
        """Send a non-streaming POST expecting the proxy to drop the connection."""

        body = json.dumps(payload or {"model": "test-model", "messages": [{"role": "user", "content": "hi"}]})
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            conn.request("POST", path, body=body, headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            response.read()
            return f"status:{response.status}"
        except (http.client.HTTPException, ConnectionError, OSError) as exc:
            return type(exc).__name__
        finally:
            conn.close()


@pytest.fixture
def make_proxy() -> Callable[..., ProxyHandle]:
    servers: list[tuple[DrillHTTPServer, threading.Thread]] = []

    def _make(plan: Plan | dict[str, Any], **kwargs: Any) -> ProxyHandle:
        resolved = parse_plan(plan) if isinstance(plan, dict) else plan
        server = create_server(resolved, **kwargs)
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        thread.start()
        servers.append((server, thread))
        return ProxyHandle(server, server_base_url(server))

    yield _make

    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture
def proxy(make_proxy: Callable[..., ProxyHandle]) -> ProxyHandle:
    """Default proxy: no scripted steps, mock mode."""

    return make_proxy({"name": "unit", "steps": []})
