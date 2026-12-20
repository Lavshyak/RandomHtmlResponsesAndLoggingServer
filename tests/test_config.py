from __future__ import annotations

import unittest

from app.config import (
    DEFAULT_ACTUAL_RATE,
    DEFAULT_RANDOM_MAX_BYTES,
    DEFAULT_RANDOM_MIN_BYTES,
    Config,
    normalize_root_path,
)


class RootPathTests(unittest.TestCase):
    def test_normalization(self) -> None:
        cases = {
            "": "",
            "/": "",
            "   ": "",
            "app": "/app",
            "/app": "/app",
            "/app/": "/app",
            "//app///v1//": "/app/v1",
            "/api/v1": "/api/v1",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_root_path(raw), expected)

    def test_invalid_root_path(self) -> None:
        for raw in ("/app?x=1", "/app#frag", "/my app"):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    normalize_root_path(raw)

    def test_actual_path(self) -> None:
        self.assertEqual(Config(root_path="/").actual_path, "/actual")
        self.assertEqual(Config(root_path="/app/").actual_path, "/app/actual")


class ConfigTests(unittest.TestCase):
    def test_defaults(self) -> None:
        cfg = Config.from_env({})
        self.assertEqual(cfg.host, "0.0.0.0")
        self.assertEqual(cfg.port, 8080)
        self.assertEqual(cfg.root_path, "")
        self.assertEqual(cfg.actual_rate_bytes_per_sec, DEFAULT_ACTUAL_RATE)
        self.assertEqual(cfg.random_min_bytes, DEFAULT_RANDOM_MIN_BYTES)
        self.assertEqual(cfg.random_max_bytes, DEFAULT_RANDOM_MAX_BYTES)
        self.assertEqual(cfg.random_min_bytes, 10_240)
        self.assertEqual(cfg.random_max_bytes, 1_000_000_000)
        self.assertEqual(cfg.random_size_distribution, "log")
        self.assertEqual(cfg.actual_path, "/actual")

    def test_from_env(self) -> None:
        cfg = Config.from_env(
            {
                "HOST": "127.0.0.1",
                "PORT": "9001",
                "ROOT_PATH": "/sub/",
                "DB_PATH": "/tmp/x.sqlite3",
                "ACTUAL_RATE_BYTES_PER_SEC": "0",
                "ACTUAL_CHUNK_BYTES": "512",
                "RANDOM_MIN_BYTES": "2048",
                "RANDOM_MAX_BYTES": "4096",
                "RANDOM_SIZE_DISTRIBUTION": "UNIFORM",
                "RANDOM_CHUNK_BYTES": "1024",
                "CONNECTION_TIMEOUT_SECONDS": "2.5",
                "MAX_BODY_LOG_BYTES": "0",
                "HTTP_BACKLOG": "16",
            }
        )
        self.assertEqual(cfg.host, "127.0.0.1")
        self.assertEqual(cfg.port, 9001)
        self.assertEqual(cfg.root_path, "/sub")
        self.assertEqual(cfg.actual_path, "/sub/actual")
        self.assertEqual(cfg.db_path, "/tmp/x.sqlite3")
        self.assertEqual(cfg.actual_rate_bytes_per_sec, 0)
        self.assertEqual(cfg.actual_chunk_bytes, 512)
        self.assertEqual(cfg.random_min_bytes, 2048)
        self.assertEqual(cfg.random_max_bytes, 4096)
        self.assertEqual(cfg.random_size_distribution, "uniform")
        self.assertEqual(cfg.random_chunk_bytes, 1024)
        self.assertEqual(cfg.connection_timeout, 2.5)
        self.assertEqual(cfg.max_body_log_bytes, 0)
        self.assertEqual(cfg.backlog, 16)

    def test_actual_rate_alias(self) -> None:
        self.assertEqual(
            Config.from_env({"ACTUAL_RATE": "123"}).actual_rate_bytes_per_sec, 123
        )
        self.assertEqual(
            Config.from_env(
                {"ACTUAL_RATE": "123", "ACTUAL_RATE_BYTES_PER_SEC": "456"}
            ).actual_rate_bytes_per_sec,
            456,
        )

    def test_validation_errors(self) -> None:
        bad_envs = [
            {"PORT": "0"},
            {"PORT": "70000"},
            {"PORT": "abc"},
            {"ACTUAL_RATE_BYTES_PER_SEC": "-1"},
            {"ACTUAL_CHUNK_BYTES": "0"},
            {"RANDOM_MIN_BYTES": "100"},
            {"RANDOM_MIN_BYTES": "1024"},
            {"RANDOM_MIN_BYTES": "5000", "RANDOM_MAX_BYTES": "4000"},
            {"RANDOM_SIZE_DISTRIBUTION": "gaussian"},
            {"CONNECTION_TIMEOUT_SECONDS": "0"},
            {"MAX_BODY_LOG_BYTES": "-5"},
            {"HTTP_BACKLOG": "0"},
            {"ROOT_PATH": "/a?b=1"},
        ]
        for env in bad_envs:
            with self.subTest(env=env):
                with self.assertRaises(ValueError):
                    Config.from_env(env)


if __name__ == "__main__":
    unittest.main()
