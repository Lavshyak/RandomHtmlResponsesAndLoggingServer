from __future__ import annotations

import hashlib
import unittest

from app.generator import (
    ActualHTMLStream,
    choose_random_size,
    random_html_chunks,
)


class SizeSelectionTests(unittest.TestCase):
    def test_sizes_are_deterministic_and_within_bounds(self) -> None:
        low, high = 10_240, 1_000_000_000
        for i in range(2000):
            seed = f"/seed/{i}?q={i % 7}"
            size = choose_random_size(seed, low, high, "log")
            self.assertEqual(size, choose_random_size(seed, low, high, "log"))
            self.assertGreaterEqual(size, low)
            self.assertLessEqual(size, high)

    def test_uniform_distribution_bounds(self) -> None:
        low, high = 10_240, 50_000
        for i in range(1000):
            size = choose_random_size(f"/uniform/{i}", low, high, "uniform")
            self.assertGreaterEqual(size, low)
            self.assertLessEqual(size, high)

    def test_fixed_bounds(self) -> None:
        self.assertEqual(choose_random_size("/x", 1234, 1234), 1234)

    def test_different_seeds_differ(self) -> None:
        sizes = {choose_random_size(f"/page/{i}") for i in range(20)}
        self.assertGreater(len(sizes), 15)

    def test_invalid_distribution(self) -> None:
        with self.assertRaises(ValueError):
            choose_random_size("/x", 100, 200, "weird")


class RandomHTMLTests(unittest.TestCase):
    def _collect(self, seed: str, size: int, chunk: int = 4096):
        chunks = list(random_html_chunks(seed, size, chunk))
        body = b"".join(chunks)
        return chunks, body

    def test_exact_size_valid_document_and_determinism(self) -> None:
        for size in (10_240, 12_345, 65_536, 200_000):
            with self.subTest(size=size):
                chunks, body = self._collect("/some/path?x=1", size)
                self.assertEqual(len(body), size)
                self.assertTrue(body.startswith(b"<!DOCTYPE html>"))
                self.assertIn(b'<meta charset="utf-8">', body)
                self.assertTrue(body.endswith(b"</body>\n</html>\n"))
                self.assertIn(b"</main>", body)
                self.assertLessEqual(len(chunks[0]), 4096)
                for chunk in chunks:
                    self.assertLessEqual(len(chunk), 4096)
                _, body_again = self._collect("/some/path?x=1", size)
                self.assertEqual(
                    hashlib.sha256(body).hexdigest(),
                    hashlib.sha256(body_again).hexdigest(),
                )
                _, other = self._collect("/some/path?x=2", size)
                self.assertNotEqual(body, other)

    def test_minimum_default_size_is_constructible(self) -> None:
        body = b"".join(random_html_chunks("/min", 10_240, 1024))
        self.assertEqual(len(body), 10_240)

    def test_too_small_total_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            list(random_html_chunks("/tiny", 100))


class ActualStreamTests(unittest.TestCase):
    def test_endless_stream_chunks(self) -> None:
        stream = ActualHTMLStream()
        chunks = [stream.next_chunk(1024) for _ in range(12)]
        self.assertTrue(all(len(chunk) == 1024 for chunk in chunks))
        data = b"".join(chunks)
        self.assertTrue(data.startswith(b"<!DOCTYPE html>"))
        self.assertIn(b"<main id=\"actual\">", data)
        self.assertIn(b"Live update #1", data)
        self.assertIn(b"Live update #2", data)
        self.assertNotIn(b"</html>", data)
        self.assertEqual(data.decode("ascii").encode("ascii"), data)

    def test_tiny_chunks(self) -> None:
        stream = ActualHTMLStream()
        data = b"".join(stream.next_chunk(7) for _ in range(100))
        self.assertEqual(len(data), 700)
        self.assertTrue(data.startswith(b"<!DOCTY"))


if __name__ == "__main__":
    unittest.main()
