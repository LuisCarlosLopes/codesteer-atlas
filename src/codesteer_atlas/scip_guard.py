"""
Guarda local contra downgrade silencioso de arestas SCIP (`calls`) (v4.0 / item 2.4.2).

Quando uma indexação anterior já possui cobertura SCIP real (`status` em
`{"ok", "preserved_by_guard"}` e `edges > 0`) e a execução atual não produz
novas arestas (`disabled`, `toolchain_missing`, `timeout`, `parse_failed` ou
`edges == 0`), a política decide entre:
- `"protect"` (default): preserva as arestas SCIP cujos nós ainda existem e emite aviso;
- `"strict"`: preserva as arestas e levanta `ScipDowngradeError` (exit != 0 no CLI);
- `allow_downgrade=True` / `ATLAS_ALLOW_SCIP_DOWNGRADE=1`: permite o downgrade explicitamente.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Any, Iterable, List, Mapping, Optional, Set

from codesteer_atlas.config import SCIP_ALLOW_DOWNGRADE_ENV_FLAG, SCIP_GUARD_ENV_FLAG

SCIP_GUARD_MODE_PROTECT = "protect"
SCIP_GUARD_MODE_STRICT = "strict"
_VALID_GUARD_MODES = frozenset({SCIP_GUARD_MODE_PROTECT, SCIP_GUARD_MODE_STRICT})

SCIP_COVERAGE_STATUSES = frozenset({"ok", "preserved_by_guard"})
SCIP_LOSS_STATUSES = frozenset({"disabled", "toolchain_missing", "timeout", "parse_failed"})
SCIP_STATUS_PRESERVED = "preserved_by_guard"
SCIP_STATUS_BLOCKED = "blocked"


class ScipDowngradeError(RuntimeError):
    """Levantada em modo `strict` quando uma indexação perderia cobertura SCIP existente."""


@dataclass(frozen=True)
class ScipGuardDecision:
    """Decisão determinística do `scip-guard` para a execução atual."""

    action: str  # "none" | "preserved_previous" | "blocked" | "downgrade_allowed"
    status: str
    message: Optional[str] = None
    preserve_edges: bool = False


def resolve_scip_guard_mode(environ: Optional[Mapping[str, str]] = None) -> str:
    """Resolve `ATLAS_SCIP_GUARD`, fazendo fallback para `protect` se inválido."""
    env = os.environ if environ is None else environ
    raw = str(env.get(SCIP_GUARD_ENV_FLAG, SCIP_GUARD_MODE_PROTECT)).strip().lower()
    if not raw:
        return SCIP_GUARD_MODE_PROTECT
    if raw not in _VALID_GUARD_MODES:
        print(
            f"[atlas] Valor inválido para {SCIP_GUARD_ENV_FLAG}={raw!r}; "
            f"usando '{SCIP_GUARD_MODE_PROTECT}'.",
            file=sys.stderr,
        )
        return SCIP_GUARD_MODE_PROTECT
    return raw


def has_previous_scip_coverage(previous_scip: Optional[Mapping[str, Any]]) -> bool:
    """Retorna `True` quando o grafo anterior tem cobertura SCIP real com arestas."""
    if not isinstance(previous_scip, Mapping):
        return False
    status = str(previous_scip.get("status") or "")
    try:
        edges = int(previous_scip.get("edges", 0) or 0)
    except (TypeError, ValueError):
        return False
    return status in SCIP_COVERAGE_STATUSES and edges > 0


def evaluate_scip_guard(
    previous_scip: Optional[Mapping[str, Any]],
    next_status: str,
    next_edges: int,
    *,
    allow_downgrade: bool = False,
    environ: Optional[Mapping[str, str]] = None,
) -> ScipGuardDecision:
    """Avalia se a execução atual causaria perda silenciosa de arestas SCIP."""
    if not has_previous_scip_coverage(previous_scip):
        return ScipGuardDecision(action="none", status=next_status, preserve_edges=False)

    is_loss = (next_status in SCIP_LOSS_STATUSES) or (int(next_edges) <= 0)
    if not is_loss:
        return ScipGuardDecision(action="none", status=next_status, preserve_edges=False)

    assert previous_scip is not None
    prev_edges = int(previous_scip.get("edges", 0) or 0)
    env = os.environ if environ is None else environ
    explicitly_allowed = allow_downgrade or (
        str(env.get(SCIP_ALLOW_DOWNGRADE_ENV_FLAG, "")).strip() == "1"
    )
    if explicitly_allowed:
        return ScipGuardDecision(
            action="downgrade_allowed",
            status=next_status,
            message=(
                f"Downgrade SCIP autorizado explicitamente ({prev_edges} aresta(s) "
                f"anteriores substituídas por status='{next_status}', edges={next_edges})."
            ),
            preserve_edges=False,
        )

    mode = resolve_scip_guard_mode(env)
    remediation = (
        "Execute com ATLAS_SCIP=1 e toolchain instalado para atualizar as arestas "
        "SCIP, ou use --allow-scip-downgrade (ou ATLAS_ALLOW_SCIP_DOWNGRADE=1) "
        "para confirmar o downgrade."
    )
    if mode == SCIP_GUARD_MODE_STRICT:
        return ScipGuardDecision(
            action="blocked",
            status=SCIP_STATUS_BLOCKED,
            message=(
                f"scip-guard (strict) bloqueou downgrade de {prev_edges} aresta(s) SCIP "
                f"para status='{next_status}' (edges={next_edges}). {remediation}"
            ),
            preserve_edges=True,
        )

    return ScipGuardDecision(
        action="preserved_previous",
        status=SCIP_STATUS_PRESERVED,
        message=(
            f"scip-guard (protect) preservou até {prev_edges} aresta(s) SCIP anteriores "
            f"após status='{next_status}' (edges={next_edges}). {remediation}"
        ),
        preserve_edges=True,
    )


def filter_surviving_scip_edges(
    previous_edges: Iterable[Mapping[str, Any]],
    valid_node_ids: Set[str],
) -> List[dict]:
    """Filtra apenas arestas `calls` SCIP cujos dois extremos ainda existem no grafo."""
    surviving: List[dict] = []
    for edge in previous_edges:
        if edge.get("kind") != "calls" or edge.get("origin") != "scip":
            continue
        source = edge.get("source")
        target = edge.get("target")
        if source in valid_node_ids and target in valid_node_ids:
            surviving.append(dict(edge))
    return surviving
