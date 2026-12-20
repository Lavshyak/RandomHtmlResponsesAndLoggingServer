"""HTTP server implementation.

Routing (relative to the configured ROOT_PATH):
    GET  {root}/actual  -> endless streamed HTML, optionally rate-limited
    HEAD {root}/actual  -> headers for the endless stream (no body)
    GET  {root}/...     -> deterministic seeded random HTML, 10 KiB..1000 MB
    HEAD {root}/...     -> headers only (Content-Length is still reported)
    other methods       -> 405 Method Not Allowed
    paths outside root  -> 404 Not Found

Every TCP connection and every HTTP request is logged to SQLite, including
client address, headers, body metadata/content (bounded by config), start/end
timestamps and the exact number of bytes written to the client socket.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import socket
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from .config import Config
from .generator import (
    HTML_CONTENT_TYPE,
    ActualHTMLStream,
    choose_random_size,
    random_html_chunks,
    seed_to_bytes,
)
from .logstore import LogStore

_READ_BLOCK = 65_536
_MAX_LINE = 65_536
_CHUNKED = "chunked"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def format_timestamp(ns: int) -> tuple[str, int]:
    """Return (ISO-8601 UTC timestamp with microseconds, unix milliseconds)."""

    seconds, remainder_ns = divmod(ns, 1_000_000_000)
    dt = datetime.fromtimestamp(seconds, tz=timezone.utc).replace(
        microsecond=remainder_ns // 1_000
    )
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z"), ns // 1_000_000


def split_request_target(target: str | None) -> tuple[str | None, str | None]:
    """Split a request target into (path, query string)."""

    if target is None:
        return None, None
    if target.startswith("http://") or target.startswith("https://"):
        parts = urlsplit(target)
        return parts.path or "/", (parts.query if parts.query else None)
    path, sep, query = target.partition("?")
    return (path or "/"), (query if sep else None)


class CountingWriter:
    """Wraps ``wfile`` and counts bytes successfully written to the client."""

    def __init__(self, raw: Any) -> None:
        self._raw = raw
        self.bytes_written = 0

    def write(self, data: Any) -> Any:
        result = self._raw.write(data)
        self.bytes_written += len(data)
        return result

    def writelines(self, lines: Any) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> Any:
        return self._raw.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


def _transport_error(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
        return "client_disconnected"
    return f"{type(exc).__name__}: {exc}"


class _BodyAccumulator:
    def __init__(self, max_capture_bytes: int) -> None:
        # 0 means unlimited; otherwise capture at most max_capture_bytes.
        self._limit = max_capture_bytes if max_capture_bytes > 0 else None
        self._captured = bytearray()
        self._hasher = hashlib.sha256()
        self.total_size = 0

    def feed(self, data: bytes) -> None:
        self.total_size += len(data)
        self._hasher.update(data)
        if self._limit is not None and len(self._captured) >= self._limit:
            return
        room = len(data) if self._limit is None else self._limit - len(self._captured)
        self._captured.extend(data[:room])

    @property
    def captured_size(self) -> int:
        return len(self._captured)

    @property
    def truncated(self) -> bool:
        return self.total_size > len(self._captured)

    def captured_bytes(self) -> bytes:
        return bytes(self._captured)

    def sha256_hex(self) -> str:
        return self._hasher.hexdigest()


class RequestBodyError(Exception):
    def __init__(self, status: int, title: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.title = title
        self.message = message


@dataclass
class ActiveRequest:
    request_id: int | None
    started_ns: int
    writer_start: int
    request_index: int
    method: str | None = None
    target: str | None = None
    path: str | None = None
    route: str | None = None
    seed: str | None = None
    status_code: int | None = None
    response_content_type: str | None = None
    planned_body_bytes: int | None = None
    body_bytes_sent: int = 0
    headers_sent: bool = False
    completed: bool = False
    error: str | None = None


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


class LoggingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        config: Config,
        store: LogStore,
    ) -> None:
        self.config = config
        self.store = store
        self.request_queue_size = config.backlog
        self._active_lock = threading.Lock()
        self._active_sockets: set[socket.socket] = set()
        self._closing = False
        super().__init__(server_address, handler_class)

    def register_connection(self, sock: socket.socket) -> bool:
        """Track an accepted socket so shutdown can close it cleanly."""

        with self._active_lock:
            if self._closing:
                return False
            self._active_sockets.add(sock)
            return True

    def unregister_connection(self, sock: socket.socket) -> None:
        with self._active_lock:
            self._active_sockets.discard(sock)

    def close_active_connections(self) -> None:
        """Wake every handler thread so it can finalize its log rows."""

        with self._active_lock:
            self._closing = True
            sockets = list(self._active_sockets)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def server_close(self) -> None:
        self.close_active_connections()
        super().server_close()
        # Handlers are daemon threads, so ThreadingHTTPServer does not join
        # them. Wait briefly for them to write their final log rows.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with self._active_lock:
                if not self._active_sockets:
                    break
            time.sleep(0.01)


# ---------------------------------------------------------------------------
# Request handler
# ---------------------------------------------------------------------------


class RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "RandomHTMLServer/1.0"
    sys_version = ""
    error_content_type = HTML_CONTENT_TYPE

    # -- lifecycle ---------------------------------------------------------

    def setup(self) -> None:
        self.timeout = self.server.config.connection_timeout  # type: ignore[attr-defined]
        self.connection_id = uuid.uuid4().hex
        self._conn_start_ns = time.time_ns()
        self._req_seq = 0
        self._current_request: ActiveRequest | None = None
        self._close_reason: str | None = None
        self._last_request_error: str | None = None
        self._response_status: int | None = None
        self._headers_sent = False
        self._writer: CountingWriter | None = None

        super().setup()
        if not self.server.register_connection(self.connection):
            # Server is already shutting down: unblock any read/write and let
            # the normal handle/finally path finalize the connection log.
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        self._client_ip = str(self.client_address[0])
        self._client_port = int(self.client_address[1])
        try:
            sockname = self.connection.getsockname()
            self._server_ip: str | None = str(sockname[0])
            self._server_port: int | None = int(sockname[1])
        except OSError:
            self._server_ip = None
            self._server_port = None

        self._writer = CountingWriter(self.wfile)
        self.wfile = self._writer  # type: ignore[assignment]

        started_at, started_ms = format_timestamp(self._conn_start_ns)
        self._store(
            "connection_started",
            connection_id=self.connection_id,
            client_ip=self._client_ip,
            client_port=self._client_port,
            server_ip=self._server_ip,
            server_port=self._server_port,
            started_at=started_at,
            started_at_ms=started_ms,
        )

    def handle(self) -> None:
        try:
            super().handle()
        except TimeoutError:
            self._close_reason = self._close_reason or "timeout"
        except (ConnectionError, OSError) as exc:
            self._close_reason = self._close_reason or _transport_error(exc)
        finally:
            self._finish_connection()

    def finish(self) -> None:
        # The wrapped writer delegates flush()/close() to the socket writer.
        try:
            super().finish()
        except (ConnectionError, OSError):
            pass

    def _finish_connection(self) -> None:
        if self._writer is None:
            return
        ended_ns = time.time_ns()
        ended_at, ended_ms = format_timestamp(ended_ns)
        reason = self._close_reason
        if reason is None:
            reason = self._last_request_error or "client_close"
        try:
            self._store(
                "connection_finished",
                connection_id=self.connection_id,
                ended_at=ended_at,
                ended_at_ms=ended_ms,
                duration_ms=(ended_ns - self._conn_start_ns) / 1_000_000.0,
                close_reason=reason,
            )
        finally:
            # Unregister only after the final DB write so server_close() can
            # safely wait for the log store to be flushed before it is closed.
            self.server.unregister_connection(self.connection)

    def version_string(self) -> str:
        return self.server_version

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Access logs belong in SQLite, not on stderr.
        return

    def log_error(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _store(self, action: str, /, **kwargs: Any) -> Any:
        try:
            return getattr(self.server.store, action)(**kwargs)
        except Exception as exc:  # logging must never kill a request
            print(
                f"[log-store] {action} failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return None

    # -- response hooks ----------------------------------------------------

    def send_response(self, code: int, message: str | None = None) -> None:
        self._response_status = int(code)
        ctx = self._current_request
        if ctx is not None:
            ctx.status_code = int(code)
        super().send_response(code, message)

    def end_headers(self) -> None:
        super().end_headers()
        # A 100 Continue interim response is sent through send_response_only()
        # and does not set _response_status; only final responses count as
        # "headers sent" here.
        if self._response_status is not None:
            self._headers_sent = True
            ctx = self._current_request
            if ctx is not None:
                ctx.headers_sent = True

    # -- request loop ------------------------------------------------------

    def handle_one_request(self) -> None:
        self._current_request = None
        self._response_status = None
        self._headers_sent = False
        request_start_ns = time.time_ns()
        assert self._writer is not None
        writer_start = self._writer.bytes_written

        try:
            raw_requestline = self.rfile.readline(_MAX_LINE + 1)
        except TimeoutError:
            self._close_reason = self._close_reason or "timeout"
            self.close_connection = True
            return
        except (ConnectionError, OSError) as exc:
            self._close_reason = self._close_reason or _transport_error(exc)
            self.close_connection = True
            return

        if len(raw_requestline) > _MAX_LINE:
            self.close_connection = True
            self.headers = None  # type: ignore[assignment]
            self.command = None  # type: ignore[assignment]
            self.path = None  # type: ignore[assignment]
            self.requestline = ""
            self.request_version = ""
            ctx = self._begin_request(
                request_start_ns=request_start_ns,
                writer_start=writer_start,
                raw_requestline=raw_requestline,
                line_too_long=True,
            )
            self._current_request = ctx
            try:
                self._send_html_error(
                    ctx,
                    414,
                    "Request line too long",
                    "The request line exceeds 65536 bytes.",
                    close=True,
                )
            except (ConnectionError, OSError) as exc:
                ctx.error = _transport_error(exc)
                ctx.completed = False
            finally:
                self._finish_request(ctx)
                self._current_request = None
            self._close_reason = "request_line_too_long"
            return

        if not raw_requestline:
            self.close_connection = True
            if self._close_reason is None:
                self._close_reason = "client_eof"
            return

        # BaseHTTPRequestHandler.parse_request() leaves old attributes intact
        # when it fails early, so reset them before every request. It also
        # sends early parsing errors using default_request_version: use
        # HTTP/1.1 for those so the client gets a proper status line and
        # headers instead of a bare HTML body (only a real 2-word HTTP/0.9
        # request should use the HTTP/0.9 no-headers response format).
        self.raw_requestline = raw_requestline
        self.headers = None  # type: ignore[assignment]
        self.command = None  # type: ignore[assignment]
        self.path = None  # type: ignore[assignment]
        self.requestline = ""
        leading_words = (
            raw_requestline.decode("iso-8859-1", "replace").rstrip("\r\n").split()
        )
        if len(leading_words) == 2 and leading_words[0] == "GET":
            self.default_request_version = "HTTP/0.9"
        else:
            self.default_request_version = "HTTP/1.1"
        self.request_version = self.default_request_version

        try:
            parsed = self.parse_request()
        except TimeoutError:
            self._close_reason = "timeout"
            self.close_connection = True
            return
        except (ConnectionError, OSError) as exc:
            self._close_reason = _transport_error(exc)
            self.close_connection = True
            return

        if not parsed:
            self.close_connection = True
            ctx = self._begin_request(
                request_start_ns=request_start_ns,
                writer_start=writer_start,
                raw_requestline=raw_requestline,
                parse_failed=True,
            )
            self._current_request = ctx
            try:
                if self._response_status is None and not self._headers_sent:
                    # parse_request() returned False without sending anything
                    # (for example for an empty request line).
                    self._send_html_error(
                        ctx,
                        400,
                        "Bad Request",
                        "The request could not be parsed.",
                        close=True,
                    )
                elif self._response_status is not None:
                    ctx.status_code = self._response_status
                    ctx.response_content_type = self.error_content_type
                    ctx.completed = self._headers_sent
            except (ConnectionError, OSError) as exc:
                ctx.error = _transport_error(exc)
                ctx.completed = False
            finally:
                self._finish_request(ctx)
                self._current_request = None
            self._close_reason = self._close_reason or "bad_request"
            return

        ctx = self._begin_request(
            request_start_ns=request_start_ns,
            writer_start=writer_start,
            raw_requestline=raw_requestline,
        )
        self._current_request = ctx

        try:
            if not self._read_and_log_body(ctx):
                return
            self._dispatch(ctx)
            try:
                self.wfile.flush()
            except (ConnectionError, OSError) as exc:
                ctx.error = ctx.error or _transport_error(exc)
                self.close_connection = True
        except (ConnectionError, OSError) as exc:
            ctx.error = ctx.error or _transport_error(exc)
            self.close_connection = True
        except Exception as exc:  # defensive: log bugs and answer 500
            ctx.error = f"{type(exc).__name__}: {exc}"
            self.close_connection = True
            traceback.print_exc()
            if not self._headers_sent:
                try:
                    self._send_html_error(
                        ctx,
                        500,
                        "Internal Server Error",
                        "The server failed to process this request.",
                        close=True,
                    )
                except Exception:
                    pass
        finally:
            self._finish_request(ctx)
            self._current_request = None

    # -- logging helpers ---------------------------------------------------

    def _collect_headers(self) -> tuple[dict[str, str], list[list[str]]]:
        headers = getattr(self, "headers", None)
        items: list[tuple[str, str]] = []
        if headers is not None and hasattr(headers, "items"):
            for name, value in headers.items():
                items.append((str(name), str(value)))

        merged: dict[str, str] = {}
        pairs: list[list[str]] = []
        for name, value in items:
            pairs.append([name, value])
            if name in merged:
                merged[name] = f"{merged[name]}, {value}"
            else:
                merged[name] = value
        return merged, pairs

    def _begin_request(
        self,
        *,
        request_start_ns: int,
        writer_start: int,
        raw_requestline: bytes,
        line_too_long: bool = False,
        parse_failed: bool = False,
    ) -> ActiveRequest:
        self._req_seq += 1
        started_at, started_ms = format_timestamp(request_start_ns)

        method = getattr(self, "command", None)
        target = getattr(self, "path", None)
        path, query = split_request_target(target)
        http_version = getattr(self, "request_version", None) or None

        if line_too_long:
            request_line = (
                raw_requestline[:2048].decode("iso-8859-1", "replace").rstrip("\r\n")
                + "...[truncated]"
            )
        else:
            request_line = getattr(self, "requestline", None)
            if request_line is None:
                request_line = (
                    raw_requestline.decode("iso-8859-1", "replace").rstrip("\r\n")
                    or None
                )

        merged_headers, header_pairs = self._collect_headers()
        headers_json = json.dumps(merged_headers, ensure_ascii=False)
        headers_list_json = json.dumps(header_pairs, ensure_ascii=False)

        request_id = self._store(
            "request_started",
            connection_id=self.connection_id,
            request_index=self._req_seq,
            started_at=started_at,
            started_at_ms=started_ms,
            method=method,
            target=target,
            path=path,
            query_string=query,
            http_version=http_version,
            request_line=request_line,
            headers_json=headers_json,
            headers_list_json=headers_list_json,
            client_ip=self._client_ip,
            client_port=self._client_port,
            server_ip=self._server_ip,
            server_port=self._server_port,
        )

        ctx = ActiveRequest(
            request_id=request_id if isinstance(request_id, int) else None,
            started_ns=request_start_ns,
            writer_start=writer_start,
            request_index=self._req_seq,
            method=method,
            target=target,
            path=path,
        )
        if parse_failed:
            ctx.route = "invalid_request"
        return ctx

    def _finish_request(self, ctx: ActiveRequest) -> None:
        ended_ns = time.time_ns()
        ended_at, ended_ms = format_timestamp(ended_ns)

        if ctx.status_code is None:
            ctx.status_code = self._response_status
        if ctx.error and self._last_request_error is None:
            self._last_request_error = ctx.error

        if ctx.request_id is None:
            return

        assert self._writer is not None
        bytes_sent = max(0, self._writer.bytes_written - ctx.writer_start)
        self._store(
            "request_finished",
            request_id=ctx.request_id,
            ended_at=ended_at,
            ended_at_ms=ended_ms,
            duration_ms=(ended_ns - ctx.started_ns) / 1_000_000.0,
            status_code=ctx.status_code,
            route=ctx.route,
            seed=ctx.seed,
            response_content_type=ctx.response_content_type,
            planned_body_bytes=ctx.planned_body_bytes,
            body_bytes_sent=ctx.body_bytes_sent,
            bytes_sent=bytes_sent,
            completed=ctx.completed,
            error=ctx.error,
        )

    # -- request body ------------------------------------------------------

    def _header_values(self, name: str) -> list[str]:
        headers = getattr(self, "headers", None)
        if headers is None:
            return []
        if hasattr(headers, "get_all"):
            values = headers.get_all(name)
            return [str(v) for v in values] if values else []
        value = headers.get(name) if hasattr(headers, "get") else None
        return [str(value)] if value is not None else []

    def _read_and_log_body(self, ctx: ActiveRequest) -> bool:
        try:
            info = self._read_request_body()
        except RequestBodyError as exc:
            ctx.error = exc.message
            ctx.route = ctx.route or "invalid_request"
            self.close_connection = True
            try:
                self._send_html_error(
                    ctx, exc.status, exc.title, exc.message, close=True
                )
            except (ConnectionError, OSError) as write_exc:
                ctx.error = f"{exc.message}; write failed: {_transport_error(write_exc)}"
                ctx.completed = False
            return False

        if ctx.request_id is not None:
            self._store("request_body_logged", request_id=ctx.request_id, **info)
        return True

    def _read_request_body(self) -> dict[str, Any]:
        acc = _BodyAccumulator(self.server.config.max_body_log_bytes)
        trailers: list[list[str]] = []

        te_values = self._header_values("Transfer-Encoding")
        cl_values = self._header_values("Content-Length")

        encodings = [
            token.strip().lower()
            for value in te_values
            for token in value.split(",")
            if token.strip()
        ]

        if encodings:
            if encodings != [_CHUNKED]:
                raise RequestBodyError(
                    400,
                    "Bad Request",
                    "Unsupported Transfer-Encoding (only plain chunked is supported).",
                )
            if cl_values:
                # RFC 9112: Transfer-Encoding overrides Content-Length, but
                # such ambiguity is a request-smuggling signal.
                self.close_connection = True
            self._read_chunked_body(acc, trailers)
        elif cl_values:
            lengths: list[int] = []
            for value in cl_values:
                for token in value.split(","):
                    token = token.strip()
                    if not token:
                        continue
                    if not token.isdigit():
                        raise RequestBodyError(
                            400, "Bad Request", "Invalid Content-Length header."
                        )
                    lengths.append(int(token, 10))
            if not lengths or any(length != lengths[0] for length in lengths):
                raise RequestBodyError(
                    400, "Bad Request", "Conflicting Content-Length headers."
                )
            self._read_exact_body(acc, lengths[0])

        captured = acc.captured_bytes()
        body_encoding: str | None = None
        body_data: str | None = None
        if captured:
            try:
                body_data = captured.decode("utf-8")
                body_encoding = "utf-8"
            except UnicodeDecodeError:
                body_data = base64.b64encode(captured).decode("ascii")
                body_encoding = "base64"

        return {
            "body_size": acc.total_size,
            "body_captured_size": acc.captured_size,
            "body_truncated": acc.truncated,
            "body_encoding": body_encoding,
            "body_data": body_data,
            "body_sha256": acc.sha256_hex() if acc.total_size > 0 else None,
            "trailers_json": json.dumps(trailers, ensure_ascii=False),
        }

    def _read_exact_body(self, acc: _BodyAccumulator, length: int) -> None:
        remaining = length
        while remaining > 0:
            data = self.rfile.read(min(_READ_BLOCK, remaining))
            if not data:
                raise RequestBodyError(400, "Bad Request", "Incomplete request body.")
            acc.feed(data)
            remaining -= len(data)

    def _read_chunked_body(
        self, acc: _BodyAccumulator, trailers: list[list[str]]
    ) -> None:
        while True:
            line = self.rfile.readline(_MAX_LINE + 1)
            if not line:
                raise RequestBodyError(
                    400, "Bad Request", "Incomplete chunked request body."
                )
            if len(line) > _MAX_LINE:
                raise RequestBodyError(400, "Bad Request", "Chunk size line too long.")
            size_token = line.split(b";", 1)[0].strip()
            if not size_token:
                raise RequestBodyError(400, "Bad Request", "Invalid chunk size.")
            try:
                size = int(size_token, 16)
            except ValueError as exc:
                raise RequestBodyError(400, "Bad Request", "Invalid chunk size.") from exc
            if size < 0 or not size_token.isalnum():
                raise RequestBodyError(400, "Bad Request", "Invalid chunk size.")
            if size == 0:
                break

            remaining = size
            while remaining > 0:
                data = self.rfile.read(min(_READ_BLOCK, remaining))
                if not data:
                    raise RequestBodyError(
                        400, "Bad Request", "Incomplete chunked request body."
                    )
                acc.feed(data)
                remaining -= len(data)

            terminator = self.rfile.read(2)
            if terminator != b"\r\n":
                raise RequestBodyError(
                    400, "Bad Request", "Malformed chunk terminator."
                )

        # Trailer section: zero or more header lines followed by a blank line.
        while True:
            line = self.rfile.readline(_MAX_LINE + 1)
            if not line:
                raise RequestBodyError(
                    400, "Bad Request", "Incomplete chunked trailer section."
                )
            if len(line) > _MAX_LINE:
                raise RequestBodyError(400, "Bad Request", "Trailer line too long.")
            if line in (b"\r\n", b"\n"):
                break
            text = line.decode("iso-8859-1", "replace").rstrip("\r\n")
            if ":" not in text:
                raise RequestBodyError(400, "Bad Request", "Malformed trailer line.")
            name, value = text.split(":", 1)
            trailers.append([name.strip(), value.strip()])

    # -- routing -----------------------------------------------------------

    def _dispatch(self, ctx: ActiveRequest) -> None:
        path = ctx.path if ctx.path is not None else "/"
        prefix = self.server.config.root_path
        in_root = (
            prefix == ""
            or path == prefix
            or path.startswith(prefix + "/")
        )

        if not in_root:
            ctx.route = "not_found"
            self._send_html_error(
                ctx,
                404,
                "Not Found",
                "This path is outside the configured ROOT_PATH.",
                close=True,
            )
            return

        if path == self.server.config.actual_path:
            ctx.route = "actual"
            if self.command == "GET":
                self._serve_actual(ctx)
            elif self.command == "HEAD":
                self._serve_actual_head(ctx)
            else:
                self._method_not_allowed(ctx)
            return

        # Every other path inside the root is a random HTML page; the full
        # request target (path + query) is its deterministic seed.
        ctx.route = "random"
        ctx.seed = ctx.target if ctx.target is not None else path
        if self.command in ("GET", "HEAD"):
            self._serve_random(ctx)
        else:
            self._method_not_allowed(ctx)

    def _method_not_allowed(self, ctx: ActiveRequest) -> None:
        self._send_html_error(
            ctx,
            405,
            "Method Not Allowed",
            f"Method {self.command or ''!r} is not allowed for this resource.",
            close=True,
            extra_headers=[("Allow", "GET, HEAD")],
        )

    # -- response primitives ----------------------------------------------

    def _write_body(self, ctx: ActiveRequest, data: bytes) -> None:
        self.wfile.write(data)
        ctx.body_bytes_sent += len(data)

    def _send_html_error(
        self,
        ctx: ActiveRequest,
        status: int,
        title: str,
        message: str,
        *,
        close: bool = True,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        if ctx.headers_sent or self._headers_sent:
            self.close_connection = True
            return

        status_int = int(status)
        body = (
            "<!DOCTYPE html>\n"
            '<html lang="en">\n<head><meta charset="utf-8">'
            f"<title>{status_int} {html.escape(title)}</title></head>\n"
            f"<body><h1>{status_int} {html.escape(title)}</h1>"
            f"<p>{html.escape(message)}</p></body>\n</html>\n"
        ).encode("utf-8")

        ctx.response_content_type = HTML_CONTENT_TYPE
        ctx.planned_body_bytes = len(body)

        self.send_response(status_int)
        self.send_header("Content-Type", HTML_CONTENT_TYPE)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in extra_headers or []:
            self.send_header(name, value)
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()

        if self.command != "HEAD":
            self._write_body(ctx, body)
        ctx.completed = True

    # -- random HTML pages -------------------------------------------------

    def _serve_random(self, ctx: ActiveRequest) -> None:
        cfg: Config = self.server.config
        assert ctx.seed is not None
        size = choose_random_size(
            ctx.seed,
            cfg.random_min_bytes,
            cfg.random_max_bytes,
            cfg.random_size_distribution,
        )
        ctx.planned_body_bytes = size
        ctx.response_content_type = HTML_CONTENT_TYPE

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", HTML_CONTENT_TYPE)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "X-Random-Seed-Sha256",
            hashlib.sha256(seed_to_bytes(ctx.seed)).hexdigest(),
        )
        self.end_headers()

        if self.command == "HEAD":
            ctx.completed = True
            return

        sent = 0
        try:
            for chunk in random_html_chunks(
                ctx.seed, size, chunk_bytes=cfg.random_chunk_bytes
            ):
                self._write_body(ctx, chunk)
                sent += len(chunk)
        except (ConnectionError, OSError) as exc:
            ctx.error = _transport_error(exc)
            ctx.completed = False
            self.close_connection = True
            return

        if sent != size:
            ctx.error = f"response size mismatch: sent {sent} of {size} bytes"
            ctx.completed = False
            self.close_connection = True
        else:
            ctx.completed = True

    # -- /actual endless stream -------------------------------------------

    def _serve_actual_head(self, ctx: ActiveRequest) -> None:
        ctx.response_content_type = HTML_CONTENT_TYPE
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", HTML_CONTENT_TYPE)
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        ctx.completed = True

    def _serve_actual(self, ctx: ActiveRequest) -> None:
        cfg: Config = self.server.config
        ctx.response_content_type = HTML_CONTENT_TYPE

        # HTTP/1.1 clients get chunked transfer encoding. HTTP/1.0 (and older)
        # cannot use chunked, so the stream is delimited by closing the socket.
        use_chunked = self.request_version >= "HTTP/1.1"
        if not use_chunked:
            self.close_connection = True

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", HTML_CONTENT_TYPE)
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Accel-Buffering", "no")
        if use_chunked:
            self.send_header("Transfer-Encoding", "chunked")
        else:
            self.send_header("Connection", "close")
        self.end_headers()

        rate = cfg.actual_rate_bytes_per_sec
        if rate > 0:
            # Aim for about four writes per second at low rates so that even
            # a 100 B/s limit feels smooth, while capping normal chunk size.
            chunk_size = min(cfg.actual_chunk_bytes, max(1, (rate + 3) // 4))
        else:
            chunk_size = cfg.actual_chunk_bytes

        stream = ActualHTMLStream()
        started = time.monotonic()
        sent_body = 0

        try:
            while True:
                if rate > 0:
                    # Chunk k (1-based) is due at start + k*chunk/rate, so
                    # the average rate never exceeds the configured limit
                    # (modulo one chunk quantum and scheduler jitter).
                    due = started + (sent_body + chunk_size) / rate
                    delay = due - time.monotonic()
                    if delay > 0:
                        time.sleep(delay)

                chunk = stream.next_chunk(chunk_size)
                if use_chunked:
                    frame = (
                        f"{len(chunk):X}\r\n".encode("ascii") + chunk + b"\r\n"
                    )
                    self.wfile.write(frame)
                    ctx.body_bytes_sent += len(chunk)
                else:
                    self._write_body(ctx, chunk)
                sent_body += len(chunk)
        except (ConnectionError, OSError) as exc:
            # The client closing an endless stream is the normal way it ends.
            ctx.error = _transport_error(exc)
            ctx.completed = False
            self.close_connection = True
