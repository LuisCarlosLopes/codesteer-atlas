"""
Auxiliares puros de segurança e compactação para `atlas_expand` e `atlas_context`.

Inclui redação determinística de segredos, esqueletização/janelamento de funções
longas, sinalização estruturada de drift em disco e detecção de fronteiras
polimórficas no grafo. Sem I/O de rede nem imports pesados.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import PurePosixPath
from typing import Any, Mapping, Optional, Sequence

from codesteer_atlas.config import (
    CONTEXT_POLYMORPHIC_LIMIT,
    EXPAND_CALLSITE_WINDOW_LINES,
    EXPAND_SKELETON_ENV_FLAG,
    EXPAND_WINDOW_MIN_LINES,
    SECRET_REDACTION_MARKER,
)

# Exceções de `.env.*` que costumam trazer apenas placeholders de documentação.
_SAFE_ENV_SUFFIXES = (".example", ".sample", ".template")
_SENSITIVE_EXTS = (".pem", ".key", ".p12")
_CONFIG_EXTS = (".yaml", ".yml", ".json", ".toml", ".ini")

# Cabeçalhos e rodapés de chaves privadas sem quantificadores dotall/lazy (varredura O(N)).
_BEGIN_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 _-]*PRIVATE KEY-----")
_END_PRIVATE_KEY_RE = re.compile(r"-----END [A-Z0-9 _-]*PRIVATE KEY-----")
_HIGH_CONFIDENCE_TOKEN_RES = (
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
)
_BEARER_TOKEN_RE = re.compile(r"(?i)(\bBearer[ \t]+)([A-Za-z0-9._~+/=-]{20,})")

# Atribuições sensíveis aplicadas apenas quando o caminho indica arquivo de configuração/segredo.
# Aceita prefixos e camelCase (ex.: OPENAI_API_KEY, DB_PASSWORD, apiKey, clientSecret),
# sem sufixo após o token para evitar falsos positivos como API_KEY_NAME.
_SENSITIVE_KEYS = (
    r"[A-Za-z0-9_.-]*(?:"
    r"api[_-]?key|password|passwd|secret|access[_-]?token|"
    r"auth[_-]?token|client[_-]?secret|private[_-]?key"
    r")"
)
_ASSIGNMENT_RE = re.compile(
    rf"""(?im)(?P<prefix>(?:^|[\s{{,\[;])["']?(?:{_SENSITIVE_KEYS})["']?[ \t]*[:=][ \t]*)"""
    r"""(?:"(?P<dqvalue>(?:\\.|[^"\\\r\n])*)"|'(?P<sqvalue>(?:\\.|[^'\\\r\n])*)'|(?P<uvalue>[^\s,#;}\]]+))"""
)

_PLACEHOLDER_EXACT = frozenset(
    {
        "none",
        "null",
        "nil",
        "true",
        "false",
        "undefined",
        "changeme",
        "change_me",
        "change-me",
        "placeholder",
        "example",
        "sample",
        "dummy",
        "todo",
        "fixme",
        "redacted",
        "xxx",
        "...",
        "***",
    }
)
_PLACEHOLDER_PREFIXES = (
    "your_",
    "your-",
    "my_",
    "my-",
    "insert_",
    "insert-",
    "replace_",
    "replace-",
    "set_",
    "set-",
    "put_",
    "put-",
    "enter_",
    "enter-",
    "example_",
    "example-",
    "os.environ",
    "os.getenv",
    "process.env",
    "system.getenv",
    "settings.",
    "env.",
    "env(",
    "env[",
    "getenv(",
)

_STRUCTURAL_LINE_RE = re.compile(
    r"^[ \t]*(?:"
    r"return\b|raise\b|throw\b|yield\b|await\b|"
    r"if\b|elif\b|else\b|try\b|except\b|finally\b|catch\b|"
    r"for\b|while\b|match\b|case\b|switch\b|with\b|"
    r"def\b|async[ \t]+def\b|class\b|func\b|function\b|fn\b|"
    r"pub[ \t]+fn\b|export[ \t]+(?:default[ \t]+)?(?:async[ \t]+)?function\b"
    r")"
)
_INTERFACE_NAME_RE = re.compile(
    r"(?:^I[A-Z][A-Za-z0-9_]*$|Protocol$|ABC$|Interface$|^Abstract[A-Z])"
)
_DYNAMIC_DISPATCH_RE = re.compile(
    r"(?:callback|dispatch|hook|registry|plugin|middleware|event_bus|listener|subscriber)",
    re.IGNORECASE,
)
_TRIVIAL_HOMONYM_LABELS = frozenset(
    {
        "__init__",
        "__str__",
        "__repr__",
        "__eq__",
        "__hash__",
        "__enter__",
        "__exit__",
        "run",
        "main",
        "get",
        "set",
        "close",
        "open",
        "read",
        "write",
        "load",
        "save",
        "init",
        "start",
        "stop",
        "reset",
        "update",
        "delete",
        "create",
    }
)


def expand_skeleton_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Ligado por padrão: apenas `0`/`false` desliga esqueletização e janelamento."""
    values = environ if environ is not None else os.environ
    raw = (values.get(EXPAND_SKELETON_ENV_FLAG) or "").strip().lower()
    if raw not in {"", "0", "1", "true", "false"}:
        print(
            f"[atlas] AVISO: valor inválido para {EXPAND_SKELETON_ENV_FLAG}={raw!r}; "
            "mantendo ligado (use 1/true/0/false).",
            file=sys.stderr,
        )
    return raw not in {"0", "false"}


def is_sensitive_config_path(rel_path: str) -> bool:
    """Indica se o caminho relativo sugere arquivo ou diretório de configuração/segredo."""
    if not rel_path:
        return False
    normalized = rel_path.replace("\\", "/")
    parts = [part.lower() for part in PurePosixPath(normalized).parts if part not in ("", "/")]
    if not parts:
        return False
    base = parts[-1]
    if base.startswith(".env.") and base.endswith(_SAFE_ENV_SUFFIXES):
        return False
    if base == ".env" or base.startswith(".env."):
        return True
    if base.endswith(_SENSITIVE_EXTS):
        return True
    if any("secret" in part or "credential" in part for part in parts):
        return True
    return base.startswith("config") and base.endswith(_CONFIG_EXTS)


def _is_placeholder_or_ref(value: str) -> bool:
    """Evita redigir referências a variáveis de ambiente e placeholders comuns."""
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in ("'", '"'):
        stripped = stripped[1:-1].strip()
    if not stripped or SECRET_REDACTION_MARKER in stripped:
        return True
    if stripped.startswith(("$", "{{", "%(")):
        return True
    if stripped.startswith("<") and stripped.endswith(">"):
        return True
    lower = stripped.lower()
    if lower in _PLACEHOLDER_EXACT:
        return True
    if lower.startswith(_PLACEHOLDER_PREFIXES):
        return True
    return set(stripped) <= {"*", "x", "X", "."}


def _redacted_block_preserving_lines(block: str) -> str:
    """Preserva o número de quebras de linha ao redigir blocos multilinhas."""
    newline_count = block.count("\n")
    if newline_count == 0:
        return SECRET_REDACTION_MARKER
    sep = "\r\n" if "\r\n" in block else "\n"
    return SECRET_REDACTION_MARKER + (sep + SECRET_REDACTION_MARKER) * newline_count


def _redact_private_keys(text: str) -> tuple[str, int]:
    """Redige blocos `PRIVATE KEY` em varredura linear O(N), sem ReDoS."""
    if "PRIVATE KEY-----" not in text:
        return text, 0
    parts: list[str] = []
    cursor = 0
    count = 0
    while True:
        begin_match = _BEGIN_PRIVATE_KEY_RE.search(text, cursor)
        if begin_match is None:
            parts.append(text[cursor:])
            break
        end_match = _END_PRIVATE_KEY_RE.search(text, begin_match.end())
        parts.append(text[cursor:begin_match.start()])
        if end_match is None:
            block = text[begin_match.start():]
            parts.append(_redacted_block_preserving_lines(block))
            count += 1
            break
        block_end = end_match.end()
        block = text[begin_match.start():block_end]
        parts.append(_redacted_block_preserving_lines(block))
        count += 1
        cursor = block_end
    return "".join(parts), count


def redact_secrets(text: str, rel_path: str = "") -> tuple[str, int]:
    """
    Redige segredos no texto e retorna `(texto_redigido, qtd_redacoes)`.

    Tokens de alta confiança e chaves privadas são redigidos sempre; atribuições
    `chave=valor` / `chave: valor` só entram quando `is_sensitive_config_path`.
    """
    if not text:
        return text, 0

    redacted, count = _redact_private_keys(text)

    def _replace_marker(_match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return SECRET_REDACTION_MARKER

    for pattern in _HIGH_CONFIDENCE_TOKEN_RES:
        redacted = pattern.sub(_replace_marker, redacted)

    def _replace_bearer(match: re.Match[str]) -> str:
        nonlocal count
        token = match.group(2)
        if SECRET_REDACTION_MARKER in token:
            return match.group(0)
        count += 1
        return f"{match.group(1)}{SECRET_REDACTION_MARKER}"

    redacted = _BEARER_TOKEN_RE.sub(_replace_bearer, redacted)

    if is_sensitive_config_path(rel_path):

        def _replace_assignment(match: re.Match[str]) -> str:
            nonlocal count
            if match.group("dqvalue") is not None:
                quote, value = '"', match.group("dqvalue")
            elif match.group("sqvalue") is not None:
                quote, value = "'", match.group("sqvalue")
            else:
                quote, value = "", match.group("uvalue")
            if value is None or _is_placeholder_or_ref(value):
                return match.group(0)
            count += 1
            return f"{match.group('prefix')}{quote}{SECRET_REDACTION_MARKER}{quote}"

        redacted = _ASSIGNMENT_RE.sub(_replace_assignment, redacted)

    return redacted, count


def _split_lines_preserving_endings(content: str) -> list[str]:
    """Divide mantendo LF/CRLF e separadores Unicode sem criar linha fantasma final."""
    if not content:
        return []
    parts = content.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _omission_marker(omitted_start: int, omitted_end: int, *, trailing_newline: bool) -> str:
    omitted_count = omitted_end - omitted_start + 1
    suffix = "\n" if trailing_newline else ""
    return f"# ... [{omitted_count} linhas omitidas: {omitted_start}–{omitted_end}] ...{suffix}"


def window_around_lines(
    content: str,
    start_line: int,
    focus_lines: Sequence[int],
    *,
    window: int = EXPAND_CALLSITE_WINDOW_LINES,
) -> tuple[str, list[list[int]]]:
    """
    Extrai janelas `[line - window, line + window]` em torno de `focus_lines`,
    mescla intervalos sobrepostos/adjacentes e insere marcadores de omissão.
    """
    lines = _split_lines_preserving_endings(content)
    if not lines:
        return "", []

    end_line = start_line + len(lines) - 1
    safe_window = max(0, int(window))

    intervals: list[list[int]] = []
    for raw_line in focus_lines:
        line = int(raw_line)
        win_start = max(start_line, line - safe_window)
        win_end = min(end_line, line + safe_window)
        if win_start <= win_end:
            intervals.append([win_start, win_end])

    if not intervals:
        return content, [[start_line, end_line]]

    intervals.sort(key=lambda item: (item[0], item[1]))
    merged: list[list[int]] = [intervals[0]]
    for win_start, win_end in intervals[1:]:
        prev = merged[-1]
        if win_start <= prev[1] + 1:
            prev[1] = max(prev[1], win_end)
        else:
            merged.append([win_start, win_end])

    if len(merged) == 1 and merged[0] == [start_line, end_line]:
        return content, merged

    chunks: list[str] = []
    cursor = start_line
    for win_start, win_end in merged:
        if cursor < win_start:
            chunks.append(_omission_marker(cursor, win_start - 1, trailing_newline=True))
        slice_start = win_start - start_line
        slice_end = win_end - start_line + 1
        chunks.append("".join(lines[slice_start:slice_end]))
        cursor = win_end + 1

    if cursor <= end_line:
        if chunks and not chunks[-1].endswith("\n"):
            chunks.append("\n")
        chunks.append(_omission_marker(cursor, end_line, trailing_newline=False))

    return "".join(chunks), merged


def _signature_end_index(lines: list[str]) -> int:
    """Encontra o fim aproximado da assinatura (cabeçalho) da função/método."""
    limit = min(len(lines), 12)
    for idx in range(limit):
        stripped = lines[idx].strip()
        if stripped.endswith((":", "{", "=>")):
            return idx
    return min(len(lines) - 1, 2)


def _docstring_indices(lines: list[str], after_idx: int) -> set[int]:
    """Preserva docstring inicial ou bloco de comentários logo após a assinatura."""
    indices: set[int] = set()
    idx = after_idx + 1
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx >= len(lines):
        return indices

    limit = min(len(lines), idx + 12)
    first = lines[idx].strip()
    for quote in ('"""', "'''"):
        if first.startswith(quote):
            indices.add(idx)
            # Docstring de linha única fecha na mesma linha.
            if first.count(quote) >= 2 and len(first) > len(quote):
                return indices
            for j in range(idx + 1, limit):
                indices.add(j)
                if quote in lines[j]:
                    return indices
            return indices

    if first.startswith("/*"):
        for j in range(idx, limit):
            indices.add(j)
            if "*/" in lines[j]:
                return indices
        return indices

    if first.startswith(("#", "//")):
        for j in range(idx, limit):
            if lines[j].strip().startswith(("#", "//")):
                indices.add(j)
            else:
                break
    return indices


def skeletonize_long_function(content: str, start_line: int, scope_type: str) -> str:
    """
    Esqueletiza funções/métodos acima de `EXPAND_WINDOW_MIN_LINES` linhas,
    preservando assinatura, docstring inicial, linhas estruturais e cauda.
    """
    if scope_type not in {"function", "method"}:
        return content

    lines = _split_lines_preserving_endings(content)
    total = len(lines)
    if total <= EXPAND_WINDOW_MIN_LINES:
        return content

    sig_end = _signature_end_index(lines)
    keep: set[int] = set(range(0, sig_end + 1))
    keep.update(_docstring_indices(lines, sig_end))

    for idx in range(sig_end + 1, total):
        if _STRUCTURAL_LINE_RE.match(lines[idx]):
            keep.add(idx)

    tail_start = max(0, total - 5)
    keep.update(range(tail_start, total))

    sorted_keep = sorted(keep)
    if len(sorted_keep) >= total:
        return content

    # Evita substituir lacunas de apenas 1 linha por um marcador maior que a própria linha.
    expanded: list[int] = []
    for pos, idx in enumerate(sorted_keep):
        if pos > 0 and idx - sorted_keep[pos - 1] == 2:
            expanded.append(idx - 1)
        expanded.append(idx)

    if len(expanded) >= total:
        return content

    chunks: list[str] = []
    cursor = 0
    for idx in expanded:
        if cursor < idx:
            chunks.append(
                _omission_marker(
                    start_line + cursor,
                    start_line + idx - 1,
                    trailing_newline=True,
                )
            )
        chunks.append(lines[idx])
        cursor = idx + 1

    if cursor < total:
        if chunks and not chunks[-1].endswith("\n"):
            chunks.append("\n")
        chunks.append(
            _omission_marker(
                start_line + cursor,
                start_line + total - 1,
                trailing_newline=False,
            )
        )

    return "".join(chunks)


def build_drift_notice(
    *,
    indexed_hash: Optional[str],
    current_hash: Optional[str],
    file_exists: bool,
) -> dict[str, Any]:
    """Constrói bloco estruturado de drift entre índice e arquivo em disco."""
    return {
        "detected": True,
        "indexed_hash": indexed_hash[:12] if indexed_hash else None,
        "current_hash": current_hash[:12] if current_hash else None,
        "file_exists": bool(file_exists),
        "hint": "reindex_recommended",
    }


def detect_polymorphic_boundaries(
    graph: dict[str, Any],
    node: dict[str, Any],
    *,
    limit: int = CONTEXT_POLYMORPHIC_LIMIT,
) -> list[dict[str, Any]]:
    """
    Detecta de forma determinística fronteiras polimórficas ou de dispatch dinâmico
    em torno de `node`, devolvendo lista ordenada e capada em `limit`.
    """
    if limit <= 0 or not isinstance(graph, dict) or not isinstance(node, dict):
        return []

    raw_nodes = graph.get("nodes") or []
    nodes_by_id: dict[str, dict[str, Any]] = graph.get("_nodes_by_id") or {
        item["id"]: item for item in raw_nodes if isinstance(item, dict) and item.get("id")
    }
    edges = graph.get("edges") or []
    reverse = graph.get("_reverse_adjacency") or {}
    out_by_source: dict[str, list[dict[str, Any]]] = {}
    built_reverse: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
    for edge in edges:
        source_id = edge.get("source")
        target_id = edge.get("target")
        kind = edge.get("kind")
        if source_id:
            out_by_source.setdefault(source_id, []).append(edge)
        if not reverse and target_id and source_id and kind:
            built_reverse.setdefault(target_id, []).append((source_id, kind, edge))
    if not reverse and built_reverse:
        reverse = built_reverse

    seeds: set[str] = set()
    node_id = node.get("id")
    if node_id:
        seeds.add(node_id)
    file_path = node.get("file_path")
    if file_path:
        file_id = f"file:{file_path}"
        if file_id in nodes_by_id:
            seeds.add(file_id)
    if node_id:
        for edge in out_by_source.get(node_id, ()):
            if edge.get("kind") == "contains":
                target_id = edge.get("target")
                if target_id:
                    seeds.add(target_id)

    # Índice label -> símbolos para detectar nomes polimórficos com múltiplas definições.
    symbols_by_label: dict[str, list[str]] = {}
    for item_id, item in nodes_by_id.items():
        if item.get("kind") in {"symbol", "interface", "protocol", "trait"}:
            label = str(item.get("label") or "")
            if label:
                symbols_by_label.setdefault(label, []).append(item_id)

    candidates: set[str] = set(seeds)
    for seed_id in seeds:
        for edge in out_by_source.get(seed_id, ()):
            dst = edge.get("target")
            if dst in nodes_by_id:
                candidates.add(dst)
        for src, _edge_kind, _edge in reverse.get(seed_id, ()):
            if src in nodes_by_id:
                candidates.add(src)

    found: dict[tuple[str, str], dict[str, Any]] = {}

    def _add(reason: str, item_id: str, item: dict[str, Any], count: int) -> None:
        key = (reason, item_id)
        existing = found.get(key)
        if existing is None or count > existing["count"]:
            found[key] = {
                "reason": reason,
                "node_id": item_id,
                "symbol": item.get("label"),
                "file_path": item.get("file_path"),
                "count": count,
            }

    for cand_id in sorted(candidates):
        cand = nodes_by_id.get(cand_id)
        if not isinstance(cand, dict):
            continue
        kind = str(cand.get("kind") or "")
        label = str(cand.get("label") or "")
        in_edges = reverse.get(cand_id, [])
        out_edges = out_by_source.get(cand_id, [])

        impl_sources = {
            src for src, edge_kind, _edge in in_edges
            if edge_kind in {"implements", "inherits", "extends"}
        }
        if len(impl_sources) >= 2:
            _add("multiple_implementations", cand_id, cand, len(impl_sources))

        is_interface = (
            kind in {"interface", "protocol", "trait"}
            or bool(label and _INTERFACE_NAME_RE.search(label))
        )
        rel_neighbors = {
            src for src, edge_kind, _edge in in_edges
            if edge_kind in {"implements", "inherits", "extends", "calls", "imports"}
        } | {
            str(edge.get("target")) for edge in out_edges
            if edge.get("kind") in {"implements", "inherits", "extends", "calls", "imports"}
        }
        if is_interface and rel_neighbors:
            _add("interface_boundary", cand_id, cand, len(rel_neighbors))

        if label and _DYNAMIC_DISPATCH_RE.search(label):
            dyn_neighbors = {
                src for src, edge_kind, _edge in in_edges
                if edge_kind in {"calls", "imports"}
            } | {
                str(edge.get("target")) for edge in out_edges
                if edge.get("kind") in {"calls", "imports"}
            }
            if len(dyn_neighbors) >= 2:
                _add("dynamic_dispatch", cand_id, cand, len(dyn_neighbors))

        if (
            cand_id not in seeds
            and label
            and len(label) >= 4
            and label.lower() not in _TRIVIAL_HOMONYM_LABELS
        ):
            same_name = symbols_by_label.get(label) or []
            if len(same_name) >= 2:
                _add("multiple_implementations", cand_id, cand, len(same_name))

    ordered = sorted(
        found.values(),
        key=lambda item: (-int(item["count"]), str(item["node_id"]), str(item["reason"])),
    )
    return ordered[:limit]
