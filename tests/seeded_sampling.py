from __future__ import annotations

import random
from collections.abc import Iterator
from typing import Any


def seeded_graph_samples(graph: Any, count: int, *, seed: int = 0) -> Iterator[dict]:
    """Yield varied, reproducible samples from one continuously seeded graph RNG."""

    rng = random.Random(seed)
    for _ in range(count):
        yield graph.sample_one(rng=rng)
