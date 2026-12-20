from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime

from app.config import Config
from app.generator import choose_random_size
from app.logstore import LogStore
from app.server import LoggingHTTPServer, RequestHandler


class Harness:
    """Runs the real server on an ephemeral port with a temporary SQLite DB."""

    def __init__(self, **overrides):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "logs.sqlite3")
        defaults = dict(
            port=8080,  # Config validation only; the real bind uses port 0
            db_path=self.db_path,
            connection_timeout=3.0,
            actual_rate_bytes_per_sec=0,
            actual_chunk_bytes=1024,
            random_min_bytes=10_240,
            random_max_bytes=30_000,
            random_size_distribution="log",
            random_chunk_bytes=4096,
        )
        defaults.update(overrides)
        self.config = Config(**defaults)
        self.store = LogStore(self.db_path)
        self.server = LoggingHTTPServer(
            ("127.0.0.1", 0), RequestHandler, self.config, self.store
        )
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self.thread.start()

    def close(self) -> None:
        try:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)
        finally:
            time.sleep(0.02)
            self.store.close()
            self._tmp.cleanup()

    def __enter__(self) -> "Harness":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        con = sqlite3.connect(self.db_path, timeout=3)
        con.row_factory = sqlite3.Row
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()

    def wait_requests(self, count: int, timeout: float = 5.0) -> list[sqlite3.Row]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rows = self.query(
                "SELECT * FROM request_logs WHERE ended_at IS NOT NULL ORDER BY id"
            )
            if len(rows) >= count:
                return rows
            time.sleep(0.01)
        rows = self.query("SELECT id, ended_at, error FROM requests ORDER BY id")
        raise AssertionError(f"expected {count} finished requests, have {[dict(r) for r in rows]}")

    def wait_connections(self, count: int, timeout: float = 5.0) -> list[sqlite3.Row]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rows = self.query(
                "SELECT * FROM connections WHERE ended_at IS NOT NULL "
                "ORDER BY started_at_ms, id"
            )
            if len(rows) >= count:
                return rows
            time.sleep(0.01)
        rows = self.query("SELECT id, ended_at, close_reason FROM connections")
        raise AssertionError(f"expected {count} ended connections, have {[dict(r) for r in rows]}")


def find_seed(harness: Harness, label: str, max_size: int = 16_000, start: int = 0) -> str:
    """Find a URL seed whose deterministic size is small enough for fast tests."""

    cfg = harness.config
    for i in range(start, start + 20_000):
        seed = f"/{label}/{i}"
        size = choose_random_size(
            seed,
            cfg.random_min_bytes,
            cfg.random_max_bytes,
            cfg.random_size_distribution,
        )
        if size <= max_size:
            return seed
    raise AssertionError("could not find a small seed")


def raw_exchange(port: int, payload: bytes, timeout: float = 5.0) -> tuple[bytes, int]:
    """Send raw bytes, return (all received bytes, local client port)."""

    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        local_port = int(sock.getsockname()[1])
        sock.sendall(payload)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65_536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), local_port
    finally:
        sock.close()


def response_body(raw: bytes) -> bytes:
    _, _, body = raw.partition(b"\r\n\r\n")
    return body


def header_value(raw: bytes, name: str) -> str | None:
    head = raw.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1")
    prefix = name.lower() + ":"
    for line in head.split("\r\n")[1:]:
        if line.lower().startswith(prefix):
            return line.split(":", 1)[1].strip()
    return None


class RandomPageTests(unittest.TestCase):
    def test_random_page_contract_and_full_request_log(self) -> None:
        with Harness(random_max_bytes=20_000) as h:
            seed = find_seed(h, "det", max_size=15_000)
            payload = (
                f"GET {seed} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{h.port}\r\n"
                "User-Agent: raw-probe/1.0\r\n"
                "X-Dup: one\r\n"
                "X-Dup: two\r\n"
                "X-Forwarded-For: 203.0.113.9\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("ascii")

            raw, client_port = raw_exchange(h.port, payload)
            rows = h.wait_requests(1)
            conns = h.wait_connections(1)

            self.assertTrue(raw.startswith(b"HTTP/1.1 200 OK\r\n"))
            self.assertEqual(header_value(raw, "Content-Type"), "text/html; charset=utf-8")
            self.assertEqual(header_value(raw, "Transfer-Encoding"), None)
            self.assertEqual(header_value(raw, "Cache-Control"), "no-store")

            total = choose_random_size(
                seed,
                h.config.random_min_bytes,
                h.config.random_max_bytes,
                h.config.random_size_distribution,
            )
            self.assertEqual(int(header_value(raw, "Content-Length") or -1), total)
            body = response_body(raw)
            self.assertEqual(len(body), total)
            self.assertTrue(body.startswith(b"<!DOCTYPE html>"))
            self.assertTrue(body.endswith(b"</body>\n</html>\n"))
            self.assertIn(b"Randomly generated page", body)
            self.assertEqual(
                header_value(raw, "X-Random-Seed-Sha256"),
                hashlib.sha256(seed.encode()).hexdigest(),
            )
            self.assertIn(
                hashlib.sha256(b"random-html-content-v1\0" + seed.encode())
                .hexdigest()
                .encode("ascii"),
                body,
            )

            row = rows[0]
            self.assertEqual(row["method"], "GET")
            self.assertEqual(row["target"], seed)
            self.assertEqual(row["path"], seed)
            self.assertIsNone(row["query_string"])
            self.assertEqual(row["http_version"], "HTTP/1.1")
            self.assertEqual(row["request_line"], f"GET {seed} HTTP/1.1")
            self.assertEqual(row["status_code"], 200)
            self.assertEqual(row["route"], "random")
            self.assertEqual(row["seed"], seed)
            self.assertEqual(row["response_content_type"], "text/html; charset=utf-8")
            self.assertEqual(row["planned_body_bytes"], total)
            self.assertEqual(row["body_bytes_sent"], total)
            self.assertEqual(row["bytes_sent"], len(raw))
            self.assertEqual(row["completed"], 1)
            self.assertIsNone(row["error"])

            self.assertEqual(row["client_ip"], "127.0.0.1")
            self.assertEqual(row["client_port"], client_port)
            self.assertEqual(row["server_ip"], "127.0.0.1")
            self.assertEqual(row["server_port"], h.port)

            headers = json.loads(row["headers_json"])
            header_pairs = json.loads(row["headers_list_json"])
            self.assertEqual(headers["User-Agent"], "raw-probe/1.0")
            self.assertEqual(headers["X-Forwarded-For"], "203.0.113.9")
            self.assertEqual(headers["X-Dup"], "one, two")
            self.assertIn(["X-Dup", "one"], header_pairs)
            self.assertIn(["X-Dup", "two"], header_pairs)

            # Start/end timestamps are recorded for both request and connection.
            started = datetime.fromisoformat(row["started_at"].replace("Z", "+00:00"))
            ended = datetime.fromisoformat(row["ended_at"].replace("Z", "+00:00"))
            self.assertLessEqual(started, ended)
            self.assertIsNotNone(row["duration_ms"])
            self.assertGreaterEqual(row["duration_ms"], 0)
            self.assertEqual(row["connection_started_at"] is not None, True)

            conn = conns[0]
            self.assertEqual(conn["id"], row["connection_id"])
            self.assertEqual(conn["client_ip"], "127.0.0.1")
            self.assertEqual(conn["client_port"], client_port)
            self.assertEqual(conn["request_count"], 1)
            self.assertEqual(conn["bytes_sent"], len(raw))
            self.assertIsNotNone(conn["started_at"])
            self.assertIsNotNone(conn["ended_at"])
            self.assertGreaterEqual(conn["duration_ms"], 0)
            self.assertEqual(conn["close_reason"], "client_close")

            # The joined view exposes requests together with connection times.
            view_rows = h.query("SELECT * FROM request_logs WHERE id = ?", (row["id"],))
            self.assertEqual(view_rows[0]["connection_started_at"], conn["started_at"])
            self.assertEqual(view_rows[0]["connection_ended_at"], conn["ended_at"])

            # Same URL -> same bytes and same size.
            conn_http = http.client.HTTPConnection("127.0.0.1", h.port, timeout=5)
            try:
                conn_http.request("GET", seed)
                resp = conn_http.getresponse()
                body2 = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertEqual(body2, body)
            finally:
                conn_http.close()

            # Different URL -> different page.
            other_seed = find_seed(h, "other", max_size=15_000)
            conn_http = http.client.HTTPConnection("127.0.0.1", h.port, timeout=5)
            try:
                conn_http.request("GET", other_seed)
                resp = conn_http.getresponse()
                other_body = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertNotEqual(other_body, body)
                self.assertEqual(
                    len(other_body),
                    choose_random_size(
                        other_seed,
                        h.config.random_min_bytes,
                        h.config.random_max_bytes,
                        h.config.random_size_distribution,
                    ),
                )
            finally:
                conn_http.close()

            rows = h.wait_requests(3)
            self.assertEqual([r["seed"] for r in rows], [seed, seed, other_seed])
            self.assertEqual(
                rows[2]["query_string"],
                None,
            )

    def test_query_string_belongs_to_seed(self) -> None:
        with Harness(random_max_bytes=20_000) as h:
            raw1, _ = raw_exchange(
                h.port,
                b"GET /query-seed?a=1 HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n",
            )
            raw2, _ = raw_exchange(
                h.port,
                b"GET /query-seed?a=2 HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n",
            )
            rows = h.wait_requests(2)
            self.assertEqual(rows[0]["path"], "/query-seed")
            self.assertEqual(rows[0]["query_string"], "a=1")
            self.assertEqual(rows[0]["seed"], "/query-seed?a=1")
            self.assertEqual(rows[1]["query_string"], "a=2")
            self.assertEqual(rows[1]["seed"], "/query-seed?a=2")
            self.assertNotEqual(response_body(raw1), response_body(raw2))
            self.assertEqual(rows[0]["bytes_sent"], len(raw1))
            self.assertEqual(rows[1]["bytes_sent"], len(raw2))

    def test_head_random_reports_content_length_without_body(self) -> None:
        with Harness(random_max_bytes=500_000) as h:
            raw, _ = raw_exchange(
                h.port,
                b"HEAD /head-seed HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n",
            )
            rows = h.wait_requests(1)
            total = choose_random_size(
                "/head-seed",
                h.config.random_min_bytes,
                h.config.random_max_bytes,
                h.config.random_size_distribution,
            )
            self.assertTrue(raw.startswith(b"HTTP/1.1 200 OK\r\n"))
            self.assertEqual(int(header_value(raw, "Content-Length") or -1), total)
            self.assertEqual(response_body(raw), b"")
            self.assertEqual(rows[0]["method"], "HEAD")
            self.assertEqual(rows[0]["planned_body_bytes"], total)
            self.assertEqual(rows[0]["body_bytes_sent"], 0)
            self.assertEqual(rows[0]["bytes_sent"], len(raw))
            self.assertEqual(rows[0]["completed"], 1)


class ConnectionAndBodyLoggingTests(unittest.TestCase):
    def test_keepalive_pipelined_requests_share_one_connection(self) -> None:
        with Harness(random_max_bytes=20_000) as h:
            first = find_seed(h, "ka1", max_size=13_000)
            second = find_seed(h, "ka2", max_size=13_000)
            payload = (
                f"GET {first} HTTP/1.1\r\nHost: x\r\n\r\n"
                f"GET {second} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
            raw, _ = raw_exchange(h.port, payload)
            h.wait_requests(2)
            conns = h.wait_connections(1)
            rows = h.wait_requests(2)

            self.assertEqual(raw.count(b"HTTP/1.1 200 OK"), 2)
            self.assertEqual([r["request_index"] for r in rows], [1, 2])
            self.assertEqual(rows[0]["connection_id"], rows[1]["connection_id"])
            self.assertEqual([r["path"] for r in rows], [first, second])
            self.assertEqual(sum(r["bytes_sent"] for r in rows), len(raw))
            self.assertEqual(conns[0]["request_count"], 2)
            self.assertEqual(conns[0]["bytes_sent"], len(raw))
            self.assertIsNotNone(rows[0]["connection_ended_at"])
            self.assertEqual(
                rows[0]["connection_ended_at"], rows[1]["connection_ended_at"]
            )
            self.assertEqual(rows[0]["connection_started_at"], rows[1]["connection_started_at"])

    def test_post_bodies_chunked_trailers_and_expect_continue(self) -> None:
        with Harness(random_max_bytes=20_000) as h:
            # 1. UTF-8 JSON body -> 405, body logged as text.
            json_body = '{"hello":"мир"}'.encode("utf-8")
            raw, _ = raw_exchange(
                h.port,
                (
                    b"POST /submit?x=1 HTTP/1.1\r\nHost: x\r\n"
                    b"Content-Type: application/json; charset=utf-8\r\n"
                    + f"Content-Length: {len(json_body)}\r\n".encode()
                    + b"Connection: close\r\n\r\n"
                    + json_body
                ),
            )
            self.assertTrue(raw.startswith(b"HTTP/1.1 405 Method Not Allowed\r\n"))
            self.assertIn(b"Allow: GET, HEAD\r\n", raw)

            # 2. Binary body -> 405, body logged as base64.
            binary_body = b"\x00\x01\xffbinary payload"
            raw_bin, _ = raw_exchange(
                h.port,
                (
                    b"POST /binary HTTP/1.1\r\nHost: x\r\n"
                    + f"Content-Length: {len(binary_body)}\r\n".encode()
                    + b"Connection: close\r\n\r\n"
                    + binary_body
                ),
            )
            self.assertTrue(raw_bin.startswith(b"HTTP/1.1 405"))

            # 3. Chunked body with extension and trailer -> 405.
            chunked = (
                b"POST /chunked HTTP/1.1\r\nHost: x\r\n"
                b"Transfer-Encoding: chunked\r\nTrailer: X-Sum\r\n"
                b"Connection: close\r\n\r\n"
                b"5;ext=1\r\nhello\r\n"
                b"6\r\n world\r\n"
                b"0\r\nX-Sum: yes\r\n\r\n"
            )
            raw_chunked, _ = raw_exchange(h.port, chunked)
            self.assertTrue(raw_chunked.startswith(b"HTTP/1.1 405"))

            # 4. Expect: 100-continue with a valid body.
            expect_payload = (
                b"POST /expect HTTP/1.1\r\nHost: x\r\nExpect: 100-continue\r\n"
                b"Content-Length: 5\r\nConnection: close\r\n\r\nhello"
            )
            raw_expect, _ = raw_exchange(h.port, expect_payload)
            self.assertTrue(raw_expect.startswith(b"HTTP/1.1 100 Continue\r\n\r\n"))
            self.assertIn(b"HTTP/1.1 405 Method Not Allowed", raw_expect)

            # 5. Expect: 100-continue followed by malformed chunked framing.
            bad_payload = (
                b"POST /bad-chunk HTTP/1.1\r\nHost: x\r\nExpect: 100-continue\r\n"
                b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\nZZ\r\n"
            )
            raw_bad, _ = raw_exchange(h.port, bad_payload)
            self.assertTrue(raw_bad.startswith(b"HTTP/1.1 100 Continue\r\n\r\n"))
            self.assertIn(b"HTTP/1.1 400 Bad Request", raw_bad)

            rows = h.wait_requests(5)

            r_json, r_bin, r_chunked, r_expect, r_bad = rows

            self.assertEqual(r_json["method"], "POST")
            self.assertEqual(r_json["path"], "/submit")
            self.assertEqual(r_json["query_string"], "x=1")
            self.assertEqual(r_json["seed"], "/submit?x=1")
            self.assertEqual(r_json["status_code"], 405)
            self.assertEqual(r_json["route"], "random")
            self.assertEqual(r_json["body_size"], len(json_body))
            self.assertEqual(r_json["body_captured_size"], len(json_body))
            self.assertEqual(r_json["body_truncated"], 0)
            self.assertEqual(r_json["body_encoding"], "utf-8")
            self.assertEqual(r_json["body_data"], json_body.decode("utf-8"))
            self.assertEqual(r_json["body_sha256"], hashlib.sha256(json_body).hexdigest())
            self.assertEqual(json.loads(r_json["trailers_json"]), [])
            json_headers = json.loads(r_json["headers_json"])
            self.assertEqual(
                json_headers["Content-Type"],
                "application/json; charset=utf-8",
            )
            self.assertEqual(r_json["completed"], 1)
            self.assertEqual(r_json["bytes_sent"], len(raw))
            self.assertEqual(r_json["body_bytes_sent"], len(response_body(raw)))
            self.assertTrue(response_body(raw).startswith(b"<!DOCTYPE html>"))

            self.assertEqual(r_bin["status_code"], 405)
            self.assertEqual(r_bin["body_encoding"], "base64")
            self.assertEqual(
                base64.b64decode(r_bin["body_data"]), binary_body
            )
            self.assertEqual(r_bin["body_size"], len(binary_body))
            self.assertEqual(r_bin["body_sha256"], hashlib.sha256(binary_body).hexdigest())
            self.assertEqual(r_bin["bytes_sent"], len(raw_bin))

            self.assertEqual(r_chunked["status_code"], 405)
            self.assertEqual(r_chunked["body_size"], 11)
            self.assertEqual(r_chunked["body_data"], "hello world")
            self.assertEqual(r_chunked["body_sha256"], hashlib.sha256(b"hello world").hexdigest())
            self.assertEqual(json.loads(r_chunked["trailers_json"]), [["X-Sum", "yes"]])
            self.assertEqual(r_chunked["bytes_sent"], len(raw_chunked))

            self.assertEqual(r_expect["status_code"], 405)
            self.assertEqual(r_expect["body_data"], "hello")
            # bytes_sent includes the interim "100 Continue" response.
            self.assertEqual(r_expect["bytes_sent"], len(raw_expect))
            self.assertIn(b"100 Continue", raw_expect)

            self.assertEqual(r_bad["status_code"], 400)
            self.assertEqual(r_bad["route"], "invalid_request")
            self.assertEqual(r_bad["error"], "Invalid chunk size.")
            self.assertEqual(r_bad["bytes_sent"], len(raw_bad))
            self.assertEqual(r_bad["completed"], 1)

    def test_body_log_truncation_keeps_full_size_and_hash(self) -> None:
        with Harness(random_max_bytes=20_000, max_body_log_bytes=8) as h:
            body = b"0123456789abcdef"
            raw, _ = raw_exchange(
                h.port,
                (
                    b"POST /trunc HTTP/1.1\r\nHost: x\r\n"
                    + f"Content-Length: {len(body)}\r\n".encode()
                    + b"Connection: close\r\n\r\n"
                    + body
                ),
            )
            rows = h.wait_requests(1)
            row = rows[0]
            self.assertEqual(row["body_size"], 16)
            self.assertEqual(row["body_captured_size"], 8)
            self.assertEqual(row["body_truncated"], 1)
            self.assertEqual(row["body_encoding"], "utf-8")
            self.assertEqual(row["body_data"], "01234567")
            self.assertEqual(row["body_sha256"], hashlib.sha256(body).hexdigest())
            self.assertEqual(row["bytes_sent"], len(raw))

    def test_invalid_request_is_logged_with_timing_and_bytes(self) -> None:
        with Harness(random_max_bytes=20_000) as h:
            payload = b"GET /oops HTTP/9.9\r\nHost: x\r\n\r\n"
            raw, client_port = raw_exchange(h.port, payload)
            rows = h.wait_requests(1)
            conns = h.wait_connections(1)

            self.assertTrue(raw.startswith(b"HTTP/1.1 505 "))
            row = rows[0]
            self.assertEqual(row["route"], "invalid_request")
            self.assertEqual(row["status_code"], 505)
            self.assertEqual(row["request_line"], "GET /oops HTTP/9.9")
            self.assertEqual(row["client_ip"], "127.0.0.1")
            self.assertEqual(row["client_port"], client_port)
            self.assertEqual(row["bytes_sent"], len(raw))
            self.assertEqual(row["body_bytes_sent"], 0)  # error was sent by base parser
            self.assertIsNotNone(row["started_at"])
            self.assertIsNotNone(row["ended_at"])
            self.assertIn(b"Invalid HTTP version", raw)
            self.assertTrue(row["completed"])
            self.assertEqual(conns[0]["request_count"], 1)
            self.assertEqual(conns[0]["bytes_sent"], len(raw))
            self.assertEqual(conns[0]["close_reason"], "bad_request")


class ActualStreamTests(unittest.TestCase):
    def test_actual_is_infinite_html_and_respects_rate_setting(self) -> None:
        with Harness(
            actual_rate_bytes_per_sec=8192,
            actual_chunk_bytes=1024,
            random_max_bytes=20_000,
        ) as h:
            conn = http.client.HTTPConnection("127.0.0.1", h.port, timeout=5)
            try:
                conn.request("GET", "/actual")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("Content-Type"), "text/html; charset=utf-8")
                self.assertEqual(resp.getheader("Transfer-Encoding"), "chunked")
                self.assertIsNone(resp.getheader("Content-Length"))
                self.assertEqual(resp.getheader("Cache-Control"), "no-store, no-cache, must-revalidate")

                started = time.monotonic()
                data = resp.read(8192)
                elapsed = time.monotonic() - started
            finally:
                resp.close()
                conn.close()

            self.assertTrue(data.startswith(b"<!DOCTYPE html>"))
            self.assertIn(b"Actual - live generated HTML", data)
            self.assertIn(b"<main id=\"actual\">", data)
            self.assertIn(b"Live update #", data)
            self.assertNotIn(b"</html>", data)
            # 8192 B/s, 1024-byte chunks: the 8th chunk is due at
            # 8 * 1024 / 8192 = 1.0 second.
            self.assertGreaterEqual(elapsed, 0.75)
            self.assertLess(elapsed, 5.0)

            h.wait_requests(1)
            conns = h.wait_connections(1)
            rows = h.wait_requests(1)
            row = rows[0]
            self.assertEqual(row["route"], "actual")
            self.assertEqual(row["status_code"], 200)
            self.assertEqual(row["seed"], None)
            self.assertEqual(row["planned_body_bytes"], None)
            self.assertGreaterEqual(row["body_bytes_sent"], 8192)
            self.assertGreater(row["bytes_sent"], row["body_bytes_sent"])
            self.assertEqual(row["completed"], 0)
            self.assertEqual(row["error"], "client_disconnected")
            self.assertIsNotNone(row["ended_at"])
            self.assertIsNotNone(row["connection_ended_at"])
            self.assertGreater(row["duration_ms"], 500)
            self.assertEqual(conns[0]["bytes_sent"], row["bytes_sent"])
            self.assertEqual(conns[0]["close_reason"], "client_disconnected")

            # HEAD /actual answers quickly with headers only.
            raw, _ = raw_exchange(
                h.port,
                b"HEAD /actual HTTP/1.1\r\nHost: x\r\n\r\n",
            )
            head_rows = h.wait_requests(2)
            self.assertTrue(raw.startswith(b"HTTP/1.1 200 OK\r\n"))
            self.assertEqual(header_value(raw, "Content-Type"), "text/html; charset=utf-8")
            self.assertEqual(header_value(raw, "Connection"), "close")
            self.assertEqual(response_body(raw), b"")
            head = head_rows[1]
            self.assertEqual(head["method"], "HEAD")
            self.assertEqual(head["route"], "actual")
            self.assertEqual(head["body_bytes_sent"], 0)
            self.assertEqual(head["bytes_sent"], len(raw))
            self.assertEqual(head["completed"], 1)

    def test_shutdown_finalizes_active_stream_logs(self) -> None:
        h = Harness(actual_rate_bytes_per_sec=16_384)
        conn = http.client.HTTPConnection("127.0.0.1", h.port, timeout=5)
        try:
            conn.request("GET", "/actual")
            resp = conn.getresponse()
            data = resp.read(4096)
            self.assertEqual(len(data), 4096)

            # Stop the server while the client is still connected.
            h.server.shutdown()
            h.server.server_close()
            h.thread.join(timeout=5)

            rows = h.query("SELECT * FROM request_logs WHERE route = 'actual'")
            conns = h.query("SELECT * FROM connections")
            self.assertEqual(len(rows), 1)
            self.assertEqual(len(conns), 1)
            self.assertIsNotNone(rows[0]["ended_at"])
            self.assertIsNotNone(conns[0]["ended_at"])
            self.assertGreaterEqual(rows[0]["body_bytes_sent"], 4096)
            self.assertEqual(rows[0]["bytes_sent"], conns[0]["bytes_sent"])
            self.assertEqual(rows[0]["completed"], 0)
        finally:
            try:
                resp.close()
            except Exception:
                pass
            conn.close()
            h.store.close()
            h._tmp.cleanup()

    def test_actual_unlimited_and_http_1_0(self) -> None:
        with Harness(actual_rate_bytes_per_sec=0, actual_chunk_bytes=2048) as h:
            # HTTP/1.0 cannot use chunked encoding: raw body until close.
            sock = socket.create_connection(("127.0.0.1", h.port), timeout=5)
            try:
                sock.sendall(b"GET /actual HTTP/1.0\r\nHost: x\r\n\r\n")
                received = bytearray()
                while b"<main id=\"actual\">" not in received or len(received) < 8192:
                    block = sock.recv(4096)
                    if not block:
                        break
                    received.extend(block)
            finally:
                sock.close()

            head, _, body = bytes(received).partition(b"\r\n\r\n")
            self.assertTrue(bytes(received).startswith(b"HTTP/1.1 200 OK\r\n"))
            self.assertNotIn(b"transfer-encoding", head.lower())
            self.assertIn(b"connection: close", head.lower())
            self.assertTrue(body.startswith(b"<!DOCTYPE html>"))
            self.assertNotIn(b"</html>", body)

            rows = h.wait_requests(1)
            conns = h.wait_connections(1)
            row = rows[0]
            self.assertEqual(row["http_version"], "HTTP/1.0")
            self.assertEqual(row["route"], "actual")
            self.assertGreaterEqual(row["body_bytes_sent"], 6144)
            # The server may have written an extra chunk into the socket
            # buffer before noticing FIN, so DB bytes >= bytes read here.
            self.assertGreaterEqual(row["bytes_sent"], len(received))
            self.assertEqual(conns[0]["bytes_sent"], row["bytes_sent"])


class RootPathTests(unittest.TestCase):
    def test_routes_are_mounted_under_root_path(self) -> None:
        with Harness(
            root_path="/app/",
            random_max_bytes=20_000,
            actual_rate_bytes_per_sec=0,
        ) as h:
            # /app/actual is the endless stream (normalized from /app/).
            conn_http = http.client.HTTPConnection("127.0.0.1", h.port, timeout=5)
            try:
                conn_http.request("GET", "/app/actual")
                resp = conn_http.getresponse()
                first = resp.read(4096)
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("Transfer-Encoding"), "chunked")
            finally:
                resp.close()
                conn_http.close()
            self.assertTrue(first.startswith(b"<!DOCTYPE html>"))
            self.assertIn(b"Actual - live generated HTML", first)

            # HEAD /app/actual is handled as the stream endpoint.
            raw, _ = raw_exchange(h.port, b"HEAD /app/actual HTTP/1.1\r\nHost: x\r\n\r\n")
            self.assertTrue(raw.startswith(b"HTTP/1.1 200 OK\r\n"))
            self.assertEqual(response_body(raw), b"")

            # /app/foo, /app and /app/actual/ are random pages.
            for path in ("/app/foo?x=1", "/app", "/app/actual/"):
                conn_http = http.client.HTTPConnection("127.0.0.1", h.port, timeout=5)
                try:
                    conn_http.request("GET", path)
                    resp = conn_http.getresponse()
                    body = resp.read()
                    self.assertEqual(resp.status, 200, path)
                    self.assertEqual(len(body), int(resp.getheader("Content-Length") or -1))
                    self.assertTrue(body.startswith(b"<!DOCTYPE html>"))
                finally:
                    conn_http.close()

            # Outside ROOT_PATH: 404, never random HTML.
            for path in ("/actual", "/application/x", "/"):
                conn_http = http.client.HTTPConnection("127.0.0.1", h.port, timeout=5)
                try:
                    conn_http.request("GET", path)
                    resp = conn_http.getresponse()
                    body = resp.read()
                    self.assertEqual(resp.status, 404, path)
                    self.assertIn(b"outside the configured ROOT_PATH", body)
                    self.assertEqual(int(resp.getheader("Content-Length") or -1), len(body))
                finally:
                    conn_http.close()

            raw_404, _ = raw_exchange(
                h.port, b"HEAD /outside HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"
            )
            self.assertTrue(raw_404.startswith(b"HTTP/1.1 404 Not Found\r\n"))
            self.assertEqual(response_body(raw_404), b"")

            rows = h.wait_requests(9)
            self.assertEqual(
                [(r["path"], r["route"]) for r in rows],
                [
                    ("/app/actual", "actual"),
                    ("/app/actual", "actual"),
                    ("/app/foo", "random"),
                    ("/app", "random"),
                    ("/app/actual/", "random"),
                    ("/actual", "not_found"),
                    ("/application/x", "not_found"),
                    ("/", "not_found"),
                    ("/outside", "not_found"),
                ],
            )
            for row in rows:
                if row["route"] == "not_found":
                    self.assertEqual(row["status_code"], 404)
                    self.assertEqual(row["completed"], 1)
                    if row["method"] == "GET":
                        self.assertGreater(row["body_bytes_sent"], 0)
                    else:
                        self.assertEqual(row["body_bytes_sent"], 0)
                else:
                    self.assertEqual(row["status_code"], 200)
            random_rows = [r for r in rows if r["route"] == "random"]
            self.assertEqual(
                [r["seed"] for r in random_rows],
                ["/app/foo?x=1", "/app", "/app/actual/"],
            )


if __name__ == "__main__":
    unittest.main()
