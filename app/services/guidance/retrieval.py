"""Exact semantic retrieval + PostgreSQL lexical ranking, fused by stable IDs."""

import math
from uuid import UUID

from app.models.guidance import Evidence


def vector(value: list[float], dimensions: int) -> list[float]:
    if len(value) != dimensions or any(
        type(v) not in (int, float) or not math.isfinite(v) for v in value
    ):
        raise ValueError("Invalid embedding")
    norm = math.sqrt(sum(v * v for v in value))
    if not math.isfinite(norm) or norm == 0:
        raise ValueError("Invalid embedding norm")
    return [v / norm for v in value]


def cosine(a: list[float], b: list[float]) -> float:
    x, y = vector(a, len(a)), vector(b, len(a))
    return sum(v * w for v, w in zip(x, y, strict=True))


def fuse(
    semantic: list[Evidence], lexical: list[Evidence], limit: int = 5
) -> list[Evidence]:
    """Equal RRF weights. A duplicate in one branch gets only one vote."""
    scores: dict[UUID, float] = {}
    values: dict[UUID, Evidence] = {}
    for branch in (semantic, lexical):
        seen: set[UUID] = set()
        for rank, item in enumerate(branch, 1):
            if item.chunk_id in seen:
                continue
            seen.add(item.chunk_id)
            scores[item.chunk_id] = scores.get(item.chunk_id, 0) + 1 / (60 + rank)
            values.setdefault(item.chunk_id, item)
    result: list[Evidence] = []
    sections: set[tuple[UUID, str, int]] = set()
    for key in sorted(scores, key=lambda k: (-scores[k], str(k))):
        item = values[key]
        section = (item.document_id, item.section, item.pdf_page)
        if section not in sections:
            result.append(item)
            sections.add(section)
        if len(result) == limit:
            break
    return result
