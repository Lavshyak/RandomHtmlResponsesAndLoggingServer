"""Deterministic random HTML and infinite live HTML generators.

Random pages (``/anything``)
    * The URL (path + query string) is the seed.
    * The same URL always produces the same size and the same bytes.
    * Size is between ``min_bytes`` and ``max_bytes``. By default it is drawn
      from a log-uniform distribution: a 10x larger size is 10x less likely,
      so ordinary test requests do not almost always download hundreds of MB.
    * Content is streamed and generated on the fly; memory use is bounded by
      the chunk size, even for a 1 GB page.

Actual stream (``/actual``)
    * An endless, never-closed HTML document. New fragments are appended
      forever; the caller (HTTP handler) controls the pace.
"""

from __future__ import annotations

import hashlib
import math
import random
from datetime import datetime, timezone
from typing import Iterator

from .config import DEFAULT_RANDOM_MAX_BYTES, DEFAULT_RANDOM_MIN_BYTES

HTML_CONTENT_TYPE = "text/html; charset=utf-8"

_DOMAIN_SIZE = b"random-html-size-v1\0"
_DOMAIN_CONTENT = b"random-html-content-v1\0"
_DOMAIN_PRNG = b"random-html-prng-v1\0"

_WORDS = (
    "amber", "anchor", "archive", "atlas", "beacon", "birch", "bridge", "cabin",
    "canal", "canvas", "cedar", "circle", "cinder", "clover", "cobalt", "comet",
    "copper", "coral", "crater", "crystal", "delta", "drift", "eagle", "ember",
    "falcon", "fern", "field", "fjord", "flint", "forest", "fossil", "galaxy",
    "garden", "glacier", "granite", "harbor", "hazel", "horizon", "island", "ivory",
    "jasper", "jungle", "kernel", "lagoon", "lantern", "lattice", "legend", "lichen",
    "linden", "lunar", "magnet", "maple", "marble", "meadow", "meteor", "mosaic",
    "nebula", "nickel", "north", "oasis", "obsidian", "ocean", "olive", "onyx",
    "orbit", "orchid", "osprey", "otter", "oxide", "pacific", "pebble", "pine",
    "planet", "plateau", "prairie", "prism", "pulse", "quartz", "quiver", "raven",
    "reef", "ridge", "river", "saffron", "sage", "sand", "sapphire", "shadow",
    "signal", "silver", "solar", "sparrow", "spruce", "stellar", "stone", "storm",
    "summit", "sunset", "timber", "topaz", "trail", "tundra", "umber", "valley",
    "velvet", "vertex", "vessel", "willow", "winter", "zenith", "zephyr", "zircon",
)

_CLASSES = ("card", "panel", "note", "summary", "excerpt", "callout", "detail", "block")
_TAGS = ("section", "article", "aside")
_MAX_POOL_SIZE = 128


def seed_to_bytes(seed: str) -> bytes:
    """Encode a URL seed deterministically as bytes."""

    return seed.encode("utf-8", "surrogatepass")


def choose_random_size(
    seed: str,
    min_bytes: int = DEFAULT_RANDOM_MIN_BYTES,
    max_bytes: int = DEFAULT_RANDOM_MAX_BYTES,
    distribution: str = "log",
) -> int:
    """Pick the deterministic page size for ``seed`` within the bounds."""

    if min_bytes > max_bytes:
        raise ValueError("min_bytes must be <= max_bytes")
    if min_bytes == max_bytes:
        return min_bytes

    digest = hashlib.sha256(_DOMAIN_SIZE + seed_to_bytes(seed)).digest()
    # (n + 0.5) / 2**64 is strictly inside (0, 1), so log() is always defined
    # and both endpoints are reachable after clamping.
    u = (int.from_bytes(digest[:8], "big") + 0.5) / float(1 << 64)

    if distribution == "log":
        size = int(
            round(
                math.exp(
                    math.log(min_bytes) + u * (math.log(max_bytes) - math.log(min_bytes))
                )
            )
        )
    elif distribution == "uniform":
        size = min_bytes + int(u * (max_bytes - min_bytes + 1))
    else:
        raise ValueError("distribution must be 'log' or 'uniform'")

    return max(min_bytes, min(max_bytes, size))


def random_html_prefix(seed: str, total_bytes: int) -> str:
    """Return the fixed document prefix for a seeded random page."""

    digest = hashlib.sha256(_DOMAIN_CONTENT + seed_to_bytes(seed)).hexdigest()
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="generator" content="random-html-server">
<meta name="seed-sha256" content="{digest}">
<title>Random HTML {digest[:16]}</title>
<style>
body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;max-width:72rem;margin:2rem auto;padding:0 1rem;line-height:1.55;color:#1f2937;background:#f8fafc}}
header,footer{{padding:1rem 1.25rem;background:#0f172a;color:#e2e8f0;border-radius:.5rem}}
header h1{{margin:.1rem 0 .4rem;font-size:1.6rem}}
header p,footer p{{margin:.2rem 0}}
code{{background:#e2e8f0;color:#0f172a;padding:.1rem .35rem;border-radius:.25rem}}
section,article,aside{{margin:1.25rem 0;padding:1rem 1.25rem;background:#fff;border:1px solid #e2e8f0;border-radius:.5rem}}
aside{{border-left:4px solid #0ea5e9;background:#f0f9ff}}
article{{border-left:4px solid #8b5cf6}}
h2{{margin:.2rem 0 .6rem;font-size:1.2rem}}
h3{{margin:.2rem 0 .5rem;font-size:1.05rem}}
ul{{margin:.5rem 0 0;padding-left:1.25rem}}
li{{margin:.15rem 0}}
</style>
</head>
<body>
<header>
<h1>Randomly generated page</h1>
<p>Seed digest: <code>{digest[:32]}</code> &middot; Size: <code>{total_bytes}</code> bytes</p>
</header>
<main>
"""


_RANDOM_SUFFIX = """</main>
<footer><p>End of the generated document. Every URL produces its own deterministic page.</p></footer>
</body>
</html>
"""

def _random_sentence(rng: random.Random, words: tuple[str, ...] = _WORDS) -> str:
    count = rng.randint(6, 15)
    chosen = [rng.choice(words) for _ in range(count)]
    chosen[0] = chosen[0].capitalize()
    return " ".join(chosen) + "."


def _build_block_pool(rng: random.Random, size: int = _MAX_POOL_SIZE) -> list[bytes]:
    """Build a pool of varied, self-contained HTML blocks.

    The pool is reused (in a freshly shuffled order each cycle) so a 1 GB page
    can be streamed quickly without generating millions of tiny Python objects.
    """

    blocks: list[bytes] = []
    for _ in range(size):
        tag = rng.choice(_TAGS)
        css_class = rng.choice(_CLASSES)
        heading_tag = rng.choice(("h2", "h3"))
        heading = " ".join(rng.choice(_WORDS) for _ in range(rng.randint(2, 4))).capitalize()
        paragraphs = "".join(
            f"<p>{_random_sentence(rng)}</p>" for _ in range(rng.randint(2, 4))
        )
        items = "".join(
            f"<li>{rng.choice(_WORDS)} <code>{rng.randrange(10_000):04d}</code></li>"
            for _ in range(rng.randint(2, 5))
        )
        html = (
            f'<{tag} class="{css_class}">\n'
            f"<{heading_tag}>{heading}</{heading_tag}>\n"
            f"{paragraphs}\n"
            f"<ul>{items}</ul>\n"
            f"</{tag}>\n"
        )
        blocks.append(html.encode("ascii"))
    return blocks


def random_html_chunks(
    seed: str,
    total_bytes: int,
    chunk_bytes: int = 65_536,
) -> Iterator[bytes]:
    """Yield a complete seeded HTML document of exactly ``total_bytes`` bytes."""

    if chunk_bytes < 1:
        raise ValueError("chunk_bytes must be >= 1")
    if total_bytes < 1:
        raise ValueError("total_bytes must be >= 1")

    prefix = random_html_prefix(seed, total_bytes).encode("ascii")
    suffix = _RANDOM_SUFFIX.encode("ascii")
    overhead = len(prefix) + len(suffix)
    if total_bytes < overhead:
        raise ValueError(
            f"total_bytes={total_bytes} is too small for the HTML skeleton "
            f"({overhead} bytes)"
        )

    seed_bytes = seed_to_bytes(seed)
    prng_seed = int.from_bytes(
        hashlib.sha256(_DOMAIN_PRNG + seed_bytes).digest(), "big"
    )
    rng = random.Random(prng_seed)

    # Send the document head immediately; the rest is generated lazily.
    yield prefix

    remaining = total_bytes - overhead
    pool = _build_block_pool(rng)
    order: list[bytes] = []
    buf = bytearray()

    while remaining > 0:
        if not order:
            order = pool.copy()
            rng.shuffle(order)
        block = order.pop()
        if len(block) > remaining:
            # The leftover is smaller than one block. Whitespace between
            # block-level elements is valid HTML and lets us hit any length.
            break
        buf += block
        remaining -= len(block)
        while len(buf) >= chunk_bytes:
            yield bytes(buf[:chunk_bytes])
            del buf[:chunk_bytes]

    if remaining:
        buf += b" " * remaining
        remaining = 0

    buf += suffix
    while len(buf) > chunk_bytes:
        yield bytes(buf[:chunk_bytes])
        del buf[:chunk_bytes]
    if buf:
        yield bytes(buf)


# ---------------------------------------------------------------------------
# /actual: endless live HTML
# ---------------------------------------------------------------------------

_ACTUAL_PREFIX = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="generator" content="random-html-server">
<title>Actual - live generated HTML</title>
<style>
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;max-width:72rem;margin:1.5rem auto;padding:0 1rem;line-height:1.5;color:#0f172a;background:#f8fafc}
header{position:sticky;top:0;z-index:1;padding:1rem 1.25rem;background:#0f172a;color:#e2e8f0;border-radius:.5rem}
header h1{margin:0 0 .25rem;font-size:1.4rem}
header p{margin:0;color:#cbd5e1}
.live-update{margin:1rem 0;padding:.85rem 1.1rem;background:#fff;border:1px solid #e2e8f0;border-left:4px solid #10b981;border-radius:.5rem}
.live-update time{font-size:.78rem;color:#64748b;font-variant-numeric:tabular-nums}
.live-update h2{margin:.2rem 0 .4rem;font-size:1.05rem}
.live-update p{margin:0}
</style>
</head>
<body>
<header>
<h1>Actual - live generated HTML</h1>
<p>This document is generated and streamed indefinitely. It never ends on its own.</p>
</header>
<main id="actual">
"""


class ActualHTMLStream:
    """Endless generator of HTML fragments, returned in exact-size chunks."""

    def __init__(self) -> None:
        # /actual is intentionally non-deterministic: each visitor gets a
        # different live stream seeded from OS entropy.
        self._rng = random.Random()
        self._buffer = bytearray(_ACTUAL_PREFIX.encode("ascii"))
        self._sequence = 0

    def next_chunk(self, size: int) -> bytes:
        if size < 1:
            raise ValueError("size must be >= 1")
        while len(self._buffer) < size:
            self._buffer.extend(self._fragment())
        chunk = bytes(self._buffer[:size])
        del self._buffer[:size]
        return chunk

    def _fragment(self) -> bytes:
        self._sequence += 1
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        sentence = _random_sentence(self._rng)
        html = (
            f'<section class="live-update" data-seq="{self._sequence}">\n'
            f'<time datetime="{now}">{now}</time>\n'
            f"<h2>Live update #{self._sequence}</h2>\n"
            f"<p>{sentence}</p>\n"
            f"</section>\n"
        )
        return html.encode("ascii")
