"""
Braço estrutural do RRF — funções puras sobre o grafo, sem I/O.

A junção chunk↔nó é `sym:{file_path}#{scope_name}` (código) ou
`sec:{file_path}#{scope_name}` (markdown). `is_noise_hub` é o ponto único do
predicado de ruído da expansão; F1 reutiliza depois nos rankings de hub
(DECISÃO-002). Mantido puro no padrão de `ranking.py`.
"""

import os
import sys
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set

from codesteer_atlas.config import (
    GRAPH_NOISE_LABELS,
    STRUCTURAL_HOP_DECAY,
    STRUCTURAL_HUB_DEGREE_CEILING,
    STRUCTURAL_MAX_HOPS,
    STRUCTURAL_MAX_NEIGHBORS_PER_NODE,
    STRUCTURAL_MODE_ENV_FLAG,
    STRUCTURAL_PPR_ALPHA,
    STRUCTURAL_PPR_ITERATIONS,
    STRUCTURAL_PPR_TOLERANCE,
)

_MARKDOWN_LANGUAGES = frozenset({"markdown"})
_STRUCTURAL_MODES = frozenset({"spreading", "ppr"})


def node_id_for(result) -> str:
    """Id de nó determinístico a partir dos campos que `SearchResult` já carrega."""
    if isinstance(result, dict):
        file_path = result.get("file_path") or ""
        scope_name = result.get("scope_name") or ""
        language = result.get("language") or ""
    else:
        file_path = getattr(result, "file_path", "") or ""
        scope_name = getattr(result, "scope_name", "") or ""
        language = getattr(result, "language", "") or ""

    prefix = "sec" if language in _MARKDOWN_LANGUAGES else "sym"
    return f"{prefix}:{file_path}#{scope_name}"


def is_noise_hub(node: dict) -> bool:
    # @MindDecision: predicado só na expansão do braço; rankings de hub da F1 ficam intocados
    # @MindWhy: vive aqui e não em graph.py para storage não puxar viewer no import
    """True se o rótulo está na denylist ou o grau passa do teto — o nó segue elegível."""
    label = str(node.get("label") or "").casefold()
    if label in GRAPH_NOISE_LABELS:
        return True
    degree = node.get("degree") or 0
    return degree > STRUCTURAL_HUB_DEGREE_CEILING


def spreading_activation(
    graph: dict,
    seed_ids: Sequence[str],
    allowed_ids: Iterable[str],
) -> List[str]:
    """
    Ativa vizinhos a partir das sementes, com peso × STRUCTURAL_HOP_DECAY por hop.

    Não expande nó de ruído, corta vizinhos por nó, para em STRUCTURAL_MAX_HOPS.
    Devolve só ids em `allowed_ids` (chunks já no pool), ordenados por ativação.
    """
    if not seed_ids:
        return []

    allowed: Set[str] = set(allowed_ids)
    nodes_by_id: Dict[str, dict] = graph.get("_nodes_by_id") or {}
    adjacency: Dict[str, list] = graph.get("_adjacency") or {}

    activation: Dict[str, float] = {}
    for seed_id in seed_ids:
        activation[seed_id] = activation.get(seed_id, 0.0) + 1.0

    expanded: Set[str] = set()
    frontier: List[str] = list(dict.fromkeys(seed_ids))
    hops = 0

    while hops < STRUCTURAL_MAX_HOPS and frontier:
        next_frontier: List[str] = []
        for node_id in frontier:
            if node_id in expanded:
                continue
            expanded.add(node_id)

            node = nodes_by_id.get(node_id) or {"id": node_id}
            if is_noise_hub(node):
                continue

            neighbors = adjacency.get(node_id) or []
            neighbor_ids = sorted({neighbor for neighbor, _kind in neighbors})
            neighbor_ids = neighbor_ids[:STRUCTURAL_MAX_NEIGHBORS_PER_NODE]
            spread = activation.get(node_id, 0.0) * STRUCTURAL_HOP_DECAY
            for neighbor_id in neighbor_ids:
                activation[neighbor_id] = activation.get(neighbor_id, 0.0) + spread
                if neighbor_id not in expanded:
                    next_frontier.append(neighbor_id)

        frontier = list(dict.fromkeys(next_frontier))
        hops += 1

    ranked = sorted(activation.items(), key=lambda item: (-item[1], item[0]))
    return [node_id for node_id, _score in ranked if node_id in allowed]


def personalized_pagerank(
    graph: dict,
    seed_ids: Sequence[str],
    allowed_ids: Iterable[str],
    *,
    alpha: float = STRUCTURAL_PPR_ALPHA,
    iterations: int = STRUCTURAL_PPR_ITERATIONS,
    tolerance: float = STRUCTURAL_PPR_TOLERANCE,
) -> List[str]:
    """
    Random-Walk-with-Restart / Personalized PageRank sobre o grafo.

    Respeita `is_noise_hub` (não espalha massa através de hubs de ruído; trata-os
    como nós dangling que teleportam de volta às sementes) e limita vizinhos por
    `STRUCTURAL_MAX_NEIGHBORS_PER_NODE`. Devolve apenas ids em `allowed_ids`
    ordenados por `(-score, node_id)`.
    """
    if not seed_ids or iterations <= 0:
        return []
    if not (0.0 < alpha <= 1.0):
        raise ValueError(f"alpha do PPR deve estar em (0, 1]; recebido {alpha!r}.")

    seeds = list(dict.fromkeys(seed_ids))
    allowed: Set[str] = set(allowed_ids)
    nodes_by_id: Dict[str, dict] = graph.get("_nodes_by_id") or {}
    adjacency: Dict[str, list] = graph.get("_adjacency") or {}

    seed_weight = 1.0 / len(seeds)
    neighbors_cache: Dict[str, List[str]] = {}

    def _effective_neighbors(node_id: str) -> List[str]:
        cached = neighbors_cache.get(node_id)
        if cached is not None:
            return cached
        node = nodes_by_id.get(node_id) or {"id": node_id}
        if is_noise_hub(node):
            neighbors_cache[node_id] = []
            return []
        raw_neighbors = adjacency.get(node_id) or []
        trimmed = sorted({neighbor for neighbor, _kind in raw_neighbors})[
            :STRUCTURAL_MAX_NEIGHBORS_PER_NODE
        ]
        neighbors_cache[node_id] = trimmed
        return trimmed

    scores: Dict[str, float] = {seed_id: seed_weight for seed_id in seeds}
    stay_prob = 1.0 - alpha

    for _ in range(iterations):
        next_scores: Dict[str, float] = {seed_id: alpha * seed_weight for seed_id in seeds}
        dangling_mass = 0.0

        for node_id, mass in scores.items():
            if mass <= 0.0:
                continue
            neighbor_ids = _effective_neighbors(node_id)
            if not neighbor_ids:
                dangling_mass += stay_prob * mass
                continue
            share = (stay_prob * mass) / len(neighbor_ids)
            for neighbor_id in neighbor_ids:
                next_scores[neighbor_id] = next_scores.get(neighbor_id, 0.0) + share

        if dangling_mass > 0.0:
            bonus = dangling_mass * seed_weight
            for seed_id in seeds:
                next_scores[seed_id] = next_scores.get(seed_id, 0.0) + bonus

        delta = sum(
            abs(new_mass - scores.get(nid, 0.0)) for nid, new_mass in next_scores.items()
        ) + sum(
            abs(old_mass) for nid, old_mass in scores.items() if nid not in next_scores
        )
        scores = next_scores
        if delta < tolerance:
            break

    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    return [node_id for node_id, score in ranked if score > 0.0 and node_id in allowed]


def resolve_structural_mode(environ: Optional[Mapping[str, str]] = None) -> str:
    """Resolve `ATLAS_STRUCTURAL_MODE` (`spreading` padrão ou `ppr`)."""
    env = environ if environ is not None else os.environ
    raw = str(env.get(STRUCTURAL_MODE_ENV_FLAG, "spreading") or "spreading").strip().lower()
    if raw in _STRUCTURAL_MODES:
        return raw
    print(
        f"[atlas] {STRUCTURAL_MODE_ENV_FLAG}={raw!r} inválido; usando 'spreading'.",
        file=sys.stderr,
    )
    return "spreading"


def rank_structural(
    graph: dict,
    seed_ids: Sequence[str],
    allowed_ids: Iterable[str],
    *,
    mode: Optional[str] = None,
) -> List[str]:
    """Despacha o braço estrutural entre `spreading` e `ppr`."""
    if mode is None:
        effective_mode = resolve_structural_mode()
    else:
        effective_mode = mode.strip().lower()
        if effective_mode not in _STRUCTURAL_MODES:
            print(
                f"[atlas] mode={mode!r} inválido para rank_structural; usando 'spreading'.",
                file=sys.stderr,
            )
            effective_mode = "spreading"
    if effective_mode == "ppr":
        return personalized_pagerank(graph, seed_ids, allowed_ids)
    return spreading_activation(graph, seed_ids, allowed_ids)
