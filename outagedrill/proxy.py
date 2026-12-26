"""Local fault-injecting proxy for LLM HTTP APIs.

The proxy is intentionally dependency-free and built on ``http.server`` +
``http.client``. Each incoming ``POST`` consumes the next step in the plan.
It can either answer with the built-in mock model or forward to a real
OpenAI-compatible / Anthropic upstream while injecting faults on the wire.
"""

from __future__ import annotations

import http.client
import json
import socket
import socketserver
import ssl
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Iterator, Mapping
from urllib.parse import urlsplit

from . import __version__
from .plan import Plan, Step, parse_upstream_url, build_upstream_target
from .protocol import (
    ANTHROPIC,
    OPENAI,
    UNKNOWN,
    Frame,
    choose_tool_name,
    corrupt_tool_frames,
    corrupt_tool_json,
    detect_protocol,
    empty_frames,
    empty_json,
    join_frames,
    json_bytes,
    make_error,
    make_truncated_args,
    meaningful_sse_event,
    mock_text_frames,
    mock_text_json,
    request_meta,
    terminal_sse_event,
)

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}
REQUEST_HEADER_SKIP = HOP_BY_HOP | {"host", "content-length", "accept-encoding"}
RESPONSE_HEADER_SKIP = HOP_BY_HOP | {"content-length", "content-type", "server", "date"}
SSE_HEADER_SKIP = {"cache-control"}
MAX_BODY_BYTES = 20 * 1024 * 1024


# ---------------------------------------------------------------------------
# State + records
# ---------------------------------------------------------------------------


@dataclass
class DrillRequest:
    """A single request observed by the proxy."""

    index: int
    method: str
    path: str
    protocol: str
    model: str
    stream: bool
    message_count: int
    tools: list[str]
    fault: str
    label: str
    injected: bool
    started_at: float
    status: int | str | None = None
    upstream: bool = False
    retry_after: float | None = None
    finished_at: float | None = None
    duration_ms: float | None = None
    response_preview: str = ""
    error: str | None = None

    @property
    def finished(self) -> bool:
        return self.finished_at is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "method": self.method,
            "path": self.path,
            "protocol": self.protocol,
            "model": self.model,
            "stream": self.stream,
            "message_count": self.message_count,
            "tools": list(self.tools),
            "fault": self.fault,
            "label": self.label,
            "injected": self.injected,
            "status": self.status,
            "upstream": self.upstream,
            "retry_after": self.retry_after,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "response_preview": self.response_preview,
            "error": self.error,
        }


class DrillState:
    """Thread-safe runtime state for one proxy server."""

    def __init__(
        self,
        plan: Plan,
        *,
        mode: str = "mock",
        upstream: str | None = None,
        upstream_timeout: float = 60.0,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        if mode not in {"mock", "upstream"}:
            raise ValueError("mode must be 'mock' or 'upstream'")
        if mode == "upstream" and not upstream:
            raise ValueError("upstream mode requires an upstream URL")
        if mode == "mock" and upstream:
            raise ValueError("an upstream URL is only valid in upstream mode")

        self.plan = plan
        self.mode = mode
        self.upstream = parse_upstream_url(upstream) if upstream else None
        self.upstream_timeout = upstream_timeout
        self.on_event = on_event
        self.t0 = time.monotonic()
        self._lock = threading.Lock()
        self._records: dict[int, DrillRequest] = {}
        self._next_index = 0

    def begin(self, method: str, path: str, protocol: str, meta: Mapping[str, Any]) -> tuple[DrillRequest, Step]:
        with self._lock:
            self._next_index += 1
            index = self._next_index
            step = self.plan.step_for(index)
            record = DrillRequest(
                index=index,
                method=method,
                path=path,
                protocol=protocol,
                model=str(meta.get("model", "drill-model")),
                stream=bool(meta.get("stream")),
                message_count=int(meta.get("message_count", 0)),
                tools=list(meta.get("tools", [])),
                fault=step.fault,
                label=step.label,
                injected=step.injected,
                started_at=round(time.monotonic() - self.t0, 6),
            )
            self._records[index] = record
            return record, step

    def finish(
        self,
        record: DrillRequest,
        status: int | str | None,
        *,
        upstream: bool = False,
        retry_after: float | None = None,
        response_preview: str = "",
        error: str | None = None,
    ) -> None:
        with self._lock:
            if record.finished:
                return
            now = time.monotonic() - self.t0
            record.status = status
            record.upstream = upstream
            record.retry_after = retry_after
            record.finished_at = round(now, 6)
            record.duration_ms = round(max(0.0, now - record.started_at) * 1000.0, 2)
            record.response_preview = response_preview[:240]
            record.error = error
            snapshot = record.to_dict()
        if self.on_event is not None:
            try:
                self.on_event(snapshot)
            except Exception:
                pass

    def records(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._records[index].to_dict() for index in sorted(self._records)]

    def stats(self) -> dict[str, Any]:
        records = self.records()
        by_fault: dict[str, int] = {}
        for item in records:
            by_fault[item["fault"]] = by_fault.get(item["fault"], 0) + 1
        return {
            "ok": True,
            "plan": self.plan.name,
            "mode": self.mode,
            "request_count": len(records),
            "injected_count": sum(1 for item in records if item["injected"]),
            "by_fault": by_fault,
            "requests": records,
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _BadRequest(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def format_retry_after(value: float | None) -> str | None:
    if value is None:
        return None
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.3f}".rstrip("0").rstrip(".")


def _error_protocol(protocol: str) -> str:
    return protocol if protocol in {OPENAI, ANTHROPIC} else OPENAI


def _forward_request_headers(headers: Mapping[str, str], body_length: int) -> dict[str, str]:
    forwarded: dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() in REQUEST_HEADER_SKIP:
            continue
        forwarded[key] = value
    forwarded["Accept-Encoding"] = "identity"
    forwarded["Content-Length"] = str(body_length)
    forwarded["Connection"] = "close"
    return forwarded


def _relay_response_headers(headers: list[tuple[str, str]], *, sse: bool = False) -> list[tuple[str, str]]:
    relayed: list[tuple[str, str]] = []
    for key, value in headers:
        lower = key.lower()
        if lower in RESPONSE_HEADER_SKIP:
            continue
        if sse and lower in SSE_HEADER_SKIP:
            continue
        relayed.append((key, value))
    return relayed


def _iter_sse_events(response: http.client.HTTPResponse) -> Iterator[bytes]:
    """Yield complete SSE events (bytes) as soon as each one arrives."""

    buffer = bytearray()
    while True:
        line = response.readline()
        if not line:
            if buffer:
                yield bytes(buffer)
            return
        buffer.extend(line)
        if line in (b"\n", b"\r\n"):
            yield bytes(buffer)
            buffer.clear()


def _preview_payload(payload: bytes, content_type: str) -> str:
    text = payload.decode("utf-8", errors="replace")
    if "json" in content_type.lower():
        try:
            obj = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return text[:200]
        return json.dumps(obj, ensure_ascii=False)[:200]
    return text[:200]


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------


class DrillHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"OutageDrill/{__version__}"
    sys_version = ""

    server: "DrillHTTPServer"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        """Silence the default stderr access log."""

    # -- low level response helpers ------------------------------------------------

    def _send_bytes(
        self,
        status: int,
        payload: bytes,
        *,
        content_type: str = "application/json; charset=utf-8",
        extra_headers: Mapping[str, str] | list[tuple[str, str]] | None = None,
    ) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        extra = extra_headers.items() if isinstance(extra_headers, Mapping) else (extra_headers or [])
        for key, value in extra:
            if key.lower() in HOP_BY_HOP | {"content-length", "content-type"}:
                continue
            self.send_header(key, value)
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)
            self.wfile.flush()

    def _send_json(
        self,
        status: int,
        payload: bytes | dict[str, Any],
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        if isinstance(payload, dict):
            payload = json_bytes(payload)
        self._send_bytes(status, payload, extra_headers=extra_headers)

    def _start_sse(
        self,
        *,
        status: int = 200,
        content_type: str = "text/event-stream; charset=utf-8",
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        for key, value in extra_headers or []:
            if key.lower() in HOP_BY_HOP | {"content-length", "content-type", "cache-control"}:
                continue
            self.send_header(key, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.flush()

    def _write(self, data: bytes) -> None:
        self.wfile.write(data)
        self.wfile.flush()

    def _write_frames(self, frames: list[Frame]) -> None:
        self._start_sse()
        self._write(join_frames(frames))

    def _drop_connection(self) -> None:
        """Abruptly close the TCP connection without sending a response."""

        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.connection.close()
        except OSError:
            pass

    # -- management endpoints ------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        try:
            parsed = urlsplit(self.path)
            if parsed.path == "/__outagedrill/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": "outagedrill",
                        "version": __version__,
                        "plan": self.server.state.plan.name,
                        "mode": self.server.state.mode,
                    },
                )
                return
            if parsed.path == "/__outagedrill/stats":
                self._send_json(200, self.server.state.stats())
                return
            self._send_json(
                404,
                {"error": {"message": f"Not found: GET {parsed.path}", "type": "not_found_error", "param": None, "code": "not_found"}},
            )
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    # -- POST handling -------------------------------------------------------------

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        record: DrillRequest | None = None
        try:
            record = self._handle_post()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
            if record is not None and not record.finished:
                self.server.state.finish(record, "dropped", error="client disconnected")
        except Exception as exc:  # pragma: no cover - defensive last resort
            state = self.server.state
            if record is not None and not record.finished:
                state.finish(record, 500, error=f"internal error: {exc}")
            try:
                protocol = detect_protocol(urlsplit(self.path).path or "/")
                self._send_json(500, make_error(_error_protocol(protocol), 500, "OutageDrill internal error."))
            except Exception:
                self.close_connection = True

    def _read_body(self) -> bytes:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            length = int(raw_length)
        except ValueError:
            raise _BadRequest(400, "Invalid Content-Length header.") from None
        if length < 0:
            raise _BadRequest(400, "Invalid Content-Length header.")
        if length > MAX_BODY_BYTES:
            raise _BadRequest(413, "Request body is too large for OutageDrill (limit: 20 MB).")
        data = self.rfile.read(length)
        if len(data) != length:
            raise _BadRequest(400, "Incomplete request body.")
        return data

    def _handle_post(self) -> DrillRequest | None:
        state = self.server.state
        parsed = urlsplit(self.path)
        path = parsed.path or "/"
        query = parsed.query
        protocol = detect_protocol(path)

        try:
            raw = self._read_body()
        except _BadRequest as exc:
            self._send_json(exc.status, make_error(_error_protocol(protocol), exc.status, exc.message))
            return None

        if protocol == UNKNOWN and state.mode == "mock":
            message = (
                f"OutageDrill's mock model only implements /chat/completions (OpenAI) and "
                f"/messages (Anthropic); got POST {path}. Start with --upstream to forward other endpoints."
            )
            self._send_json(404, {"error": {"message": message, "type": "not_found_error", "param": None, "code": "not_found"}})
            return None

        body: dict[str, Any] | None = None
        body_error = False
        if raw:
            try:
                decoded = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                decoded = None
                body_error = True
            if isinstance(decoded, dict):
                body = decoded
            elif protocol != UNKNOWN:
                body_error = True
        elif protocol != UNKNOWN:
            body_error = True

        if protocol != UNKNOWN and (body is None or body_error):
            self._send_json(400, make_error(protocol, 400, "Request body must be a JSON object."))
            return None

        if body is not None:
            meta = request_meta(body, protocol)
        else:
            meta = {"model": "unknown", "stream": False, "message_count": 0, "tools": []}

        record, step = state.begin("POST", self.path, protocol, meta)

        error_body = body if body is not None else {}
        if state.mode == "mock":
            self._serve_mock(record, step, error_body, protocol)
        else:
            self._serve_upstream(record, step, body, protocol, raw, path, query)
        return record

    # -- mock mode -----------------------------------------------------------------

    def _serve_mock(self, record: DrillRequest, step: Step, body: dict[str, Any], protocol: str) -> None:
        state = self.server.state
        fault = step.fault
        if fault == "delay":
            time.sleep(step.seconds or 0.0)
            fault = "pass"
        if fault in {"rate_limit", "server_error", "context_overflow", "timeout"}:
            self._serve_local_error(record, step, protocol)
            return
        if fault == "corrupt_tool_call":
            self._serve_tool_corruption(record, step, body, protocol)
            return
        if fault == "empty_content":
            self._serve_empty(record, body, protocol)
            return
        if fault == "stream_cut":
            if not record.stream:
                state.finish(record, "dropped", response_preview="connection dropped before response")
                self._drop_connection()
                return
            frames = mock_text_frames(protocol, self._request_id(record), record.model, state.plan.mock.text)
            self._serve_cut_frames(record, frames, step.after_chunks or 1)
            return

        # pass
        text = state.plan.mock.text
        if record.stream:
            frames = mock_text_frames(protocol, self._request_id(record), record.model, text)
            state.finish(record, 200, response_preview=text)
            self._write_frames(frames)
        else:
            payload = mock_text_json(protocol, self._request_id(record), record.model, text, body)
            state.finish(record, 200, response_preview=text)
            self._send_json(200, payload)

    @staticmethod
    def _request_id(record: DrillRequest) -> str:
        return f"drill-{record.index}"

    def _serve_cut_frames(self, record: DrillRequest, frames: list[Frame], after_chunks: int) -> None:
        limit = max(1, after_chunks)
        selected: list[Frame] = []
        seen = 0
        for frame in frames:
            # Never send the completion signal on a cut stream. If the response
            # has fewer meaningful chunks than ``after_chunks``, the cut happens
            # where the finish/done frames would have started.
            if frame.kind in {"finish", "done"}:
                break
            selected.append(frame)
            if frame.meaningful:
                seen += 1
                if seen >= limit:
                    break
        self.server.state.finish(
            record,
            200,
            response_preview=f"stream cut after {seen} content chunk(s)",
        )
        self._write_frames(selected)

    def _serve_empty(self, record: DrillRequest, body: dict[str, Any], protocol: str) -> None:
        if record.stream:
            frames = empty_frames(protocol, self._request_id(record), record.model)
            self.server.state.finish(record, 200, response_preview="(empty content)")
            self._write_frames(frames)
        else:
            payload = empty_json(protocol, self._request_id(record), record.model)
            self.server.state.finish(record, 200, response_preview="(empty content)")
            self._send_json(200, payload)

    def _serve_tool_corruption(
        self, record: DrillRequest, step: Step, body: dict[str, Any], protocol: str
    ) -> None:
        tool_name = choose_tool_name(body, protocol, step.tool_name)
        args = make_truncated_args(body, protocol, tool_name)
        mode = step.mode or "truncated"
        request_id = self._request_id(record)
        preview = f"tool call {tool_name} arguments={args}"
        if record.stream:
            frames = corrupt_tool_frames(protocol, request_id, record.model, tool_name, args, mode)
            self.server.state.finish(record, 200, response_preview=preview)
            self._write_frames(frames)
        else:
            payload = corrupt_tool_json(protocol, request_id, record.model, tool_name, args, body)
            self.server.state.finish(record, 200, response_preview=preview)
            self._send_json(200, payload)

    def _serve_local_error(self, record: DrillRequest, step: Step, protocol: str) -> None:
        state = self.server.state
        fault = step.fault
        headers: dict[str, str] = {}
        code: str | None = None
        retry_after: float | None = None
        preview = ""

        if fault == "rate_limit":
            status = 429
            retry_after = step.retry_after
            preview = step.message or f"Rate limit reached. Retry after {step.retry_after:g}s."
            code = "rate_limit_exceeded"
        elif fault == "server_error":
            status = step.status or 503
            retry_after = step.retry_after
            preview = step.message or f"Injected upstream outage (HTTP {status})."
        elif fault == "context_overflow":
            status = 400
            preview = step.message or "This request exceeds the model's maximum context length."
            code = "context_length_exceeded"
        elif fault == "timeout":
            time.sleep(step.seconds or 0.0)
            status = step.status or 504
            preview = step.message or f"Upstream request timed out after {step.seconds:g}s."
            code = "timeout"
        else:  # pragma: no cover - guarded by caller
            raise ValueError(f"not a local error fault: {fault}")

        header_value = format_retry_after(retry_after)
        if header_value is not None:
            headers["Retry-After"] = header_value

        payload = make_error(_error_protocol(protocol), status, preview, code=code)
        state.finish(record, status, retry_after=retry_after, response_preview=preview)
        self._send_json(status, payload, extra_headers=headers or None)

    # -- upstream mode -------------------------------------------------------------

    def _serve_upstream(
        self,
        record: DrillRequest,
        step: Step,
        body: dict[str, Any] | None,
        protocol: str,
        raw: bytes,
        path: str,
        query: str,
    ) -> None:
        state = self.server.state
        endpoint = state.upstream
        assert endpoint is not None  # enforced by DrillState
        fault = step.fault
        body_dict = body if body is not None else {}

        if fault == "delay":
            time.sleep(step.seconds or 0.0)
            fault = "pass"
        if fault in {"rate_limit", "server_error", "context_overflow", "timeout"}:
            self._serve_local_error(record, step, protocol)
            return
        if fault == "corrupt_tool_call":
            self._serve_tool_corruption(record, step, body_dict, protocol)
            return
        if fault == "empty_content":
            self._serve_empty(record, body_dict, protocol)
            return
        if fault == "stream_cut" and not record.stream:
            state.finish(record, "dropped", upstream=True, response_preview="connection dropped before upstream call")
            self._drop_connection()
            return

        target = build_upstream_target(endpoint, path, query)
        headers = _forward_request_headers(self.headers, len(raw))
        conn_cls = http.client.HTTPSConnection if endpoint.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(endpoint.host, endpoint.port, timeout=state.upstream_timeout)
        response: http.client.HTTPResponse | None = None
        try:
            try:
                conn.request("POST", target, body=raw, headers=headers)
                response = conn.getresponse()
            except Exception as exc:
                message = f"OutageDrill could not reach upstream {endpoint.original}: {exc}"
                state.finish(record, 502, upstream=True, response_preview=message, error=str(exc))
                self._send_json(502, make_error(_error_protocol(protocol), 502, message))
                return

            status = response.status
            content_type = response.getheader("Content-Type") or "application/json"
            is_sse = "text/event-stream" in content_type.lower() and status < 400

            if fault == "stream_cut" and is_sse:
                self._start_sse(
                    status=status,
                    content_type=content_type,
                    extra_headers=_relay_response_headers(response.getheaders(), sse=True),
                )
                count = 0
                limit = max(1, step.after_chunks or 1)
                for event in _iter_sse_events(response):
                    # Withhold completion signals so the stream is always left
                    # unfinished, even when it has fewer chunks than requested.
                    if terminal_sse_event(protocol, event):
                        break
                    self._write(event)
                    if meaningful_sse_event(protocol, event):
                        count += 1
                        if count >= limit:
                            break
                state.finish(
                    record,
                    status,
                    upstream=True,
                    response_preview=f"stream cut after {count} upstream chunk(s)",
                )
                return

            if is_sse:
                self._start_sse(
                    status=status,
                    content_type=content_type,
                    extra_headers=_relay_response_headers(response.getheaders(), sse=True),
                )
                preview = f"upstream SSE stream (HTTP {status})"
                finished = False
                for event in _iter_sse_events(response):
                    # Finalize before relaying the completion signal so a client
                    # that stops reading there still sees a finished record.
                    if not finished and terminal_sse_event(protocol, event):
                        state.finish(record, status, upstream=True, response_preview=preview)
                        finished = True
                    self._write(event)
                if not finished:
                    state.finish(record, status, upstream=True, response_preview=preview)
                return

            payload = response.read()
            preview = _preview_payload(payload, content_type)
            state.finish(record, status, upstream=True, response_preview=preview)
            self._send_bytes(
                status,
                payload,
                content_type=content_type,
                extra_headers=_relay_response_headers(response.getheaders()),
            )
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


class DrillHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, server_address: tuple[str, int], state: DrillState) -> None:
        self.state = state
        super().__init__(server_address, DrillHandler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind() resolves socket.getfqdn(host) just to fill in
        # ``server_name``. On macOS that reverse-DNS lookup can block for 30+
        # seconds, and the proxy never uses it, so bind without touching DNS.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port


def create_server(
    plan: Plan,
    *,
    mode: str = "mock",
    upstream: str | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    upstream_timeout: float = 60.0,
) -> DrillHTTPServer:
    """Create (but do not start) a configured proxy server."""

    state = DrillState(
        plan,
        mode=mode,
        upstream=upstream,
        upstream_timeout=upstream_timeout,
        on_event=on_event,
    )
    return DrillHTTPServer((host, port), state)


def server_base_url(server: DrillHTTPServer) -> str:
    host, port = server.server_address[:2]
    display_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else str(host)
    return f"http://{display_host}:{port}"
