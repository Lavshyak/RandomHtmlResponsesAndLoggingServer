"""Server configuration: environment variables, CLI defaults and validation."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Mapping


DEFAULT_ACTUAL_RATE = 10_240  # bytes per second, 0 disables throttling
DEFAULT_RANDOM_MIN_BYTES = 10_240  # 10 KiB
DEFAULT_RANDOM_MAX_BYTES = 1_000_000_000  # 1000 MB (decimal)


def normalize_root_path(value: str) -> str:
    """Normalize a URL mount prefix.

    The result is either an empty string (mounted at ``/``) or starts with a
    single ``/`` and has no trailing ``/``. For example:

        "/"        -> ""
        "app/"     -> "/app"
        "/api/v1/" -> "/api/v1"
    """

    value = (value or "").strip()
    if value in ("", "/"):
        return ""
    if "?" in value or "#" in value:
        raise ValueError("ROOT_PATH must be a URL path without '?' or '#'")
    if any(ch.isspace() for ch in value):
        raise ValueError("ROOT_PATH must not contain whitespace")
    if not value.startswith("/"):
        value = "/" + value
    value = re.sub(r"/+", "/", value).rstrip("/")
    if value in ("", "/"):
        return ""
    return value


@dataclass(frozen=True)
class Config:
    """Immutable, validated runtime configuration."""

    host: str = "0.0.0.0"
    port: int = 8080
    root_path: str = ""  # URL prefix; "" means the server is mounted at "/"
    db_path: str = "./data/logs.sqlite3"

    # /actual streaming
    actual_rate_bytes_per_sec: int = DEFAULT_ACTUAL_RATE
    actual_chunk_bytes: int = 1024

    # random HTML pages
    random_min_bytes: int = DEFAULT_RANDOM_MIN_BYTES
    random_max_bytes: int = DEFAULT_RANDOM_MAX_BYTES
    random_size_distribution: str = "log"  # "log" or "uniform"
    random_chunk_bytes: int = 65_536

    # connection handling and logging
    connection_timeout: float = 30.0
    max_body_log_bytes: int = 1_048_576  # 0 means no limit
    backlog: int = 1024

    def __post_init__(self) -> None:
        object.__setattr__(self, "root_path", normalize_root_path(self.root_path))

        if not self.host:
            raise ValueError("HOST must not be empty")
        if not 1 <= self.port <= 65_535:
            raise ValueError("PORT must be in range 1..65535")
        if not self.db_path:
            raise ValueError("DB_PATH must not be empty")
        if self.actual_rate_bytes_per_sec < 0:
            raise ValueError("ACTUAL_RATE_BYTES_PER_SEC must be >= 0")
        if self.actual_chunk_bytes < 1:
            raise ValueError("ACTUAL_CHUNK_BYTES must be >= 1")
        if self.random_chunk_bytes < 1:
            raise ValueError("RANDOM_CHUNK_BYTES must be >= 1")
        # The HTML skeleton (head/styles/header/footer) is about 1.4 KB.
        if self.random_min_bytes < 2048:
            raise ValueError("RANDOM_MIN_BYTES must be >= 2048")
        if self.random_max_bytes < self.random_min_bytes:
            raise ValueError("RANDOM_MAX_BYTES must be >= RANDOM_MIN_BYTES")
        if self.random_size_distribution not in ("log", "uniform"):
            raise ValueError("RANDOM_SIZE_DISTRIBUTION must be 'log' or 'uniform'")
        if self.connection_timeout <= 0:
            raise ValueError("CONNECTION_TIMEOUT_SECONDS must be > 0")
        if self.max_body_log_bytes < 0:
            raise ValueError("MAX_BODY_LOG_BYTES must be >= 0")
        if self.backlog < 1:
            raise ValueError("HTTP_BACKLOG must be >= 1")

    @property
    def actual_path(self) -> str:
        """Absolute URL path of the infinite stream endpoint."""

        return f"{self.root_path}/actual"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if env is None else env

        def raw(name: str, default: str) -> str:
            value = env.get(name)
            if value is None or value.strip() == "":
                return default
            return value.strip()

        def int_env(name: str, default: int) -> int:
            value = raw(name, str(default))
            try:
                return int(value, 10)
            except ValueError as exc:
                raise ValueError(f"{name} must be an integer, got {value!r}") from exc

        def float_env(name: str, default: float) -> float:
            value = raw(name, str(default))
            try:
                return float(value)
            except ValueError as exc:
                raise ValueError(f"{name} must be a number, got {value!r}") from exc

        # ACTUAL_RATE is accepted as a short alias for convenience.
        rate_raw = env.get("ACTUAL_RATE_BYTES_PER_SEC")
        if rate_raw is None or rate_raw.strip() == "":
            rate_raw = env.get("ACTUAL_RATE")
        if rate_raw is None or rate_raw.strip() == "":
            rate = DEFAULT_ACTUAL_RATE
        else:
            try:
                rate = int(rate_raw.strip(), 10)
            except ValueError as exc:
                raise ValueError(
                    "ACTUAL_RATE_BYTES_PER_SEC must be an integer, "
                    f"got {rate_raw!r}"
                ) from exc

        return cls(
            host=raw("HOST", "0.0.0.0"),
            port=int_env("PORT", 8080),
            root_path=raw("ROOT_PATH", "/"),
            db_path=raw("DB_PATH", "./data/logs.sqlite3"),
            actual_rate_bytes_per_sec=rate,
            actual_chunk_bytes=int_env("ACTUAL_CHUNK_BYTES", 1024),
            random_min_bytes=int_env("RANDOM_MIN_BYTES", DEFAULT_RANDOM_MIN_BYTES),
            random_max_bytes=int_env("RANDOM_MAX_BYTES", DEFAULT_RANDOM_MAX_BYTES),
            random_size_distribution=raw("RANDOM_SIZE_DISTRIBUTION", "log").lower(),
            random_chunk_bytes=int_env("RANDOM_CHUNK_BYTES", 65_536),
            connection_timeout=float_env("CONNECTION_TIMEOUT_SECONDS", 30.0),
            max_body_log_bytes=int_env("MAX_BODY_LOG_BYTES", 1_048_576),
            backlog=int_env("HTTP_BACKLOG", 1024),
        )
