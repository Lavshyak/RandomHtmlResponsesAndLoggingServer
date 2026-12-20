"""CLI entry point: ``python -m app``."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
from dataclasses import replace

from . import __version__
from .config import Config
from .logstore import LogStore
from .server import LoggingHTTPServer, RequestHandler


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value, 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return parsed


def _positive_int(value: str) -> int:
    parsed = _non_negative_int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return parsed


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a number, got {value!r}") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return parsed


def build_parser(defaults: Config) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app",
        description=(
            "Streaming HTML server with deterministic random pages, "
            "an endless /actual stream and SQLite logging."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--host", default=defaults.host, help="bind address (env HOST)")
    parser.add_argument("--port", type=_positive_int, default=defaults.port, help="TCP port (env PORT)")
    parser.add_argument(
        "--root-path",
        default=defaults.root_path or "/",
        help="URL mount prefix, e.g. /app serves /app/actual and /app/<anything> (env ROOT_PATH)",
    )
    parser.add_argument(
        "--db", "--db-path",
        dest="db_path",
        default=defaults.db_path,
        help="SQLite database path (env DB_PATH)",
    )
    parser.add_argument(
        "--actual-rate",
        type=_non_negative_int,
        default=defaults.actual_rate_bytes_per_sec,
        help="bytes per second for /actual, 0 = unlimited (env ACTUAL_RATE_BYTES_PER_SEC)",
    )
    parser.add_argument(
        "--actual-chunk-bytes",
        type=_positive_int,
        default=defaults.actual_chunk_bytes,
        help="maximum chunk size for /actual (env ACTUAL_CHUNK_BYTES)",
    )
    parser.add_argument(
        "--random-min-bytes",
        type=_positive_int,
        default=defaults.random_min_bytes,
        help="minimum random page size in bytes (env RANDOM_MIN_BYTES)",
    )
    parser.add_argument(
        "--random-max-bytes",
        type=_positive_int,
        default=defaults.random_max_bytes,
        help="maximum random page size in bytes (env RANDOM_MAX_BYTES)",
    )
    parser.add_argument(
        "--random-size-distribution",
        choices=("log", "uniform"),
        default=defaults.random_size_distribution,
        help="size distribution for random pages (env RANDOM_SIZE_DISTRIBUTION)",
    )
    parser.add_argument(
        "--random-chunk-bytes",
        type=_positive_int,
        default=defaults.random_chunk_bytes,
        help="streaming chunk size for random pages (env RANDOM_CHUNK_BYTES)",
    )
    parser.add_argument(
        "--connection-timeout",
        type=_positive_float,
        default=defaults.connection_timeout,
        help="socket read/write timeout in seconds (env CONNECTION_TIMEOUT_SECONDS)",
    )
    parser.add_argument(
        "--max-body-log-bytes",
        type=_non_negative_int,
        default=defaults.max_body_log_bytes,
        help="max request body bytes stored in SQLite, 0 = unlimited (env MAX_BODY_LOG_BYTES)",
    )
    parser.add_argument(
        "--backlog",
        type=_positive_int,
        default=defaults.backlog,
        help="TCP listen backlog (env HTTP_BACKLOG)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        env_config = Config.from_env(os.environ)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    parser = build_parser(env_config)
    args = parser.parse_args(argv)

    try:
        config = replace(
            env_config,
            host=args.host,
            port=args.port,
            root_path=args.root_path,
            db_path=args.db_path,
            actual_rate_bytes_per_sec=args.actual_rate,
            actual_chunk_bytes=args.actual_chunk_bytes,
            random_min_bytes=args.random_min_bytes,
            random_max_bytes=args.random_max_bytes,
            random_size_distribution=args.random_size_distribution,
            random_chunk_bytes=args.random_chunk_bytes,
            connection_timeout=args.connection_timeout,
            max_body_log_bytes=args.max_body_log_bytes,
            backlog=args.backlog,
        )
    except ValueError as exc:
        parser.error(str(exc))

    try:
        store = LogStore(config.db_path)
    except Exception as exc:
        print(f"Failed to open log database {config.db_path!r}: {exc}", file=sys.stderr)
        return 1

    try:
        server = LoggingHTTPServer(
            (config.host, config.port), RequestHandler, config, store
        )
    except OSError as exc:
        print(f"Failed to bind {config.host}:{config.port}: {exc}", file=sys.stderr)
        store.close()
        return 1

    actual_url = f"http://{config.host}:{config.port}{config.actual_path}"
    rate_text = (
        f"{config.actual_rate_bytes_per_sec} B/s"
        if config.actual_rate_bytes_per_sec > 0
        else "unlimited"
    )
    print(
        f"RandomHTMLServer {__version__} listening on http://{config.host}:{config.port} "
        f"| root_path={config.root_path or '/'} | actual={config.actual_path} "
        f"| rate={rate_text} | db={config.db_path}",
        file=sys.stderr,
        flush=True,
    )

    if threading.current_thread() is threading.main_thread():
        shutdown_started = threading.Event()

        def request_shutdown(signum: int, frame: object) -> None:
            if shutdown_started.is_set():
                return
            shutdown_started.set()
            # shutdown() waits for serve_forever() to exit, so it cannot be
            # called directly from the signal handler on the main thread.
            threading.Thread(
                target=server.shutdown, name="http-shutdown", daemon=True
            ).start()

        signal.signal(signal.SIGTERM, request_shutdown)
        signal.signal(signal.SIGINT, request_shutdown)

    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        store.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
