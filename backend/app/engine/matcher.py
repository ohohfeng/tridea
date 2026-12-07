import numpy as np
from typing import Optional
from app.config import settings


def cosine_similarity(a: list[float], b: list[float]) -> float:
    arr_a = np.array(a, dtype=np.float32)
    arr_b = np.array(b, dtype=np.float32)
    norm_a = np.linalg.norm(arr_a)
    norm_b = np.linalg.norm(arr_b)
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return float(np.dot(arr_a, arr_b) / (norm_a * norm_b))


def find_best_matches(
    source_embedding: list[float],
    candidates: list[tuple],
    threshold: float = 0.65,
    top_k: int = 10,
) -> list[dict]:
    scored = []
    for note_id, embedding in candidates:
        if embedding is None:
            continue
        sim = cosine_similarity(source_embedding, embedding)
        if sim >= threshold:
            scored.append({"id": str(note_id), "similarity": sim})

    scored.sort(key=lambda x: x["similarity"], reverse=True)
    return scored[:top_k]


def cluster_by_similarity(
    items: list[dict], threshold: float = 0.85
) -> list[list[dict]]:
    clusters = []
    used = set()

    for i, item_a in enumerate(items):
        if i in used:
            continue
        cluster = [item_a]
        used.add(i)
        for j, item_b in enumerate(items):
            if j in used:
                continue
            sim = cosine_similarity(item_a["embedding"], item_b["embedding"])
            if sim >= threshold:
                cluster.append(item_b)
                used.add(j)
        clusters.append(cluster)

    return clusters
