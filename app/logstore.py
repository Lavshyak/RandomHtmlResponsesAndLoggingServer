"""SQLite-backed logging store.

One connection is shared between handler threads and guarded by a lock. WAL
mode keeps readers (for example ``sqlite3`` or a BI tool) from blocking
writers. Requests are logged as JSON in text columns (headers, body metadata,
trailers).
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS connections (
    id               TEXT PRIMARY KEY,
    client_ip        TEXT NOT NULL,
    client_port      INTEGER NOT NULL,
    server_ip        TEXT,
    server_port      INTEGER,
    started_at       TEXT NOT NULL,
    started_at_ms    INTEGER NOT NULL,
    ended_at         TEXT,
    ended_at_ms      INTEGER,
    duration_ms      REAL,
    request_count    INTEGER NOT NULL DEFAULT 0,
    bytes_sent       INTEGER NOT NULL DEFAULT 0,
    close_reason     TEXT
);

CREATE TABLE IF NOT EXISTS requests (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    connection_id           TEXT NOT NULL REFERENCES connections(id) ON DELETE CASCADE,
    request_index           INTEGER NOT NULL,
    started_at              TEXT NOT NULL,
    started_at_ms           INTEGER NOT NULL,
    ended_at                TEXT,
    ended_at_ms             INTEGER,
    duration_ms             REAL,

    method                  TEXT,
    target                  TEXT,
    path                    TEXT,
    query_string            TEXT,
    http_version            TEXT,
    request_line            TEXT,

    headers_json            TEXT,
    headers_list_json       TEXT,

    body_size               INTEGER NOT NULL DEFAULT 0,
    body_captured_size      INTEGER NOT NULL DEFAULT 0,
    body_truncated          INTEGER NOT NULL DEFAULT 0,
    body_encoding           TEXT,
    body_data               TEXT,
    body_sha256             TEXT,
    trailers_json           TEXT,

    client_ip               TEXT NOT NULL,
    client_port             INTEGER NOT NULL,
    server_ip               TEXT,
    server_port             INTEGER,

    status_code             INTEGER,
    route                   TEXT,
    seed                    TEXT,
    response_content_type   TEXT,
    planned_body_bytes      INTEGER,
    body_bytes_sent         INTEGER NOT NULL DEFAULT 0,
    bytes_sent              INTEGER NOT NULL DEFAULT 0,
    completed               INTEGER NOT NULL DEFAULT 0,
    error                   TEXT
);

CREATE INDEX IF NOT EXISTS idx_requests_connection
    ON requests(connection_id);
CREATE INDEX IF NOT EXISTS idx_requests_started
    ON requests(started_at_ms);
CREATE INDEX IF NOT EXISTS idx_connections_started
    ON connections(started_at_ms);

CREATE VIEW IF NOT EXISTS request_logs AS
SELECT
    r.*,
    c.started_at       AS connection_started_at,
    c.ended_at         AS connection_ended_at,
    c.started_at_ms    AS connection_started_at_ms,
    c.ended_at_ms      AS connection_ended_at_ms,
    c.duration_ms      AS connection_duration_ms,
    c.close_reason     AS connection_close_reason
FROM requests AS r
JOIN connections AS c ON c.id = r.connection_id;

PRAGMA user_version = 1;
"""


class LogStore:
    """Thread-safe SQLite log writer."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).expanduser().resolve().parent.mkdir(
                parents=True, exist_ok=True
            )

        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(
            db_path,
            check_same_thread=False,
            timeout=30.0,
            isolation_level=None,  # autocommit; every log method is one statement
        )
        try:
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA busy_timeout = 30000")
            self._conn.executescript(_SCHEMA)
        except Exception:
            self._conn.close()
            raise

    # -- low level ---------------------------------------------------------

    def _execute(self, sql: str, params: tuple[Any, ...]) -> sqlite3.Cursor:
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("LogStore is closed")
            return self._conn.execute(sql, params)

    # -- writes ------------------------------------------------------------

    def connection_started(
        self,
        *,
        connection_id: str,
        client_ip: str,
        client_port: int,
        server_ip: str | None,
        server_port: int | None,
        started_at: str,
        started_at_ms: int,
    ) -> None:
        self._execute(
            """
            INSERT INTO connections (
                id, client_ip, client_port, server_ip, server_port,
                started_at, started_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                connection_id,
                client_ip,
                client_port,
                server_ip,
                server_port,
                started_at,
                started_at_ms,
            ),
        )

    def request_started(
        self,
        *,
        connection_id: str,
        request_index: int,
        started_at: str,
        started_at_ms: int,
        method: str | None,
        target: str | None,
        path: str | None,
        query_string: str | None,
        http_version: str | None,
        request_line: str | None,
        headers_json: str,
        headers_list_json: str,
        client_ip: str,
        client_port: int,
        server_ip: str | None,
        server_port: int | None,
    ) -> int:
        cur = self._execute(
            """
            INSERT INTO requests (
                connection_id, request_index, started_at, started_at_ms,
                method, target, path, query_string, http_version, request_line,
                headers_json, headers_list_json,
                client_ip, client_port, server_ip, server_port
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                connection_id,
                request_index,
                started_at,
                started_at_ms,
                method,
                target,
                path,
                query_string,
                http_version,
                request_line,
                headers_json,
                headers_list_json,
                client_ip,
                client_port,
                server_ip,
                server_port,
            ),
        )
        return int(cur.lastrowid)

    def request_body_logged(
        self,
        request_id: int,
        *,
        body_size: int,
        body_captured_size: int,
        body_truncated: bool,
        body_encoding: str | None,
        body_data: str | None,
        body_sha256: str | None,
        trailers_json: str,
    ) -> None:
        self._execute(
            """
            UPDATE requests SET
                body_size = ?,
                body_captured_size = ?,
                body_truncated = ?,
                body_encoding = ?,
                body_data = ?,
                body_sha256 = ?,
                trailers_json = ?
            WHERE id = ?
            """,
            (
                body_size,
                body_captured_size,
                int(body_truncated),
                body_encoding,
                body_data,
                body_sha256,
                trailers_json,
                request_id,
            ),
        )

    def request_finished(
        self,
        request_id: int,
        *,
        ended_at: str,
        ended_at_ms: int,
        duration_ms: float,
        status_code: int | None,
        route: str | None,
        seed: str | None,
        response_content_type: str | None,
        planned_body_bytes: int | None,
        body_bytes_sent: int,
        bytes_sent: int,
        completed: bool,
        error: str | None,
    ) -> None:
        self._execute(
            """
            UPDATE requests SET
                ended_at = ?,
                ended_at_ms = ?,
                duration_ms = ?,
                status_code = ?,
                route = ?,
                seed = ?,
                response_content_type = ?,
                planned_body_bytes = ?,
                body_bytes_sent = ?,
                bytes_sent = ?,
                completed = ?,
                error = ?
            WHERE id = ?
            """,
            (
                ended_at,
                ended_at_ms,
                duration_ms,
                status_code,
                route,
                seed,
                response_content_type,
                planned_body_bytes,
                body_bytes_sent,
                bytes_sent,
                int(completed),
                error,
                request_id,
            ),
        )

    def connection_finished(
        self,
        connection_id: str,
        *,
        ended_at: str,
        ended_at_ms: int,
        duration_ms: float,
        close_reason: str | None,
    ) -> None:
        self._execute(
            """
            UPDATE connections SET
                ended_at = ?,
                ended_at_ms = ?,
                duration_ms = ?,
                close_reason = ?,
                request_count = (
                    SELECT COUNT(*) FROM requests WHERE connection_id = connections.id
                ),
                bytes_sent = (
                    SELECT COALESCE(SUM(bytes_sent), 0)
                    FROM requests WHERE connection_id = connections.id
                )
            WHERE id = ?
            """,
            (ended_at, ended_at_ms, duration_ms, close_reason, connection_id),
        )

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()
