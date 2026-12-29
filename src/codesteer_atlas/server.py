import argparse
import atexit
import hashlib
import json
import os
import posixpath
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path, PurePath
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import unquote, urlparse

# 1. Duplica o file descriptor real do stdout (fd 1) para uso exclusivo do
# transporte stdio do MCP, e redireciona fd 1 (em nível de SO) para fd 2 (stderr).
# Isso é necessário porque bibliotecas nativas usadas durante o embedding/indexação
# (onnxruntime, lancedb/tantivy, etc.) podem escrever diretamente no fd 1, e essas
# escritas correm em paralelo (thread de reindex em background) com as respostas
# JSON-RPC que o FastMCP escreve no mesmo fd, corrompendo o protocolo stdio.
_real_stdout_fd = os.dup(1)
os.dup2(2, 1)
# encoding/newline explícitos: no Windows o default seria cp1252 + tradução \r\n,
# o que corromperia o JSON-RPC se o SDK escrever direto em sys.stdout
original_stdout = os.fdopen(_real_stdout_fd, "w", encoding="utf-8", newline="\n", closefd=True)

# 2. Redireciona sys.stdout para stderr imediatamente para evitar que
# qualquer import de dependência pesada (como lancedb, torch, etc.) polua o stdout
sys.stdout = sys.stderr

# 3. Suprime logging nativo de bibliotecas Rust (lancedb/tantivy) que pode ser
# escrito diretamente no fd 1/stdout do processo, contornando o redirecionamento
# Python acima em alguns ambientes (ex: Windows, onde DLLs com CRT próprio podem
# obter o handle original de STDOUT via GetStdHandle, ignorando os.dup2).
os.environ.setdefault("RUST_LOG", "off")
os.environ.setdefault("LANCE_LOG", "off")

# Agora realizamos os imports de forma segura
import anyio  # noqa: E402
from fastmcp import Context, FastMCP  # noqa: E402
from mcp.shared.session import RequestResponder  # noqa: E402

from codesteer_atlas import observability, response_budget  # noqa: E402
from codesteer_atlas.brief import (  # noqa: E402
    brief_cut_once,
    brief_minimal_envelope,
    build_brief_lazily,
    load_brief,
    render_brief,
)
from codesteer_atlas.config import (  # noqa: E402
    BACKGROUND_REINDEX_LOG_MAX_BYTES,
    BACKGROUND_REINDEX_MIN_INTERVAL_S,
    BRIEF_LEVEL0_MAX_CHARS,
    BRIEF_LEVEL1_MAX_CHARS,
    CONTEXT_RESPONSE_MAX_CHARS,
    CURRENT_INDEX_VERSION,
    DEFAULT_INDEX_DIR,
    EXPAND_OUTLINE_MAX_MEMBERS,
    EXPAND_OUTLINE_MIN_CHARS,
    EXPAND_WINDOW_MIN_LINES,
    GRAPH_FILENAME,
    GRAPH_HTML_FILENAME,
    GRAPH_PATH_MAX_HOPS,
    GRAPH_RESPONSE_MAX_CHARS,
    PENDING_FILES_STATUS_LIMIT,
    RESPONSE_BUDGET_BRIEF0_MAX_TOKENS,
    RESPONSE_BUDGET_BRIEF1_MAX_TOKENS,
    RESPONSE_BUDGET_CONTEXT_COMPACT_MAX_BYTES,
    RESPONSE_BUDGET_CONTEXT_COMPACT_MAX_TOKENS,
    RESPONSE_BUDGET_CONTEXT_MAX_TOKENS,
    RESPONSE_BUDGET_GRAPH_MAX_TOKENS,
    RESPONSE_BUDGET_SEARCH_COMPACT_MAX_BYTES,
    RESPONSE_BUDGET_SEARCH_COMPACT_MAX_CHARS,
    RESPONSE_BUDGET_SEARCH_COMPACT_MAX_TOKENS,
    RESPONSE_BUDGET_SEARCH_MAX_BYTES,
    RESPONSE_BUDGET_SEARCH_MAX_CHARS,
    RESPONSE_BUDGET_SEARCH_MAX_TOKENS,
    SUPPORTED_EXTENSIONS,
)
from codesteer_atlas.context import (  # noqa: E402
    VALID_INTENTS,
    build_context,
    context_cut_once,
    context_minimal_envelope,
)
from codesteer_atlas.context_optimization import (  # noqa: E402
    build_class_outline,
    compact_context_payload,
    compact_search_envelope,
    context_optimization_status,
    decode_expand_ref,
    deduplicate_results,
    expand_outline_enabled,
    project_compact_search_results,
    record_selection_usage,
    resolve_response_profile,
    select_conservative,
    select_within_top_k,
    validate_expand_refs,
)
from codesteer_atlas.embeddings import FASTEMBED_MODEL_NAME, EmbeddingEngine  # noqa: E402
from codesteer_atlas.expand_helpers import (  # noqa: E402
    build_drift_notice,
    expand_skeleton_enabled,
    redact_secrets,
    skeletonize_long_function,
    window_around_lines,
)
from codesteer_atlas.graph import (  # noqa: E402
    affected,
    bfs_path,
    explain,
    graph_cut_once,
    graph_minimal_envelope,
    hubs,
    load_graph,
)
from codesteer_atlas.indexer import (  # noqa: E402
    get_git_head_sha,
    index_workspace,
    load_atlasignore_spec,
    should_ignore,
)
from codesteer_atlas.locking import is_reindex_locked  # noqa: E402
from codesteer_atlas.markdown_links import (  # noqa: E402
    extract_markdown_link_targets,
    resolve_heading_section,
)
from codesteer_atlas.models import IndexManifest, RelevanceUsage, SearchOutcome  # noqa: E402
from codesteer_atlas.origin import OriginResolver  # noqa: E402
from codesteer_atlas.rationale import deserialize_rationale_ref  # noqa: E402
from codesteer_atlas.relevance import (  # noqa: E402
    new_usage,
    public_usage_fields,
    relevance_cut_enabled,
)
from codesteer_atlas.relevance import status_block as relevance_status  # noqa: E402
from codesteer_atlas.semantic import (  # noqa: E402
    load_semantic_sidecar,
    semantic_enabled,
    semantic_index_state,
)
from codesteer_atlas.session_cache import (  # noqa: E402
    MtimeJsonCache,
    count_active_sessions,
    get_dirty_indexed_files,
    record_background_reindex,
    register_session,
    should_skip_background_reindex,
    unregister_session,
)
from codesteer_atlas.storage import StorageBackend, _version_tuple  # noqa: E402
from codesteer_atlas.watcher import (  # noqa: E402
    WATCH_DISABLED,
    get_active_pending_files,
    start_watcher_if_enabled,
)

# 4. Patch defensivo no SDK do MCP: se um tool handler síncrono demorar o
# suficiente para o cliente desistir (timeout) e enviar `notifications/cancelled`,
# o `RequestResponder` é marcado como `_completed=True`. Quando o handler
# finalmente termina e tenta responder, `respond()` levanta
# `AssertionError: Request already responded to`, que não é capturada em
# nenhum lugar do TaskGroup do anyio e derruba o processo inteiro (encerrando a
# conexão MCP). Como nosso handler síncrono não pode observar o cancelamento
# no meio da execução, simplesmente ignoramos a resposta tardia em vez de
# travar o servidor inteiro [GA-XX].
_original_responder_respond = RequestResponder.respond


async def _safe_responder_respond(self, response):
    if self._completed:
        print(
            f"[atlas] Ignorando resposta tardia para request {self.request_id} "
            "(já cancelada/concluída pelo cliente, provável timeout).",
            file=sys.stderr,
        )
        return
    await _original_responder_respond(self, response)


RequestResponder.respond = _safe_responder_respond  # type: ignore[method-assign]

# Inicializa o servidor FastMCP
app = FastMCP("CodeSteer Atlas")

# Nome do diretório padrão do índice (usado tanto para discovery quanto para
# resolução do workspace pai do índice)
INDEX_DIR_NAME = ".code-index"

# Origem da última resolução do índice (cli-arg | env | discovery |
# editor-project-dir | roots | roots-fallback | editor-project-dir-fallback |
# cwd-fallback), exposta em `atlas_status` para autodiagnóstico de configuração
# do cliente MCP (ex.: Windows GUI lança o servidor com CWD arbitrário e a
# discovery falha)
INDEX_RESOLUTION_SOURCE = "cwd-fallback"

# Timeout (s) do request `roots/list` ao cliente, para não travar um tool sync
# caso o cliente declare a capability `roots` mas não responda [R].
ROOTS_LIST_TIMEOUT_S = 5.0

# A resolução via MCP roots é tentada no máximo uma vez por processo: o root do
# workspace é estável durante toda a sessão do editor. O lock serializa a
# primeira resolução entre threads (FastMCP roda tools sync em threadpool) [R].
_ROOTS_RESOLUTION_DONE = False
_ROOTS_RESOLUTION_LOCK = threading.Lock()


def _recommend_dry_run_paths(candidates: list[dict], total_eligible: int) -> tuple[str, list[str], str]:
    ranked = sorted(
        (candidate for candidate in candidates if "/" not in candidate["path"]),
        key=lambda item: (-item["eligible_files"], item["path"]),
    )
    preferred_names = {"src", "docs", "app", "apps", "packages", "backend", "frontend"}
    recommended = [
        candidate["path"]
        for candidate in ranked
        if candidate["path"] in preferred_names or candidate["eligible_files"] > 1
    ][:3]
    if total_eligible > 200 and recommended:
        return (
            "paths",
            recommended,
            "Workspace grande detectado; prefira indexação parcial primeiro.",
        )
    return ("workspace", [], "Workspace pequeno/médio; indexação completa é razoável.")


def _discover_index_dir(base: Path) -> Optional[Path]:
    """Sobe a partir de `base` procurando uma pasta `.code-index` (estilo `.git`)."""
    base = base.resolve()
    for candidate in [base, *base.parents]:
        candidate_index = candidate / INDEX_DIR_NAME
        if candidate_index.exists():
            return candidate_index
    return None


def _file_uri_to_path(uri: str) -> Optional[Path]:
    """
    Converte uma URI `file://` (informada por um MCP root) em `Path`, de forma
    cross-platform. Retorna `None` para esquemas não-`file` ou path vazio.
    """
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    path = unquote(parsed.path)
    # Windows: `/C:/Users/...` -> `C:/Users/...`
    if os.name == "nt" and len(path) >= 3 and path[0] == "/" and path[2] == ":":
        path = path[1:]
    return Path(path) if path else None


def _list_roots_sync(ctx: "Optional[Context]") -> list[Path]:
    """
    Obtém os workspace roots informados pelo cliente MCP (capability `roots`) a
    partir de um tool handler síncrono. A ponte sync->async usa
    `anyio.from_thread.run`, válida porque o FastMCP executa tools síncronos em
    worker thread via `anyio.to_thread.run_sync`. Best-effort: qualquer falha
    (cliente sem suporte a `roots`, timeout, transporte) retorna lista vazia [R].
    """
    if ctx is None:
        return []

    async def _call() -> list:
        with anyio.fail_after(ROOTS_LIST_TIMEOUT_S):
            return await ctx.list_roots()

    try:
        roots = anyio.from_thread.run(_call)
    except Exception as e:
        print(
            f"[atlas] roots/list indisponível ({type(e).__name__}); ignorando.",
            file=sys.stderr,
        )
        return []

    paths: list[Path] = []
    for root in roots or []:
        uri = getattr(root, "uri", None)
        if uri is None:
            continue
        resolved = _file_uri_to_path(str(uri))
        if resolved is not None:
            paths.append(resolved)
    return paths


def _resolve_index_dir_via_roots(ctx: "Optional[Context]") -> None:
    """
    Atualiza `INDEX_DIR_PATH`/`INDEX_RESOLUTION_SOURCE` usando os workspace roots
    do cliente MCP, quando a resolução de startup caiu em fallback (nenhum índice
    localizado por `--index-dir`, `ATLAS_INDEX_DIR`, discovery do CWD ou env do
    editor).

    Cobre o caso de um servidor MCP registrado globalmente como plugin (Copilot,
    Cursor, Kiro), iniciado com CWD = HOME e sem as env vars próprias do editor:
    os `roots` informam a raiz real do projeto e o índice é resolvido lá — sem
    exigir configuração local por projeto [R].

    Executa no máximo uma vez por processo (root estável na sessão do editor).
    Sem efeito quando `ctx` é `None` (chamada direta em testes unitários).
    """
    global INDEX_DIR_PATH, INDEX_RESOLUTION_SOURCE, _ROOTS_RESOLUTION_DONE

    if ctx is None or _ROOTS_RESOLUTION_DONE:
        return

    with _ROOTS_RESOLUTION_LOCK:
        if _ROOTS_RESOLUTION_DONE:
            return

        # Fontes de alta confiança / índice já localizado: não sobrescreve.
        if INDEX_RESOLUTION_SOURCE in ("cli-arg", "env", "discovery", "editor-project-dir"):
            _ROOTS_RESOLUTION_DONE = True
            return

        roots = _list_roots_sync(ctx)
        if not roots:
            _ROOTS_RESOLUTION_DONE = True
            return

        # 1) Procura um `.code-index` existente subindo a partir de cada root.
        for root in roots:
            found = _discover_index_dir(root)
            if found is not None:
                INDEX_DIR_PATH = found
                INDEX_RESOLUTION_SOURCE = "roots"
                _ROOTS_RESOLUTION_DONE = True
                print(f"[atlas] Índice resolvido via MCP roots: {found}", file=sys.stderr)
                return

        # 2) Nenhum índice ainda: aponta para `.code-index` na raiz do 1º root,
        #    para que uma futura `atlas_index` crie o índice no projeto (e não no HOME).
        target = roots[0].resolve() / INDEX_DIR_NAME
        INDEX_DIR_PATH = target
        INDEX_RESOLUTION_SOURCE = "roots-fallback"
        _ROOTS_RESOLUTION_DONE = True
        print(
            f"[atlas] Índice (inexistente) apontado via MCP roots para: {target}",
            file=sys.stderr,
        )


def resolve_index_dir(
    cli_arg: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    start_dir: Optional[Path] = None,
) -> Path:
    """
    Resolve o diretório do índice seguindo a cadeia DECISAO-002:
    1. `--index-dir` (argumento de linha de comando) — maior prioridade
    2. `ATLAS_INDEX_DIR` (variável de ambiente)
    3. Discovery ascendente: sobe a partir de `start_dir` (default: CWD)
       procurando uma pasta `.code-index` (estilo `.git`), até a raiz do filesystem.
    4. Discovery ascendente a partir da raiz do projeto/workspace informada pelo
       editor via variável de ambiente — `CLAUDE_PROJECT_DIR` (Claude Code) ou
       `WORKSPACE_FOLDER_PATHS` (Cursor/VS Code) — usada quando o servidor MCP
       de um plugin é iniciado com outro CWD (ex.: o HOME do usuário) e o passo
       3 não encontra o `.code-index` do projeto.

    Se nenhum mecanismo resolver, retorna `.code-index` relativo à raiz do
    projeto informada pelo editor (quando disponível) ou ao CWD (o caller
    decide como reportar a ausência do índice).

    Como efeito colateral, registra a origem usada em `INDEX_RESOLUTION_SOURCE`.
    """
    global INDEX_RESOLUTION_SOURCE

    if cli_arg:
        resolved = Path(cli_arg)
        INDEX_RESOLUTION_SOURCE = "cli-arg"
        print(f"[atlas] Índice resolvido via --index-dir: {resolved}", file=sys.stderr)
        return resolved

    env = env if env is not None else os.environ
    env_value = env.get("ATLAS_INDEX_DIR")
    if env_value:
        resolved = Path(env_value)
        INDEX_RESOLUTION_SOURCE = "env"
        print(f"[atlas] Índice resolvido via ATLAS_INDEX_DIR: {resolved}", file=sys.stderr)
        return resolved

    # Discovery ascendente a partir do CWD (ou start_dir informado)
    current = (start_dir or Path.cwd()).resolve()
    found = _discover_index_dir(current)
    if found is not None:
        INDEX_RESOLUTION_SOURCE = "discovery"
        print(
            f"[atlas] Índice resolvido via discovery ascendente: {found}",
            file=sys.stderr,
        )
        return found

    # Fallback: discovery ascendente a partir da raiz do projeto informada
    # pelo editor. Plugins MCP podem ser iniciados com CWD diferente da raiz
    # do projeto (ex.: HOME do usuário), então o passo acima não encontra o
    # `.code-index` do projeto. Editores expõem a raiz real do projeto via
    # variáveis de ambiente próprias:
    # - `CLAUDE_PROJECT_DIR`: Claude Code.
    # - `WORKSPACE_FOLDER_PATHS`: Cursor/VS Code (pode conter múltiplos paths
    #   separados por `os.pathsep`; usamos o primeiro).
    project_dir_value = env.get("CLAUDE_PROJECT_DIR")
    project_dir_source = "CLAUDE_PROJECT_DIR"
    if not project_dir_value:
        workspace_paths = env.get("WORKSPACE_FOLDER_PATHS")
        if workspace_paths:
            project_dir_value = workspace_paths.split(os.pathsep)[0]
            project_dir_source = "WORKSPACE_FOLDER_PATHS"

    if project_dir_value:
        project_dir = Path(project_dir_value)
        found = _discover_index_dir(project_dir)
        if found is not None:
            INDEX_RESOLUTION_SOURCE = "editor-project-dir"
            print(
                f"[atlas] Índice resolvido via {project_dir_source}: {found}",
                file=sys.stderr,
            )
            return found

        INDEX_RESOLUTION_SOURCE = "editor-project-dir-fallback"
        fallback = project_dir.resolve() / INDEX_DIR_NAME
        print(
            "[atlas] AVISO: não foi possível resolver o diretório do índice "
            f"(--index-dir, ATLAS_INDEX_DIR e discovery a partir de {current} "
            f"e de {project_dir_source}={project_dir} falharam). "
            f"Usando o padrão relativo a {project_dir_source}: {fallback}",
            file=sys.stderr,
        )
        return fallback

    INDEX_RESOLUTION_SOURCE = "cwd-fallback"
    print(
        "[atlas] AVISO: não foi possível resolver o diretório do índice "
        f"(--index-dir, ATLAS_INDEX_DIR e discovery a partir de {current} falharam). "
        f"Usando o padrão: {DEFAULT_INDEX_DIR}",
        file=sys.stderr,
    )
    return DEFAULT_INDEX_DIR


def _index_not_found_error(storage: "StorageBackend") -> FileNotFoundError:
    """Mensagem de erro acionável listando os 3 mecanismos de resolução do índice."""
    return FileNotFoundError(
        f"Índice local não encontrado em '{storage.index_dir.resolve()}'. "
        "O diretório do índice é resolvido na seguinte ordem: "
        "(1) argumento --index-dir do servidor, "
        "(2) variável de ambiente ATLAS_INDEX_DIR, "
        "(3) busca ascendente por uma pasta '.code-index' a partir do CWD, "
        "(4) raiz do projeto informada pelo editor (CLAUDE_PROJECT_DIR / "
        "WORKSPACE_FOLDER_PATHS), "
        "(5) workspace roots informados pelo cliente MCP (capability 'roots'). "
        "Execute a indexação primeiro: 'atlas-index --workspace <caminho>' "
        "ou use a tool 'atlas_index'."
    )


# Caminho global do índice. Pode ser sobrescrito por argumento de linha de comando
# (ver main()) ou variável de ambiente ATLAS_INDEX_DIR; caso contrário, é
# resolvido por discovery ascendente a partir do CWD.
INDEX_DIR_PATH = resolve_index_dir()

# Estado do watcher (§3.1), reportado em `atlas_status`. Nasce "disabled": só
# `main()` ativa, e apenas atrás de ATLAS_WATCH — importar o módulo não observa nada.
WATCH_STATE = WATCH_DISABLED


def _index_workspace_root() -> Path:
    """
    Retorna o diretório de workspace correspondente ao índice resolvido
    (o pai de `.code-index`), usado como base para staleness e como default
    de `workspace` na tool `atlas_index` [C].
    """
    resolved = INDEX_DIR_PATH.resolve()
    if resolved.name == INDEX_DIR_NAME:
        return resolved.parent
    return resolved.parent if resolved.parent != resolved else resolved


_GRAPH_JSON_CACHE = MtimeJsonCache()


def _read_resolution_coverage(graph_path: Path) -> dict:
    """
    Bloco `resolution_coverage` do grafo (DECISÃO-005).

    Índice anterior a 2.2.0 não tem o bloco: responde `unknown` com o motivo, nunca
    listas vazias — uma lista vazia se leria como "nada a resolver", que é exatamente
    o índice antigo se apresentando como se tivesse resolução (Princípio VI).
    """
    unknown = {"status": "unknown", "reason": "index_version_below_2_2_0"}
    if not graph_path.exists():
        return unknown
    data = _GRAPH_JSON_CACHE.load_json(graph_path)
    if data is None:
        return unknown
    coverage = data.get("resolution_coverage")
    return coverage if isinstance(coverage, dict) else unknown


def _semantic_status(storage: StorageBackend, ctx: "Optional[Context]" = None, error: Optional[Exception] = None) -> dict:
    enabled = semantic_enabled()
    origin, egress = OriginResolver(ctx=ctx).describe()
    sidecar = load_semantic_sidecar(storage.index_dir)
    reason: Optional[str]
    if error is not None or not storage.exists():
        index, reason = "absent", "index_missing" if error is None else "manifest_unreadable"
    else:
        try:
            index, reason = semantic_index_state(storage.index_dir, storage.get_manifest())
        except Exception:
            index, reason = "absent", "manifest_unreadable"
    return {
        "enabled": enabled,
        "origin": origin,
        "egress": egress,
        "index": index,
        **({"index_reason": reason} if reason else {}),
        "last_generation": (sidecar or {}).get("last_generation"),
    }


def _scip_guard_status_block(graph_path: Path) -> dict:
    """Expõe `scip_guard` em `atlas_status` apenas quando presente em `graph.json`."""
    if not graph_path.exists():
        return {}
    try:
        with open(graph_path, "r", encoding="utf-8") as f:
            scip = json.load(f).get("scip")
    except Exception:
        return {}
    if not isinstance(scip, dict):
        return {}
    guard_status = scip.get("guard_status")
    guard_warning = scip.get("guard_warning")
    if not guard_status and scip.get("status") != "preserved_by_guard":
        return {}
    payload: dict = {"status": scip.get("status"), "edges": int(scip.get("edges", 0) or 0)}
    if guard_status:
        payload["guard_status"] = guard_status
    if guard_warning:
        payload["guard_warning"] = guard_warning
    if scip.get("head_sha"):
        payload["head_sha"] = scip.get("head_sha")
    return {"scip_guard": payload}


def _observability_status_block() -> dict:
    """
    Bloco `observability` de `atlas_status`: AUSENTE quando
    `ATLAS_OBSERVABILITY` não é `"1"` (DOD3) — nunca `{"enabled": false}`, para
    não sugerir que existe estado a inspecionar quando não há nenhum.
    """
    if not observability.observability_enabled():
        return {}
    return {"observability": observability.get_observability_status()}


def get_status_data(ctx: "Optional[Context]" = None) -> dict:
    """
    Obtém metadados e status de diagnóstico do índice.

    `pending_files` reúne a união deduplicada dos arquivos pendentes do watcher
    ativo e dos arquivos indexados com modificações locais no Git, capada em
    `PENDING_FILES_STATUS_LIMIT`; `pending_files_count` informa o total antes do cap.
    """
    storage = StorageBackend(index_dir=INDEX_DIR_PATH)
    reindexing = is_reindex_locked(INDEX_DIR_PATH)
    graph_path = storage.index_dir / GRAPH_FILENAME
    graph_viewer_path = storage.index_dir / GRAPH_HTML_FILENAME

    if not storage.exists():
        return {
            "index_exists": False,
            "total_chunks": 0,
            "repos_indexed": [],
            "embedding_model": FASTEMBED_MODEL_NAME,
            "embedding_backend": "fastembed",
            "storage_backend": "lancedb",
            "index_path": str(storage.index_dir.resolve()),
            "index_resolution": INDEX_RESOLUTION_SOURCE,
            "last_indexed_at": None,
            "git_head_sha": None,
            "is_stale": False,
            "stale_reasons": [],
            "pending_files_count": 0,
            "pending_files": [],
            "active_sessions": 0,
            "languages_indexed": [],
            "reindexing": reindexing,
            "graph_available": False,
            "graph_viewer_path": None,
            "resolution_coverage": _read_resolution_coverage(graph_path),
            "watch": WATCH_STATE,
            "semantic": _semantic_status(storage, ctx),
            "relevance": relevance_status(),
            "context_optimization": context_optimization_status(),
            **_scip_guard_status_block(graph_path),
            **_observability_status_block(),
        }

    try:
        manifest = storage.get_manifest()
        workspace_root = _index_workspace_root()

        # Staleness é calculada a partir do workspace pai do índice resolvido [C],
        # não do CWD do processo (que pode ser arbitrário em clientes MCP).
        current_git_sha = get_git_head_sha(workspace_root)
        head_moved = bool(
            current_git_sha
            and manifest.git_head_sha
            and current_git_sha != manifest.git_head_sha
        )
        watcher_pending = get_active_pending_files(INDEX_DIR_PATH, limit=None)
        dirty_files = get_dirty_indexed_files(
            workspace_root, manifest.files.keys(), limit=None
        )
        stale_reasons: list[str] = []
        if head_moved:
            stale_reasons.append("head_moved")
        if watcher_pending:
            stale_reasons.append("watcher_pending")
        if dirty_files:
            stale_reasons.append("working_tree_dirty")
        combined_pending = sorted(set(watcher_pending) | set(dirty_files))
        is_stale = bool(stale_reasons)

        return {
            "index_exists": True,
            "total_chunks": manifest.total_chunks,
            "repos_indexed": manifest.repos_indexed,
            "embedding_model": manifest.embedding_model,
            "embedding_backend": manifest.embedding_backend,
            "storage_backend": manifest.storage_backend,
            "index_path": str(storage.index_dir.resolve()),
            "index_resolution": INDEX_RESOLUTION_SOURCE,
            "last_indexed_at": manifest.last_indexed_at,
            "git_head_sha": manifest.git_head_sha,
            "is_stale": is_stale,
            "stale_reasons": stale_reasons,
            "pending_files_count": len(combined_pending),
            "pending_files": combined_pending[:PENDING_FILES_STATUS_LIMIT],
            "active_sessions": count_active_sessions(INDEX_DIR_PATH),
            "languages_indexed": manifest.languages_indexed,
            "reindexing": reindexing,
            "graph_available": graph_path.exists(),
            "graph_viewer_path": str(graph_viewer_path.resolve()) if graph_viewer_path.exists() else None,
            "resolution_coverage": _read_resolution_coverage(graph_path),
            "watch": WATCH_STATE,
            "semantic": _semantic_status(storage, ctx),
            "relevance": relevance_status(),
            "context_optimization": context_optimization_status(),
            **_scip_guard_status_block(graph_path),
            **_observability_status_block(),
        }
    except Exception as e:
        print(f"Erro ao ler diagnóstico do índice: {e}", file=sys.stderr)
        return {
            "index_exists": True,
            "error": str(e),
            "index_resolution": INDEX_RESOLUTION_SOURCE,
            "stale_reasons": [],
            "pending_files_count": 0,
            "pending_files": [],
            "active_sessions": count_active_sessions(INDEX_DIR_PATH),
            "reindexing": reindexing,
            "graph_available": False,
            "graph_viewer_path": None,
            "resolution_coverage": _read_resolution_coverage(graph_path),
            "watch": WATCH_STATE,
            "semantic": _semantic_status(storage, ctx, e),
            "relevance": relevance_status(),
            "context_optimization": context_optimization_status(),
            **_scip_guard_status_block(graph_path),
            **_observability_status_block(),
        }


def _finish_observed(tool: str, start: float, text: str, *, extra: Optional[dict] = None) -> str:
    """
    Publica um evento de observabilidade de sucesso para `tool` quando
    `ATLAS_OBSERVABILITY=1`, medindo a duração (relógio monotônico) desde
    `start` até aqui — já incluindo enriquecimento, corte e contagem de
    tokens; a persistência do evento em si fica FORA dessa janela (D1).
    Nunca altera `text` nem propaga falha própria: erro de observabilidade
    nunca substitui o resultado de negócio da tool.
    """
    if not observability.observability_enabled():
        return text
    try:
        duration_ms = (time.monotonic() - start) * 1000
        extra = dict(extra or {})
        warnings = extra.pop("warnings", []) or []
        truncated = extra.pop("truncated", bool(warnings))
        measurement = response_budget.measure_response(text)
        event = observability.build_event(
            tool=tool,
            outcome="success",
            duration_ms=duration_ms,
            measurement=measurement,
            truncated=truncated,
            warnings=warnings,
            extra=extra,
        )
        observability.record_event(INDEX_DIR_PATH, event)
    except Exception as e:
        print(f"[atlas] Observabilidade: falha ao registrar evento de {tool}: {e}", file=sys.stderr)
    return text


def _finish_observed_error(
    tool: str, start: float, error: BaseException, *, extra: Optional[dict] = None
) -> None:
    """Publica o evento de erro simétrico a `_finish_observed`; nunca propaga."""
    if not observability.observability_enabled():
        return
    try:
        duration_ms = (time.monotonic() - start) * 1000
        event = observability.build_event(
            tool=tool, outcome="error", duration_ms=duration_ms, error=error, extra=extra
        )
        observability.record_event(INDEX_DIR_PATH, event)
    except Exception as e:
        print(
            f"[atlas] Observabilidade: falha ao registrar evento de erro de {tool}: {e}",
            file=sys.stderr,
        )


def _resolve_note_candidates(name_to_paths: dict, key: str) -> list[str]:
    if key in name_to_paths:
        return sorted(name_to_paths[key])
    prefix = f"{key}-"
    matches = []
    for stem, paths in name_to_paths.items():
        if stem.startswith(prefix):
            matches.extend(paths)
    return sorted(matches)


# --- MCP Tools ---


@app.tool()
def atlas_search(
    query: str,
    top_k: int = 5,
    repo: Optional[str] = None,
    language: Optional[str] = None,
    path_prefix: Optional[str] = None,
    include_content: bool = False,
    limit: Optional[int] = None,
    structural: bool = False,
    response_profile: str = "default",
    ctx: "Context | None" = None,
) -> str:
    """
    Search code AND documents in the project's local index — your FIRST tool to find,
    explore or investigate anything here, before broad file reads or grep.

    Runs a semantic hybrid search (vector + BM25, fused via RRF) over pre-indexed chunks
    of source code (classes/functions/methods) and documents (Markdown, text, JSON/YAML/
    TOML). Pass natural language or exact symbols. To get your bearings in an unfamiliar
    project first, use `atlas_brief`.

    Token-efficient two-pass pattern: by default this returns metadata only (file_path,
    lines, symbol, type, score). Locate first, then read the exact lines with `Read`, or
    re-call with include_content=true for the few results whose content you actually need.

    Call directly — do NOT call `atlas_status` first "just to check". If the index does
    not exist yet, this raises an actionable error explaining how to build it (see
    `atlas_index`).

    Omit response_profile to respect the operator configuration. Do not select
    "full" routinely: it overrides ATLAS_CONTEXT_OPTIMIZATION even when enabled.
    Start with metadata and expand only symbols needed to close an evidence gap.
    Start with only one or two directly relevant symbols; inspect their contents
    before expanding helpers, types or additional results. Do not expand every
    search hit automatically. Stop when the task has sufficient evidence.
    Use atlas_expand(refs) for omitted content; use "full" only when explicitly
    requested or when fields omitted by the compact format are required.

    Args:
        query: Natural language description or exact symbols to find.
        top_k: Max results, 1-50. Defaults to 5.
        repo: Optional repository name filter.
        language: Optional language filter (e.g. 'python', 'javascript', 'go').
        path_prefix: Optional path prefix filter (e.g. 'src/controllers').
        include_content: When true, includes each result's 'content'. Defaults to false
            (metadata/location only) to save tokens. Compact profile never turns content on.
        limit: Alias for 'top_k'; overrides it when provided.
        structural: When true, adds a graph spreading-activation arm to the RRF fusion
            for this call only. Defaults to false (opt-in; does not change default ranking).
        response_profile: `default` follows ATLAS_CONTEXT_OPTIMIZATION; `full` keeps the
            current delivery format; `compact` applies deterministic compaction and,
            when ATLAS_RELEVANCE is on, Jev's top_k cut (or the conservative selection
            with ATLAS_RELEVANCE_CUT=0).

    Returns:
        JSON with `results` (each: file_path, lines, symbol, type, language, score, repo,
        `match_arms`, and `content` only when include_content=true),
        `total_chunks_searched`, and `query_time_ms`.

        Compact profile omits score/match_arms/language/timing from results and adds
        expansion `ref`s; use `atlas_expand` for omitted content. When Jev evaluated the
        hits, a compact response may hold fewer than top_k results: `omitted.relevance`
        counts hits Jev judged more likely irrelevant than direct evidence. Pass
        response_profile="full" only if you need those hits back.

        A commit message result has `type="commit"`, `language="git"`, a `commit`
        object (id, repo, subject, body, dates, files_touched, is_revert,
        reverted_commit_id) and no code lines — it is matched to files through
        `commit.files_touched`.

        `match_arms` names which arms of the hybrid search retrieved the chunk:
        `vector` (semantic), `fts` (BM25), and `graph` (structural, only when
        structural=true). A hit found by both vector and fts had consensus between them;
        a hit from a single arm is weaker evidence and worth confirming before acting
        on it.

        Markdown results may also include `markdown_references`
        ({file_path, anchor, resolved_section}) for links to other `.md` files.
        Code results may include `rationale_refs` ({kind, key, note_path?, text?, candidates?}).

        A `warnings` array appears ONLY when the hybrid search ran degraded:
        `fts_unavailable` (BM25 arm failed — results are vector-only, so exact symbol
        and error-string matches may be missing), `vector_search_unavailable`
        (semantic arm failed — results are keyword-only, so paraphrased queries may miss),
        `cross_encoder_unavailable` (ATLAS_RERANK_MODEL was set but the model failed to
        load — order fell back to lexical rerank), `structural_arm_unavailable`
        (structural=true but graph.json is missing or unreadable — the graph arm was
        skipped), `git_history_unavailable` (the local Git history layer is missing or
        unreadable — code results are unaffected),
        `semantic_layer_unavailable` (the opt-in semantic index is not
        ready) and `semantic_arm_unavailable` (the semantic vector arm failed).
        The last two keep vector+FTS results available but indicate that semantic
        recall is incomplete. Opt-in Jev relevance (`ATLAS_RELEVANCE=1`) may add
        `relevance_unavailable`, `relevance_invalid_response`,
        `relevance_low_confidence`, `relevance_budget_exceeded` or
        `relevance_cost_unknown`. When Jev fails or times out, ranking falls back
        to the local reranker — do NOT reindex solely for a Jev warning.
        `relevance_cost_unknown` only means billing was unavailable; it is not by
        itself a ranking degradation. Treat index-arm degradation (fts/vector/
        semantic/structural) as incomplete: reindex with `atlas_index(full=true)`
        before concluding that something does not exist. When both original arms
        fail the call raises instead of returning an empty result set.
    """
    _obs_start = time.monotonic()
    usage = new_usage()
    extra: dict[str, Any] = {
        "top_k": top_k,
        "include_content": include_content,
        "response_profile": response_profile,
    }
    try:
        return _atlas_search_impl(
            query=query,
            top_k=top_k,
            repo=repo,
            language=language,
            path_prefix=path_prefix,
            include_content=include_content,
            limit=limit,
            structural=structural,
            response_profile=response_profile,
            ctx=ctx,
            relevance_usage=usage,
            _obs_start=_obs_start,
        )
    except Exception as e:
        extra["relevance_usage"] = public_usage_fields(usage)
        _finish_observed_error(
            "atlas_search",
            _obs_start,
            e,
            extra=extra,
        )
        raise
    finally:
        observability.log_relevance_cost(usage)


def _search_cut_once(payload: dict) -> bool:
    """
    Corte de `atlas_search` (§4.1 do plano observabilidade-tokens-consultas):
    remove UM resultado inteiro da cauda por vez — nunca mutila `content`/
    `commit`/paths/símbolos internamente — preservando ordem e identidade dos
    sobreviventes.
    """
    results = payload.get("results")
    if isinstance(results, list) and results:
        results.pop()
        truncated = dict(payload.get("truncated") or {})
        truncated["results"] = truncated.get("results", 0) + 1
        payload["truncated"] = truncated
        if "omitted" in payload:
            payload["omitted"]["budget"] = truncated["results"]
        warnings = set(payload.get("warnings") or [])
        warnings.add("truncated_for_budget")
        payload["warnings"] = sorted(warnings)
        return True
    return False


def _search_minimal_envelope(payload: dict) -> dict:
    """
    Envelope mínimo de `atlas_search`: mesmo com `results=[]`, `truncated.results`
    declara quantos resultados existiam — nunca finge ausência de correspondências
    quando o corte, não a busca, é a causa (guardrail do IPD/D3).
    """
    already_truncated = (payload.get("truncated") or {}).get("results", 0)
    total_results = len(payload.get("results") or []) + already_truncated
    warnings = set(payload.get("warnings") or [])
    warnings.add("truncated_for_budget")
    minimal = {
        "results": [],
        "total_chunks_searched": payload.get("total_chunks_searched"),
        "query_time_ms": payload.get("query_time_ms"),
        "truncated": {"results": total_results},
        "warnings": sorted(warnings),
    }
    if "omitted" in payload:
        minimal["omitted"] = {**payload["omitted"], "budget": total_results}
    return minimal


def assemble_search_payload(
    storage: "StorageBackend",
    results: list,
    manifest,
    *,
    include_content: bool,
    query_time_ms: float,
    warnings: Optional[list] = None,
) -> dict:
    """
    Monta o payload de `atlas_search` ANTES do orçamento de resposta: serializa
    cada resultado recuperado (incluindo o enriquecimento markdown/rationale),
    mas não aplica corte nem mede tokens — isso é `response_budget.finalize_response`
    na tool MCP. Compartilhado com `scripts/eval_search.py --delivery` (§4.4 do
    plano observabilidade-tokens-consultas) para o harness nunca duplicar a
    regra de serialização do servidor.
    """
    # Cache local de seções por arquivo referenciado, para evitar lookups
    # repetidos ao resolver #anchor de múltiplos links para o mesmo .md [F]
    sections_cache: dict = {}

    # Mapa stem (lowercase, sem .md) -> paths .md, para resolver wikilinks
    # "bare" ([[mcp-server]]) globalmente contra manifest.files [F]
    name_to_paths: dict = {}
    for file_path in manifest.files:
        if file_path.lower().endswith(".md"):
            stem = posixpath.basename(file_path)[: -len(".md")].lower()
            name_to_paths.setdefault(stem, []).append(file_path)

    serialized_results = []
    for r in results:
        # Resultado histórico (F5.1): sem linhas de código; a associação a arquivos
        # é `commit.files_touched` e a mensagem só vai quando include_content=true
        if r.type == "commit" and r.commit is not None:
            commit_item = {
                "type": "commit",
                "language": r.language,
                "score": r.score,
                "repo": r.repo,
                "match_arms": r.match_arms,
                "commit": r.commit.model_dump(),
            }
            if include_content:
                commit_item["content"] = r.content
            serialized_results.append(commit_item)
            continue
        item = {
            "file_path": r.file_path,
            "lines": [r.start_line, r.end_line],
            "symbol": r.scope_name,
            "type": r.scope_type,
            "language": r.language,
            "score": r.score,
            "repo": r.repo,
            "match_arms": r.match_arms,
        }
        if include_content:
            item["content"] = r.content

        # Enriquece resultados markdown com referências a outros .md detectadas
        # no conteúdo, resolvendo #anchor contra seções já indexadas (Seção 4.2 do plan.md)
        if r.language == "markdown":
            targets = extract_markdown_link_targets(
                r.content or "", r.file_path, name_to_paths=name_to_paths
            )
            if targets:
                markdown_references = []
                for target in targets:
                    resolved_section = None
                    if target.anchor is not None and target.file_path is not None:
                        if target.file_path not in sections_cache:
                            sections_cache[target.file_path] = storage.get_sections_by_file_path(
                                target.file_path
                            )
                        resolved_section = resolve_heading_section(
                            target.anchor, sections_cache[target.file_path]
                        )
                    markdown_ref: dict = {
                        "file_path": target.file_path,
                        "anchor": target.anchor,
                        "resolved_section": resolved_section,
                    }
                    if target.alias is not None:
                        markdown_ref["alias"] = target.alias
                    if target.candidates:
                        markdown_ref["candidates"] = target.candidates
                    markdown_references.append(markdown_ref)
                item["markdown_references"] = markdown_references
        elif r.references:
            rationale_refs = []
            for raw_ref in r.references:
                rationale_ref = deserialize_rationale_ref(raw_ref)
                if rationale_ref is None:
                    continue
                if rationale_ref.kind == "annotation":
                    rationale_refs.append(
                        {
                            "kind": "annotation",
                            "key": rationale_ref.key,
                            "text": rationale_ref.text,
                        }
                    )
                    continue
                candidates = _resolve_note_candidates(name_to_paths, rationale_ref.key)
                resolved = candidates[0] if len(candidates) == 1 else None
                entry: dict = {
                    "kind": rationale_ref.kind,
                    "key": rationale_ref.key,
                    "note_path": resolved,
                }
                if len(candidates) > 1:
                    entry["candidates"] = candidates
                rationale_refs.append(entry)
            if rationale_refs:
                item["rationale_refs"] = rationale_refs

        serialized_results.append(item)

    response = {
        "results": serialized_results,
        "total_chunks_searched": manifest.total_chunks,
        "query_time_ms": round(query_time_ms, 2),
    }

    # Só presente quando algum braço da busca falhou: a ausência do campo é o
    # sinal de que o resultado veio da busca híbrida completa
    if warnings:
        response["warnings"] = sorted(set(warnings))

    return response


def prepare_search_delivery(
    storage: StorageBackend,
    manifest: IndexManifest,
    outcome: SearchOutcome,
    *,
    query: str = "",
    top_k: int = 10,
    include_content: bool = False,
    profile: str = "full",
    query_time_ms: float = 0.0,
    budget: Optional[response_budget.ResponseBudget] = None,
    optimization_stage: str = "selection",
    relevance_usage: Optional[RelevanceUsage] = None,
) -> tuple[str, response_budget.ResponseMeasurement]:
    """Montagem única para MCP e avaliação; não recupera nem avalia candidatos."""
    if profile not in {"full", "compact"} or optimization_stage not in {"projection", "dedup", "selection"}:
        raise ValueError("Perfil ou estágio de entrega inválido")
    relevance_usage = relevance_usage if relevance_usage is not None else RelevanceUsage(search_id="delivery")
    results = list(outcome.results)
    warnings = list(outcome.warnings or [])
    pool = getattr(outcome, "candidate_pool", None)
    recovered = list(pool) if pool is not None else list(results)
    local_fallback = getattr(outcome, "local_fallback", None) or recovered

    omitted = {"redundancy": 0, "relevance": 0, "budget": 0}

    if profile == "compact":
        candidates = recovered if optimization_stage != "projection" else results
        results = list(candidates)
        evaluations = getattr(outcome, "pool_evaluations", None) or outcome.evaluations
        history_slots = top_k
        if evaluations and optimization_stage == "selection" and relevance_cut_enabled():
            # top_k vira teto: dedup, janela na ordem Jev e corte sem repor; commits só
            # ocupam vagas que o pool já não preenchia.
            deduped = deduplicate_results(results)
            omitted["redundancy"] = deduped.removed_by_redundancy
            selected = select_within_top_k(
                deduped.results, query, evaluations, top_k=top_k,
                local_fallback=local_fallback,
            )
            results = selected.results
            omitted["relevance"] = selected.removed_by_relevance
            warnings.extend(selected.warnings)
            history_slots = max(len(results), top_k - selected.removed_by_relevance)
        else:
            if evaluations and optimization_stage == "selection":
                selected = select_conservative(
                    results, query, evaluations, top_k=len(results),
                    local_fallback=local_fallback,
                )
                results = selected.results
                omitted["relevance"] = selected.removed_by_relevance
                warnings.extend(selected.warnings)
            if optimization_stage != "projection":
                deduped = deduplicate_results(results)
                results = deduped.results
                omitted["redundancy"] = deduped.removed_by_redundancy
        results = results[:top_k]
        if pool is not None and optimization_stage != "projection":
            results = storage._merge_typed(results, outcome.history_candidates, history_slots)
        record_selection_usage(
            relevance_usage,
            recovered=recovered,
            selected=results,
            removed_by_redundancy=omitted["redundancy"],
            removed_by_relevance=omitted["relevance"],
        )
        items, envelope_repo = project_compact_search_results(
            results,
            include_content=include_content,
            file_hashes=manifest.files,
        )
        response = compact_search_envelope(
            results=items,
            repo=envelope_repo,
            warnings=warnings,
            omitted=omitted,
            total_chunks_searched=manifest.total_chunks,
        )
        budget = budget or response_budget.ResponseBudget(
            "search",
            RESPONSE_BUDGET_SEARCH_COMPACT_MAX_CHARS,
            RESPONSE_BUDGET_SEARCH_COMPACT_MAX_BYTES,
            RESPONSE_BUDGET_SEARCH_COMPACT_MAX_TOKENS,
        )
    else:
        response = assemble_search_payload(
            storage,
            results,
            manifest,
            include_content=include_content,
            query_time_ms=query_time_ms,
            warnings=warnings,
        )
        budget = budget or response_budget.ResponseBudget(
            "search",
            RESPONSE_BUDGET_SEARCH_MAX_CHARS,
            RESPONSE_BUDGET_SEARCH_MAX_BYTES,
            RESPONSE_BUDGET_SEARCH_MAX_TOKENS,
        )

    text, measurement = response_budget.finalize_response(
        response,
        budget,
        cut_once=_search_cut_once,
        minimal_envelope=_search_minimal_envelope,
        budget_block="on_cut" if profile == "compact" else "always",
    )
    relevance_usage.bytes_delivered = measurement.bytes
    relevance_usage.removed_by_budget = (json.loads(text).get("truncated") or {}).get("results", 0)
    return text, measurement


def _atlas_search_impl(
    query: str,
    top_k: int,
    repo: Optional[str],
    language: Optional[str],
    path_prefix: Optional[str],
    include_content: bool,
    limit: Optional[int],
    structural: bool,
    response_profile: str,
    ctx: "Context | None",
    relevance_usage,
    _obs_start: float,
) -> str:
    start_time = time.time()

    if limit is not None:
        top_k = limit

    # Validação obrigatória da entrada [V01]
    if not query or not query.strip():
        raise ValueError("O parâmetro 'query' é obrigatório e não pode ser vazio.")

    # Validação do limite de resultados [V02, L01]
    if top_k < 1 or top_k > 50:
        raise ValueError("O parâmetro 'top_k' deve estar entre 1 e 50.")

    profile = resolve_response_profile(response_profile)

    _resolve_index_dir_via_roots(ctx)
    storage = StorageBackend(index_dir=INDEX_DIR_PATH)
    if not storage.exists():
        raise _index_not_found_error(storage)

    # Coleta filtros informados
    filters = {}
    if repo:
        filters["repo"] = repo
    if language:
        filters["language"] = language
    if path_prefix:
        filters["path_prefix"] = path_prefix

    # Inicializa o EmbeddingEngine e gera o embedding da query (Lazy Loading) [GA-07]
    embedding_engine = EmbeddingEngine()
    query_vector = embedding_engine.encode_single(query)

    # Executa a busca híbrida (cosseno + BM25 FTS + RRF) no LanceDB
    outcome = storage.search_hybrid(
        query_vector=query_vector,
        query_text=query,
        filters=filters,
        top_k=top_k,
        structural=structural,
        relevance_usage=relevance_usage,
        include_candidates=(profile == "compact"),
    )
    text, measurement = prepare_search_delivery(
        storage, storage.get_manifest(), outcome, query=query, top_k=top_k,
        include_content=include_content, profile=profile,
        query_time_ms=(time.time() - start_time) * 1000,
        relevance_usage=relevance_usage,
    )
    final = json.loads(text)
    omitted_budget = relevance_usage.removed_by_budget
    return _finish_observed(
        "atlas_search",
        _obs_start,
        text,
        extra={
            "top_k": top_k,
            "include_content": include_content,
            "response_profile": profile,
            "results_returned": len(final.get("results") or []),
            "results_omitted": omitted_budget,
            "warnings": final.get("warnings") or [],
            "truncated": bool(final.get("truncated")),
            "relevance_usage": public_usage_fields(relevance_usage),
        },
    )


def _dump_graph_payload(
    payload: dict, *, mode: str, tool_start: float, extra: Optional[dict] = None
) -> str:
    budget = response_budget.ResponseBudget(
        "graph", GRAPH_RESPONSE_MAX_CHARS, GRAPH_RESPONSE_MAX_CHARS, RESPONSE_BUDGET_GRAPH_MAX_TOKENS
    )
    text, _measurement = response_budget.finalize_response(
        payload, budget, cut_once=graph_cut_once, minimal_envelope=graph_minimal_envelope
    )
    final = json.loads(text)
    observed_extra = dict(extra or {})
    observed_extra["mode"] = mode
    observed_extra["warnings"] = final.get("warnings") or []
    observed_extra["truncated"] = bool(final.get("truncated"))
    return _finish_observed("atlas_graph", tool_start, text, extra=observed_extra)


@app.tool()
def atlas_graph(
    mode: str,
    target: Optional[str] = None,
    source: Optional[str] = None,
    top_n: int = 10,
    ctx: "Context | None" = None,
) -> str:
    """
    Query the derived knowledge graph for hubs, paths, neighborhood explanations,
    or the reverse-impact radius of a node.

    Call this directly when the question is about connectivity, rationale,
    centrality, or "what breaks if I change this?" in the indexed workspace.
    It reads the derived `graph.json` produced by `atlas_index`; it does not
    rebuild the graph itself.

    Args:
        mode: One of `hubs`, `path`, `explain`, or `affected`.
        target: Required for `path`, `explain`, and `affected`. Accepts exact node id,
            exact label, or a unique suffix.
        source: Required for `path`. Accepts exact node id, exact label, or a unique suffix.
        top_n: Number of hubs to return for `hubs` mode. Must be between 1 and 50.

    Returns:
        JSON string for the selected mode.

        When the workspace has an indexed Git history, the graph also holds
        `commit` nodes linked to the symbols they changed by `touches` edges.
        `explain` groups those commits under `neighbors.commit` (with
        `edge_kind="touches"`) and `path` may traverse a `touches` edge, so a
        symbol can be reached from a commit and vice versa. `affected` and `hubs`
        ignore both: a commit is history, not a code dependency, and `touches`
        never contributes to node degree.
    """
    _obs_start = time.monotonic()
    try:
        return _atlas_graph_impl(mode, target, source, top_n, ctx, _obs_start)
    except Exception as e:
        _finish_observed_error("atlas_graph", _obs_start, e, extra={"mode": mode})
        raise


def _atlas_graph_impl(
    mode: str,
    target: Optional[str],
    source: Optional[str],
    top_n: int,
    ctx: "Context | None",
    _obs_start: float,
) -> str:
    _resolve_index_dir_via_roots(ctx)

    if mode not in {"hubs", "path", "explain", "affected"}:
        raise ValueError("O parâmetro 'mode' deve ser 'hubs', 'path', 'explain' ou 'affected'.")
    if top_n < 1 or top_n > 50:
        raise ValueError("O parâmetro 'top_n' deve estar entre 1 e 50.")

    graph = load_graph(INDEX_DIR_PATH)

    if mode == "hubs":
        payload = {"mode": "hubs", "items": hubs(graph, top_n)}
        return _dump_graph_payload(payload, mode=mode, tool_start=_obs_start)

    if mode == "path":
        if not source or not target:
            raise ValueError("Os parâmetros 'source' e 'target' são obrigatórios em mode='path'.")
        payload = bfs_path(graph, source, target, max_hops=GRAPH_PATH_MAX_HOPS)
        payload["mode"] = "path"
        return _dump_graph_payload(payload, mode=mode, tool_start=_obs_start)

    if mode == "affected":
        if not target:
            raise ValueError("O parâmetro 'target' é obrigatório em mode='affected'.")
        payload = affected(graph, target)
        payload["mode"] = "affected"
        return _dump_graph_payload(payload, mode=mode, tool_start=_obs_start)

    if not target:
        raise ValueError("O parâmetro 'target' é obrigatório em mode='explain'.")
    payload = explain(graph, target)
    payload["mode"] = "explain"
    return _dump_graph_payload(payload, mode=mode, tool_start=_obs_start)


@app.tool()
def atlas_context(
    target: str,
    intent: str,
    response_profile: str = "default",
    ctx: "Context | None" = None,
) -> str:
    """
    Assemble a task-oriented context pack for a symbol or file in one call.

    Use this first when you already know which symbol or file you will edit,
    debug, review, or understand. It composes neighborhood, impact radius,
    inferred tests and brief layer under a token budget so you do not need
    to chain atlas_graph / atlas_brief / atlas_search yourself.

    Omit response_profile to respect the operator configuration. An explicit
    "full" overrides ATLAS_CONTEXT_OPTIMIZATION; use it only when requested or
    when the full representation is required.

    Args:
        target: Node id, exact label, or unique suffix (same resolution as atlas_graph).
        intent: One of `edit`, `debug`, `review`, or `understand`.
        response_profile: `default` follows ATLAS_CONTEXT_OPTIMIZATION; `full` keeps
            the current format; `compact` drops duplicated target/symbol and
            layer/brief_layer representations. Does not call Jev.

    Returns:
        JSON string with `target`, `intent`, `sections`, optional `truncated`,
        `warnings` and `budget` (compact profile: `budget` limits appear only when
        something was cut).

        Only `intent="debug"` carries `sections.recent_history`: commits linked to the
        target by `touches`, newest first, each with `commit`, `via`, optional
        `via_location` and `stale`. Its degradation is declared in `warnings` as
        `git_history_unavailable`, `git_history_partial`, `git_history_stale` or
        `git_history_empty`.
    """
    # @MindSpec: Input target+intent | Output JSON ≤ CONTEXT_RESPONSE_MAX_CHARS | Error ValueError / índice ausente
    _obs_start = time.monotonic()
    try:
        return _atlas_context_impl(target, intent, response_profile, ctx, _obs_start)
    except Exception as e:
        _finish_observed_error("atlas_context", _obs_start, e, extra={"intent": intent})
        raise


def _atlas_context_impl(
    target: str,
    intent: str,
    response_profile: str,
    ctx: "Context | None",
    _obs_start: float,
) -> str:
    _resolve_index_dir_via_roots(ctx)

    if not target or not str(target).strip():
        raise ValueError("O parâmetro 'target' é obrigatório.")
    if intent not in VALID_INTENTS:
        raise ValueError(
            "O parâmetro 'intent' deve ser 'edit', 'debug', 'review' ou 'understand'."
        )

    profile = resolve_response_profile(response_profile)
    storage = StorageBackend(index_dir=INDEX_DIR_PATH)
    if not storage.exists():
        raise _index_not_found_error(storage)

    graph = load_graph(INDEX_DIR_PATH)
    payload = build_context(
        graph,
        target=target,
        intent=intent,
        manifest=storage.get_manifest(),
        brief=load_brief(INDEX_DIR_PATH),
        semantic_enabled=semantic_enabled(),
        semantic_ready=semantic_index_state(INDEX_DIR_PATH, storage.get_manifest())[0] == "ready",
        semantic_sidecar=load_semantic_sidecar(INDEX_DIR_PATH),
        purpose_lookup=storage.lookup_purpose,
        history_lookup=storage.lookup_commits,
        history_state=storage.get_history_state(),
    )
    if profile == "compact":
        payload = compact_context_payload(payload)
        budget = response_budget.ResponseBudget(
            "context",
            RESPONSE_BUDGET_CONTEXT_COMPACT_MAX_BYTES,
            RESPONSE_BUDGET_CONTEXT_COMPACT_MAX_BYTES,
            RESPONSE_BUDGET_CONTEXT_COMPACT_MAX_TOKENS,
        )
    else:
        budget = response_budget.ResponseBudget(
            "context",
            CONTEXT_RESPONSE_MAX_CHARS,
            CONTEXT_RESPONSE_MAX_CHARS,
            RESPONSE_BUDGET_CONTEXT_MAX_TOKENS,
        )
    text, _measurement = response_budget.finalize_response(
        payload, budget, cut_once=context_cut_once, minimal_envelope=context_minimal_envelope,
        budget_block="on_cut" if profile == "compact" else "always",
    )
    final = json.loads(text)
    return _finish_observed(
        "atlas_context",
        _obs_start,
        text,
        extra={
            "intent": intent,
            "response_profile": profile,
            "warnings": final.get("warnings") or [],
            "truncated": bool(final.get("truncated")),
        },
    )


@app.tool()
def atlas_expand(
    refs: list[str],
    include_content: bool = True,
    focus_lines: Optional[list[int]] = None,
    ctx: "Context | None" = None,
) -> str:
    """
    Expand compact search references by chunk id — no embedding and no Jev.

    Start with only one or two refs, then inspect the response before expanding
    more. Each additional ref must fill a specific evidence gap. Use three to five
    only when the task already requires comparing those symbols; never open all
    hits automatically. Stop when there is enough evidence to answer.

    Pass up to five `ref` values from a compact `atlas_search` response. Each ref
    identifies a chunk in the current index (not a historical snapshot).
    Legacy Base64 references are also supported. If the file changed or the
    chunk is gone, the item is marked obsolete without returning stale lines
    (with a structured `drift` notice on `file_changed`).
    Content comes from the original symbol's indexed line range, including text
    truncated during indexing. Known secrets and sensitive config values are
    redacted with `[REDACTED_SECRET]`. If content_complete is false, pass
    next_ref to atlas_expand again and concatenate content in content_range
    order (character offsets, exclusive end). Follow next_ref only if the
    remaining content is needed; a complete symbol requires all its pages.
    Continuations are tied to the file hash and need no session cache.

    A large class comes back as its header plus `outline`: the class's methods,
    each with its own `ref` and line range. Expand only the methods you need;
    follow next_ref only if you really need the whole class body. Long
    functions/methods are skeletonized (or windowed when `focus_lines` is
    provided) with `next_ref` pointing to `:0:raw` for the full body.

    Args:
        refs: Start with 1–2 search refs; add only needed evidence (hard limit 5).
        include_content: When true (default), include symbol content when it fits
            the search response budget.
        focus_lines: Optional 1-indexed lines to keep windowed context around
            when expanding long functions/methods.

    Returns:
        JSON with `results` (location, optional content, optional obsolescence
        warnings); `budget` appears only when the page was cut to fit.
    """
    _obs_start = time.monotonic()
    try:
        return _atlas_expand_impl(refs, include_content, ctx, _obs_start, focus_lines=focus_lines)
    except Exception as e:
        _finish_observed_error(
            "atlas_expand",
            _obs_start,
            e,
            extra={"refs_count": len(refs) if isinstance(refs, list) else 0},
        )
        raise


def prepare_expand_delivery(
    storage: StorageBackend,
    workspace: Path,
    refs: list[str],
    *,
    include_content: bool = True,
    budget: Optional[response_budget.ResponseBudget] = None,
    focus_lines: Optional[Sequence[int]] = None,
) -> tuple[str, response_budget.ResponseMeasurement]:
    """Mesma validação e serialização para expansões no MCP e no benchmark."""
    from codesteer_atlas.rationale import decode_references_json, deserialize_rationale_ref

    validate_expand_refs(refs)
    budget = budget or response_budget.ResponseBudget(
        "search",
        RESPONSE_BUDGET_SEARCH_MAX_CHARS,
        RESPONSE_BUDGET_SEARCH_MAX_BYTES,
        RESPONSE_BUDGET_SEARCH_MAX_TOKENS,
    )
    workspace = workspace.resolve()
    manifest = storage.get_manifest()
    items: list[dict] = []
    warnings: list[str] = []

    for ref in refs:
        decoded = decode_expand_ref(ref)
        if decoded is None:
            items.append({"ref": ref, "status": "invalid_ref"})
            warnings.append("expand_invalid_ref")
            continue
        chunk = storage.get_chunk_by_id(decoded["chunk_id"])
        if chunk is None:
            items.append(
                {
                    "ref": ref,
                    "status": "obsolete",
                    "reason": "chunk_missing",
                }
            )
            warnings.append("expand_obsolete")
            continue
        rel_path = chunk["file_path"]
        abs_path = (workspace / rel_path).resolve()
        if not abs_path.is_relative_to(workspace):
            items.append(
                {
                    "ref": ref,
                    "status": "forbidden",
                    "reason": "path_outside_workspace",
                }
            )
            warnings.append("expand_path_outside_workspace")
            continue
        try:
            source_bytes = abs_path.read_bytes()
        except OSError:
            source_bytes = None
        current_hash = hashlib.sha256(source_bytes).hexdigest() if source_bytes is not None else None
        expected = manifest.files.get(rel_path)
        legacy_mismatch = (
            decoded["file_hash"] is not None
            and (decoded["file_hash"] != current_hash
                 or (decoded["repo"] is not None and decoded["repo"] != chunk.get("repo")))
        )
        if not expected or current_hash != expected or legacy_mismatch:
            items.append(
                {
                    "ref": ref,
                    "status": "obsolete",
                    "reason": "file_changed",
                    "file_path": rel_path,
                    "lines": [chunk["start_line"], chunk["end_line"]],
                    "symbol": chunk["scope_name"],
                    "drift": build_drift_notice(
                        indexed_hash=expected or decoded["file_hash"],
                        current_hash=current_hash,
                        file_exists=source_bytes is not None,
                    ),
                }
            )
            warnings.append("expand_obsolete")
            continue

        entry: dict[str, Any] = {
            "ref": ref,
            "status": "ok",
            "file_path": rel_path,
            "lines": [chunk["start_line"], chunk["end_line"]],
            "symbol": chunk["scope_name"],
            "type": chunk["scope_type"],
            "repo": chunk.get("repo"),
        }
        if include_content:
            # Hash e conteúdo vêm dos mesmos bytes; não há segunda leitura sujeita a corrida.
            assert source_bytes is not None
            try:
                # Linhas seguem LF do parser; preserva CRLF e separadores Unicode.
                lines = source_bytes.decode("utf-8").split("\n")
                source_lines = [line + "\n" for line in lines[:-1]] + [lines[-1]]
            except UnicodeDecodeError:
                items.append({"ref": ref, "status": "unavailable", "reason": "invalid_encoding"})
                warnings.append("expand_invalid_encoding")
                continue
            start, end = chunk["start_line"], chunk["end_line"]
            if start < 1 or end < start or end > len(source_lines):
                items.append({"ref": ref, "status": "obsolete", "reason": "invalid_line_range"})
                warnings.append("expand_obsolete")
                continue
            content_lines = source_lines[start - 1:end]
            raw_content = "".join(content_lines)
            # Redige segredos antes de calcular offsets/paginação e cut_page.
            content, redacted_count = redact_secrets(raw_content, rel_path)
            if redacted_count > 0:
                entry["secrets_redacted"] = redacted_count
                warnings.append("secrets_redacted")
            offset = decoded.get("offset", 0)
            is_raw = bool(decoded.get("raw"))
            if offset > len(content) or (offset and offset == len(content)):
                items.append({"ref": ref, "status": "invalid_ref", "reason": "invalid_offset"})
                warnings.append("expand_invalid_ref")
                continue
            outline = None
            if (
                offset == 0
                and not is_raw
                and len(content) > EXPAND_OUTLINE_MIN_CHARS
                and expand_outline_enabled()
            ):
                outline = build_class_outline(chunk, storage.get_chunks_in_range(rel_path, start, end))
            if outline is not None:
                # Classe grande: cabeçalho extraído do `content` já redigido para
                # preservar offsets e evitar vazamento de bloco cruzando `header_end`.
                header_end, members = outline
                header_line_count = max(0, header_end - start + 1)
                redacted_lines = content.split("\n")
                header_parts = [line + "\n" for line in redacted_lines[:-1]] + [redacted_lines[-1]]
                header = "".join(header_parts[:header_line_count])
                header_offset = len(header)
                entry["content"] = header
                entry["content_range"] = [0, header_offset]
                entry["content_complete"] = False
                entry["outline"] = members[:EXPAND_OUTLINE_MAX_MEMBERS]
                if len(members) > EXPAND_OUTLINE_MAX_MEMBERS:
                    entry["outline_omitted"] = len(members) - EXPAND_OUTLINE_MAX_MEMBERS
                entry["next_ref"] = f'{decoded["chunk_id"]}:{expected}:{header_offset}'
                warnings.append("expand_class_outline")
            elif (
                offset == 0
                and not is_raw
                and chunk.get("scope_type") in {"function", "method"}
                and expand_skeleton_enabled()
                and len(content_lines) > EXPAND_WINDOW_MIN_LINES
            ):
                if focus_lines:
                    windowed, windows = window_around_lines(content, start, focus_lines)
                    if windows and windowed != content:
                        entry["content"] = windowed
                        entry["content_range"] = [0, len(windowed)]
                        entry["content_complete"] = False
                        entry["windowed"] = True
                        entry["windows"] = windows
                        entry["total_lines"] = len(content_lines)
                        entry["next_ref"] = f'{decoded["chunk_id"]}:{expected}:0:raw'
                        warnings.append("expand_windowed")
                    else:
                        stop = min(len(content), budget.max_chars)
                        entry["content"] = content[:stop]
                        entry["content_range"] = [0, stop]
                        entry["content_complete"] = stop == len(content)
                        if stop < len(content):
                            entry["next_ref"] = f'{decoded["chunk_id"]}:{expected}:{stop}'
                            warnings.append("expand_more_available")
                else:
                    skeleton = skeletonize_long_function(
                        content, start, str(chunk.get("scope_type") or "")
                    )
                    if skeleton != content:
                        entry["content"] = skeleton
                        entry["content_range"] = [0, len(skeleton)]
                        entry["content_complete"] = False
                        entry["skeletonized"] = True
                        entry["total_lines"] = len(content_lines)
                        entry["next_ref"] = f'{decoded["chunk_id"]}:{expected}:0:raw'
                        warnings.append("expand_skeletonized")
                    else:
                        stop = min(len(content), budget.max_chars)
                        entry["content"] = content[:stop]
                        entry["content_range"] = [0, stop]
                        entry["content_complete"] = stop == len(content)
                        if stop < len(content):
                            entry["next_ref"] = f'{decoded["chunk_id"]}:{expected}:{stop}'
                            warnings.append("expand_more_available")
            else:
                # Limita o trabalho do serializador antes da verificação final de bytes/tokens.
                stop = min(len(content), offset + budget.max_chars)
                entry["content"] = content[offset:stop]
                entry["content_range"] = [offset, stop]
                entry["content_complete"] = stop == len(content)
                if stop < len(content):
                    raw_suffix = ":raw" if is_raw else ""
                    entry["next_ref"] = f'{decoded["chunk_id"]}:{expected}:{stop}{raw_suffix}'
                    warnings.append("expand_more_available")

        refs_json = chunk.get("references_json")
        if refs_json:
            rationale_refs = []
            for raw_ref in decode_references_json(refs_json):
                rationale_ref = deserialize_rationale_ref(raw_ref)
                if rationale_ref is None:
                    continue
                if rationale_ref.kind == "annotation":
                    text_value = rationale_ref.text
                    if isinstance(text_value, str):
                        text_value, ref_redactions = redact_secrets(text_value, rel_path)
                        if ref_redactions > 0:
                            entry["secrets_redacted"] = (
                                entry.get("secrets_redacted", 0) + ref_redactions
                            )
                            warnings.append("secrets_redacted")
                    rationale_refs.append(
                        {
                            "kind": "annotation",
                            "key": rationale_ref.key,
                            "text": text_value,
                        }
                    )
                else:
                    rationale_refs.append(
                        {"kind": rationale_ref.kind, "key": rationale_ref.key}
                    )
            if rationale_refs:
                entry["rationale_refs"] = rationale_refs
        items.append(entry)

    payload: dict[str, Any] = {"results": items}
    if warnings:
        payload["warnings"] = sorted(set(warnings))

    def cut_page(payload: dict) -> bool:
        candidates = [item for item in payload["results"] if len(item.get("content", "")) > 1]
        if not candidates:
            return _search_cut_once(payload)
        item = max(candidates, key=lambda item: len(item["content"]))
        content = item["content"]
        stop = len(content) // 2
        # Prefere uma quebra de linha; linhas gigantes continuam por caracteres Unicode.
        newline = content.rfind("\n", 0, stop)
        if newline >= stop // 2:
            stop = newline + 1
        item["content"] = content[:stop]
        item["content_range"][1] = item["content_range"][0] + stop
        item["content_complete"] = False
        decoded = decode_expand_ref(item["ref"])
        assert decoded is not None
        file_hash = manifest.files[item["file_path"]]
        if item.get("skeletonized") or item.get("windowed"):
            # Offsets de esqueleto/janela não batem com o corpo integral; aponta para :0:raw.
            item["next_ref"] = f'{decoded["chunk_id"]}:{file_hash}:0:raw'
        else:
            raw_suffix = ":raw" if decoded.get("raw") else ""
            item["next_ref"] = f'{decoded["chunk_id"]}:{file_hash}:{item["content_range"][1]}{raw_suffix}'
        payload["warnings"] = sorted(set(payload.get("warnings", [])) | {"expand_more_available"})
        return True

    text, _measurement = response_budget.finalize_response(
        payload,
        budget,
        cut_once=cut_page,
        minimal_envelope=_search_minimal_envelope,
        budget_block="on_cut",
    )
    return text, _measurement


def _atlas_expand_impl(
    refs: list[str],
    include_content: bool,
    ctx: "Context | None",
    _obs_start: float,
    *,
    focus_lines: Optional[Sequence[int]] = None,
) -> str:
    _resolve_index_dir_via_roots(ctx)
    storage = StorageBackend(index_dir=INDEX_DIR_PATH)
    if not storage.exists():
        raise _index_not_found_error(storage)
    text, _measurement = prepare_expand_delivery(
        storage,
        _index_workspace_root(),
        refs,
        include_content=include_content,
        focus_lines=focus_lines,
    )
    final = json.loads(text)
    return _finish_observed(
        "atlas_expand",
        _obs_start,
        text,
        extra={
            "refs_count": len(refs),
            "include_content": include_content,
            "results_returned": len(final.get("results") or []),
            "continuations_returned": sum(bool(item.get("next_ref")) for item in final.get("results", [])),
            "content_complete_results": sum(item.get("content_complete") is True for item in final.get("results", [])),
            "warnings": final.get("warnings") or [],
        },
    )


@app.tool()
def atlas_brief(level: int = 1, ctx: "Context | None" = None) -> str:
    """
    Get a pre-computed, token-bounded briefing that orients you in an unfamiliar project.

    Call this FIRST, once, when you start working on a project you do not already know.
    It replaces the usual orientation ritual (listing directories, reading the README,
    opening several files just to get your bearings) with a single small response.

    Returns a ranked summary: `identity` (repo, language distribution, size),
    `layers` (the main directories, what role each plays, and their most important files),
    `entrypoints` (how the project is actually started), and `hubs` (the most connected
    files — the ones whose change propagates furthest). Every list is ranked and capped,
    so the response size does NOT grow with the size of the repository.

    Do NOT call this to enumerate symbols or files: by design it reports at most a handful
    of layers and a few files per layer. Use `atlas_search` (optionally with `path_prefix`)
    to find a specific implementation, and `atlas_graph` to explore connectivity.
    Do NOT call it more than once per session — the briefing only changes after
    `atlas_index` re-runs.

    Facts are derived deterministically from the index; nothing is guessed. Entries carry
    `confidence` (`declared` when read from a manifest such as pyproject/package.json,
    `inferred` when detected in code) and `warnings` reports known gaps, e.g.
    `graph_unavailable`, `no_import_edges`, `low_symbol_coverage`, `index_stale`.

    Staleness is detected by comparing the indexed git HEAD with the current one, so
    uncommitted edits are not detected (same limitation as `atlas_status`).

    Args:
        level: Detail level. `0` is a minimal orientation (identity plus directory roles);
            `1` (default) adds per-layer top files, entrypoints and hubs.

    Returns:
        JSON string with `identity`, `layers`, `entrypoints`, `hubs`, `warnings`,
        `is_stale` and `next` (suggested follow-up calls).
    """
    _obs_start = time.monotonic()
    try:
        return _atlas_brief_impl(level, ctx, _obs_start)
    except Exception as e:
        _finish_observed_error("atlas_brief", _obs_start, e, extra={"level": level})
        raise


def _atlas_brief_impl(level: int, ctx: "Context | None", _obs_start: float) -> str:
    if level not in (0, 1):
        raise ValueError("O parâmetro 'level' deve ser 0 ou 1.")

    _resolve_index_dir_via_roots(ctx)
    storage = StorageBackend(index_dir=INDEX_DIR_PATH)
    if not storage.exists():
        raise _index_not_found_error(storage)

    # Ausência de brief.json não é erro: índices de versões anteriores não o possuem, e
    # falhar aqui devolveria ao agente exatamente o ritual caro que esta tool elimina
    brief = load_brief(INDEX_DIR_PATH)
    computed_at_query_time = brief is None
    if brief is None:
        brief = build_brief_lazily(
            storage.get_manifest(), INDEX_DIR_PATH, _index_workspace_root()
        )

    try:
        brief_manifest = storage.get_manifest()
    except Exception:
        brief_manifest = None
    payload = render_brief(
        brief,
        level,
        current_git_sha=get_git_head_sha(_index_workspace_root()),
        computed_at_query_time=computed_at_query_time,
        semantic_enabled=semantic_enabled(),
        semantic_sidecar=load_semantic_sidecar(INDEX_DIR_PATH),
        semantic_ready=bool(
            brief_manifest
            and semantic_index_state(INDEX_DIR_PATH, brief_manifest)[0] == "ready"
        ),
    )

    budget = response_budget.ResponseBudget(
        "brief",
        BRIEF_LEVEL0_MAX_CHARS if level == 0 else BRIEF_LEVEL1_MAX_CHARS,
        BRIEF_LEVEL0_MAX_CHARS if level == 0 else BRIEF_LEVEL1_MAX_CHARS,
        RESPONSE_BUDGET_BRIEF0_MAX_TOKENS if level == 0 else RESPONSE_BUDGET_BRIEF1_MAX_TOKENS,
    )
    text, _measurement = response_budget.finalize_response(
        payload, budget, cut_once=brief_cut_once, minimal_envelope=brief_minimal_envelope
    )
    final = json.loads(text)
    return _finish_observed(
        "atlas_brief",
        _obs_start,
        text,
        extra={
            "level": level,
            "warnings": final.get("warnings") or [],
            "truncated": bool(final.get("truncated")),
        },
    )


@app.tool()
def atlas_status(ctx: "Context | None" = None) -> str:
    """
    Get diagnostic metadata and health status of the local vector index.

    Use this only for explicit diagnostics (e.g. the user asks about index health,
    staleness, or which repos/languages are indexed) or to decide whether `atlas_index`
    should be run. It is NOT a precondition for `atlas_search`/`atlas_brief` — call those
    directly; they raise an actionable error themselves if the index is missing.
    Never indexes anything itself.

    Returns:
        JSON string with `index_exists`, `total_chunks`, `repos_indexed`,
        `languages_indexed`, `embedding_model`, `embedding_backend`, `storage_backend`,
        `index_path`, `index_resolution` (how the index directory was resolved:
        "cli-arg" | "env" | "discovery" | "editor-project-dir" | "roots" |
        "roots-fallback" | "editor-project-dir-fallback" | "cwd-fallback" — useful to
        diagnose client misconfiguration when `index_exists` is unexpectedly false),
        `last_indexed_at`,
        `git_head_sha`, `is_stale` (true when the indexed git HEAD differs from the
        workspace's current HEAD), and `reindexing` (true when another process
        currently holds the reindex lock for this index).

        Also `resolution_coverage`: which languages had their imports resolved and
        how. Either `{scip: [...], treesitter: [...], none: [...], files_unresolved: N}`
        — each language in exactly one tier, `none` meaning "indexed and searchable,
        but mute about how it connects" — or `{status: "unknown", reason:
        "index_version_below_2_2_0"}` for an index built before 2.2.0. Never trust an
        absent tier as "nothing to resolve".

        And `watch`: whether this server is watching the workspace for changes —
        "active" (watching; edits trigger an incremental reindex after a debounce),
        "disabled" (ATLAS_WATCH not set — the default), "unavailable" (ATLAS_WATCH
        set but the optional `watchdog` dependency is not installed) or "failed"
        (the observer could not start; see stderr). Only "active" means the index
        keeps itself current while the server runs.
    """
    _resolve_index_dir_via_roots(ctx)
    data = get_status_data(ctx)
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


@app.tool()
def atlas_index(
    workspace: Optional[str] = None,
    paths: Optional[list[str]] = None,
    full: bool = False,
    dry_run: bool = False,
    allow_scip_downgrade: bool = False,
    ctx: "Context | None" = None,
) -> str:
    """
    Index (or re-index) source code and documents into the local search index.

    Use to build the index the first time, or to refresh it after `atlas_status`
    reports `is_stale: true` or large changes.

    IMPORTANT: unless the user already said what to index, call with dry_run=true
    first, show the candidate folders, and ASK whether to index everything or
    specific folders. Then call again with the chosen 'paths' (or none for the
    whole workspace).

    Incremental by default: unchanged files (by content hash) are skipped, so
    re-runs are fast. full=true forces a complete rebuild.

    full=true or empty/omitted 'paths' (whole-workspace) run asynchronously in a
    background subprocess and return immediately — poll `atlas_status`
    (`reindexing: true` while running). A non-empty 'paths' with full=false runs
    synchronously and returns stats directly.

    Args:
        workspace: Absolute path to index. Defaults to the parent of the resolved
            index, else the current directory. Must exist and be a directory.
        paths: Optional subfolders (relative to 'workspace') to index, e.g.
            ["src", "docs"]. Omitted = whole workspace. No path traversal outside it.
        full: Force full re-index ignoring cached hashes. Defaults to false.
        dry_run: When true, indexes nothing; returns top-level candidate folders
            with eligible-file counts so you can present them before deciding.
            Defaults to false.

    Returns:
        dry_run=true: JSON with `workspace`, `candidates` ({path, eligible_files}),
        `total_eligible_files`.
        async (full=true or empty 'paths'): JSON with `workspace`, `indexed_paths`,
        `status` ("started"|"skipped"|"error"), `log_path`, optional
        `pid`/`reason`/`error`, and `message`.
        sync ('paths' set, full=false): JSON with `workspace`, `indexed_paths`,
        `files_processed`, `files_skipped_unchanged`, `files_removed`,
        `chunks_persisted`, `duration_s`, `git_head_sha`, `scip_status`
        ("disabled" unless ATLAS_SCIP is set; also "toolchain_missing"|"timeout"|
        "parse_failed"|"ok") with `scip_edges`, and optional
        `skipped_reason`/`message` if another process holds the reindex lock.
    """
    # Resolve o índice via MCP roots quando a resolução de startup caiu em fallback,
    # antes de derivar o workspace do pai do índice [R].
    _resolve_index_dir_via_roots(ctx)

    # Resolve o workspace: parâmetro -> pai do índice resolvido -> CWD
    if workspace:
        workspace_path = Path(workspace).resolve()
    else:
        workspace_path = _index_workspace_root().resolve()
        if not workspace_path.exists():
            workspace_path = Path.cwd().resolve()

    if not workspace_path.exists() or not workspace_path.is_dir():
        raise ValueError(f"O diretório do workspace '{workspace_path}' não existe.")

    # Validação anti-traversal dos paths informados
    if paths:
        for raw_path in paths:
            candidate = Path(raw_path)
            resolved = candidate if candidate.is_absolute() else workspace_path / candidate
            resolved = resolved.resolve()
            if not resolved.is_relative_to(workspace_path):
                raise ValueError(
                    f"O path '{raw_path}' está fora do workspace '{workspace_path}' "
                    "(path traversal não é permitido)."
                )

    if dry_run:
        candidates = []
        total_eligible = 0
        atlas_spec = load_atlasignore_spec(workspace_path)

        try:
            top_level_entries = sorted(workspace_path.iterdir())
        except Exception as e:
            raise ValueError(
                f"Não foi possível listar o workspace '{workspace_path}': {e}"
            ) from e

        for entry in top_level_entries:
            if should_ignore(entry, workspace_path, atlas_spec):
                continue

            if entry.is_dir():
                eligible_count = 0
                for root, dirs, files in os.walk(entry):
                    root_path = Path(root)
                    dirs[:] = [
                        d
                        for d in dirs
                        if not should_ignore(root_path / d, workspace_path, atlas_spec)
                    ]
                    for f in files:
                        f_path = root_path / f
                        if should_ignore(f_path, workspace_path, atlas_spec):
                            continue
                        if f_path.suffix.lower() in SUPPORTED_EXTENSIONS:
                            eligible_count += 1

                if eligible_count > 0:
                    rel = PurePath(entry.relative_to(workspace_path)).as_posix()
                    candidates.append({"path": rel, "eligible_files": eligible_count})
                    total_eligible += eligible_count
            elif entry.is_file():
                if entry.suffix.lower() in SUPPORTED_EXTENSIONS:
                    rel = PurePath(entry.relative_to(workspace_path)).as_posix()
                    candidates.append({"path": rel, "eligible_files": 1})
                    total_eligible += 1

        response = {
            "workspace": str(workspace_path),
            "candidates": candidates,
            "total_eligible_files": total_eligible,
        }
        recommended_mode, recommended_paths, message = _recommend_dry_run_paths(
            candidates, total_eligible
        )
        response["recommended_mode"] = recommended_mode
        if recommended_paths:
            response["recommended_paths"] = recommended_paths
        response["message"] = message
        return json.dumps(response, separators=(",", ":"), ensure_ascii=False)

    print(
        f"[atlas_index] Indexando workspace='{workspace_path}' "
        f"paths={paths or 'all'} full={full}",
        file=sys.stderr,
    )

    if full or not paths:
        spawn_kwargs = {"allow_scip_downgrade": True} if allow_scip_downgrade else {}
        result = _spawn_index_subprocess(workspace_path, paths, full, **spawn_kwargs)

        response = {
            "workspace": str(workspace_path),
            "indexed_paths": list(paths) if paths else "all",
            "status": result["status"],
            "log_path": result["log_path"],
        }
        if result["status"] == "started":
            response["pid"] = result["pid"]
            response["message"] = (
                "Reindexação iniciada em background (pid="
                f"{result['pid']}). Consulte atlas_status para acompanhar o progresso "
                "(reindexing: true enquanto estiver em andamento)."
            )
        elif result["status"] == "skipped":
            response["reason"] = result["reason"]
            response["message"] = (
                "Outro processo já está reindexando este índice. "
                "Consulte atlas_status para acompanhar o progresso."
            )
        else:
            response["error"] = result["error"]
            response["message"] = "Falha ao iniciar a reindexação em background."

        return json.dumps(response, separators=(",", ":"), ensure_ascii=False)

    index_kwargs = {"allow_scip_downgrade": True} if allow_scip_downgrade else {}
    stats = index_workspace(
        workspace_path,
        INDEX_DIR_PATH,
        paths=paths,
        full=full,
        ctx=ctx,
        **index_kwargs,
    )

    response = {
        "workspace": str(workspace_path),
        "indexed_paths": list(paths) if paths else "all",
        "files_processed": stats.files_processed,
        "files_failed": stats.files_failed,
        "files_scanned": stats.files_scanned,
        "files_eligible": stats.files_eligible,
        "files_skipped_unchanged": stats.files_skipped_unchanged,
        "files_removed": stats.files_removed,
        "chunks_persisted": stats.chunks_persisted,
        "chunks_generated": stats.chunks_generated,
        "duration_s": stats.duration_s,
        "git_head_sha": stats.git_head_sha,
        "phase_durations_s": stats.phase_durations_s,
        "graph_strategy": stats.graph_strategy,
        "graph_nodes": stats.graph_nodes,
        "graph_edges": stats.graph_edges,
        "graph_bytes": stats.graph_bytes,
        "graph_html_bytes": stats.graph_html_bytes,
        # Princípio VI: a fase SCIP degrada (toolchain_missing/timeout/parse_failed)
        # sem interromper a indexação — omiti-la aqui seria degradação silenciosa.
        "scip_status": stats.scip_status,
        "scip_edges": stats.scip_edges,
        **(
            {"scip_guard_status": stats.scip_guard_status}
            if getattr(stats, "scip_guard_status", None)
            else {}
        ),
        **(
            {"scip_guard_message": stats.scip_guard_message}
            if getattr(stats, "scip_guard_message", None)
            else {}
        ),
        # Princípio VI: a fase histórica degrada (unavailable/partial/empty) sem
        # interromper a indexação estrutural
        "git_history_status": stats.git_history_status,
        "git_history_commits": stats.git_history_commits,
        "git_history_touches": stats.git_history_touches,
        "brief_status": stats.brief_status,
        "brief_bytes": stats.brief_bytes,
        "brief_layers": stats.brief_layers,
        "brief_entrypoints": stats.brief_entrypoints,
        "semantic_status": stats.semantic_status,
        "semantic_generated": stats.semantic_generated,
        "semantic_reused": stats.semantic_reused,
        "semantic_file_generated": stats.semantic_file_generated,
        "semantic_file_reused": stats.semantic_file_reused,
        "semantic_layer_generated": stats.semantic_layer_generated,
        "semantic_layer_reused": stats.semantic_layer_reused,
        "semantic_origin": stats.semantic_origin,
        "semantic_egress": stats.semantic_egress,
        "semantic_origins": getattr(stats, "semantic_origins", []),
        "semantic_egresses": getattr(stats, "semantic_egresses", []),
    }
    if stats.files_failed:
        response["warning"] = (
            f"{stats.files_failed} arquivo(s) falharam no chunking e ficaram fora do "
            "índice; a busca sobre eles retornará vazio. Consulte "
            f"{INDEX_DIR_PATH / 'background_reindex.log'} ou o stderr para os erros."
        )
    if stats.skipped_reason:
        response["skipped_reason"] = stats.skipped_reason
        response["message"] = (
            "Outro processo já está reindexando este índice; esta chamada não "
            "alterou o índice. Consulte atlas_status para acompanhar o progresso."
        )

    return json.dumps(response, separators=(",", ":"), ensure_ascii=False)


# --- MCP Resources ---


@app.resource("atlas://status")
def get_status_resource() -> str:
    """
    Read-only alias of the index status, exposed as an MCP resource.
    """
    data = get_status_data()
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


def _trim_background_reindex_log(log_path: Path) -> None:
    """Recorta o tail de `background_reindex.log` se passar do teto.

    O corte é em bytes; o prefixo até o primeiro ``\\n`` do tail é
    descartado para não deixar um codepoint UTF-8 partido no início.
    ``OSError`` é engolido — o spawn não depende do recorte.
    """
    try:
        if not log_path.is_file():
            return
        size = log_path.stat().st_size
        if size <= BACKGROUND_REINDEX_LOG_MAX_BYTES:
            return
        with open(log_path, "rb") as handle:
            handle.seek(-BACKGROUND_REINDEX_LOG_MAX_BYTES, os.SEEK_END)
            data = handle.read()
        newline = data.find(b"\n")
        if newline != -1:
            data = data[newline + 1 :]
        log_path.write_bytes(data)
    except OSError:
        return


def _spawn_index_subprocess(
    workspace_path: Path,
    paths: Optional[list[str]],
    full: bool,
    *,
    allow_scip_downgrade: bool = False,
) -> dict:
    """
    Inicia uma indexação em subprocesso separado (`codesteer_atlas.indexer` CLI),
    generalizando o padrão de `_spawn_background_reindex` para aceitar
    `paths`/`full` (DECISAO-002, DECISAO-004).

    Faz pre-check de `is_reindex_locked` para evitar iniciar um subprocesso que
    apenas seria pulado por `index_workspace` ao adquirir o lock.

    Retorna `{"status": "started", "pid": int, "log_path": str}`,
    `{"status": "skipped", "reason": "reindex_in_progress", "log_path": str}` ou
    `{"status": "error", "error": str, "log_path": str}`. Nunca propaga exceções.
    """
    log_path = INDEX_DIR_PATH / "background_reindex.log"

    if is_reindex_locked(INDEX_DIR_PATH):
        return {
            "status": "skipped",
            "reason": "reindex_in_progress",
            "log_path": str(log_path),
        }

    _trim_background_reindex_log(log_path)

    cmd = [
        sys.executable,
        "-m",
        "codesteer_atlas.indexer",
        "--workspace",
        str(workspace_path),
        "--index-dir",
        str(INDEX_DIR_PATH),
    ]
    if full:
        cmd.append("--full")
    if allow_scip_downgrade:
        cmd.append("--allow-scip-downgrade")
    for p in paths or []:
        cmd.extend(["--paths", p])

    # No Windows, evita que o subprocesso abra/pisque uma janela de console.
    # O atributo só existe no Windows, mas a expressão condicional só avalia esse
    # ramo quando os.name == "nt" — daí o ignore.
    creationflags = (
        subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0  # type: ignore[attr-defined]
    )

    try:
        # `newline=""` desativa a tradução de newline do modo texto: no Windows o
        # default converteria '\n' em '\r\n' no header, divergindo do output do
        # subprocesso (que escreve '\n' cru no mesmo fd). Mantém LF uniforme em
        # mac/linux/windows.
        with open(log_path, "a", encoding="utf-8", newline="") as log_file:
            # Cabeçalho com data/hora local (com timezone) marcando o início de
            # cada run; `flush` garante que ele anteceda o output do subprocesso.
            timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
            mode = "full" if full else "incremental"
            scope = ", ".join(paths) if paths else "all"
            log_file.write(
                f"\n[{timestamp}] === Reindex iniciado "
                f"(workspace={workspace_path}, modo={mode}, paths={scope}) ===\n"
            )
            log_file.flush()
            process = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=log_file,
                cwd=str(workspace_path),
                creationflags=creationflags,
            )
    except Exception as e:
        return {"status": "error", "error": str(e), "log_path": str(log_path)}

    return {"status": "started", "pid": process.pid, "log_path": str(log_path)}


def _index_needs_full_conversion() -> bool:
    """Índice anterior a 2.3.0 só converte com full integral, sem paths."""
    try:
        manifest = StorageBackend(index_dir=INDEX_DIR_PATH).get_manifest()
    except Exception:
        return False
    return _version_tuple(manifest.index_version) < _version_tuple(CURRENT_INDEX_VERSION)


def _spawn_background_reindex() -> None:
    """
    Dispara uma reindexação incremental (full=False) em um processo separado no
    startup do MCP, para manter o índice atualizado sem bloquear `app.run()`.

    Roda como subprocesso (em vez de thread) porque, em workspaces grandes,
    operações nativas do reindex (LanceDB/tantivy `create_fts_index`,
    fastembed/onnxruntime) podem reter o GIL por longos períodos. Se isso
    acontecesse em uma thread do mesmo processo, o event loop asyncio do
    FastMCP ficaria sem CPU e o servidor MCP pararia de responder a qualquer
    chamada até o reindex terminar. Em processo separado, o reindex não
    compete pelo GIL com o servidor. Nunca propaga exceções [5].
    """
    storage = StorageBackend(index_dir=INDEX_DIR_PATH)

    if not storage.exists():
        print(
            f"[atlas] Nenhum índice existente em {storage.index_dir.resolve()}; "
            "pulando reindex automático no startup.",
            file=sys.stderr,
        )
        return

    workspace_path = _index_workspace_root()
    if not workspace_path.exists():
        print(
            f"[atlas] Workspace '{workspace_path}' não encontrado; "
            "pulando reindex automático.",
            file=sys.stderr,
        )
        return

    needs_full = _index_needs_full_conversion()
    if not needs_full:
        if should_skip_background_reindex(INDEX_DIR_PATH, BACKGROUND_REINDEX_MIN_INTERVAL_S):
            print(
                "[atlas] Reindex automático pulado — disparo recente por outra sessão.",
                file=sys.stderr,
            )
            return
        try:
            manifest = storage.get_manifest()
            indexed_at = datetime.fromisoformat(manifest.last_indexed_at)
            if indexed_at.tzinfo is None:
                indexed_at = indexed_at.replace(tzinfo=timezone.utc)
            age_s = (datetime.now(timezone.utc) - indexed_at).total_seconds()
            current_git_sha = get_git_head_sha(workspace_path)
            if (
                age_s < BACKGROUND_REINDEX_MIN_INTERVAL_S
                and manifest.git_head_sha is not None
                and current_git_sha is not None
                and manifest.git_head_sha == current_git_sha
            ):
                print(
                    "[atlas] Reindex automático pulado — índice recente e HEAD do Git inalterado.",
                    file=sys.stderr,
                )
                return
        except Exception:
            # Falha em heurística de debounce nunca deve impedir o fallback seguro:
            # se não conseguirmos ler o manifest/timestamp, seguimos com o spawn normal.
            pass

    log_path = INDEX_DIR_PATH / "background_reindex.log"
    if needs_full:
        print(
            "[atlas] Índice legado não aceita atualização incremental; "
            "reindex automático será integral (--full).",
            file=sys.stderr,
        )
    print(
        f"[atlas] Reindex automático em background iniciado em processo separado "
        f"(workspace={workspace_path}, log={log_path})...",
        file=sys.stderr,
    )

    result = _spawn_index_subprocess(workspace_path, paths=None, full=needs_full)

    if result["status"] == "started":
        record_background_reindex(INDEX_DIR_PATH)
    elif result["status"] == "error":
        print(
            f"[atlas] Erro ao iniciar reindex automático em background: {result['error']}",
            file=sys.stderr,
        )
    elif result["status"] == "skipped":
        print(
            "[atlas] Reindex automático pulado — outro processo já está "
            "reindexando este índice.",
            file=sys.stderr,
        )


def _watch_spawn_reindex(workspace_path: Path) -> None:
    """
    Callback do watcher: só delega ao subprocesso (DECISÃO-004).

    @MindWhy: nunca chama `index_workspace` — indexar na thread do servidor é o
    bug documentado em `_spawn_background_reindex` (o GIL retido pelas libs
    nativas deixaria o event loop do FastMCP sem CPU).
    """
    full = _index_needs_full_conversion()
    if full:
        print(
            "[atlas] Watcher: índice legado; reindexação integral (--full).",
            file=sys.stderr,
        )
    result = _spawn_index_subprocess(workspace_path, paths=None, full=full)
    if result["status"] == "error":
        print(
            f"[atlas] Watcher: erro ao iniciar a reindexação: {result['error']}",
            file=sys.stderr,
        )


def _start_watcher() -> None:
    """Ativa o watcher de workspace (§3.1) e registra o estado para `atlas_status`."""
    global WATCH_STATE
    workspace_path = _index_workspace_root()
    # @MindWhy: o index dir resolvido vai junto — com --index-dir/ATLAS_INDEX_DIR
    # o diretório do índice não se chama `.code-index` e `IGNORE_DIRS` não o cobre.
    WATCH_STATE = start_watcher_if_enabled(
        workspace_path,
        lambda: _watch_spawn_reindex(workspace_path),
        index_dir=INDEX_DIR_PATH,
    )


def main():
    # Faz o parsing de --index-dir ANTES de app.run() (DECISAO-002).
    # FastMCP/stdio não usa argv adicional, então é seguro interceptar aqui.
    parser = argparse.ArgumentParser(
        prog="atlas-serve", description="CodeSteer Atlas MCP server (stdio)"
    )
    parser.add_argument(
        "--index-dir",
        default=None,
        help="Caminho absoluto ou relativo para o diretório do índice (.code-index).",
    )
    args, _unknown = parser.parse_known_args()

    global INDEX_DIR_PATH
    INDEX_DIR_PATH = resolve_index_dir(cli_arg=args.index_dir)

    # Restaura o stdout original no sys.stdout imediatamente antes do FastMCP rodar
    # O FastMCP capturará a stream stdout limpa para estabelecer o protocolo stdio JSON-RPC
    sys.stdout = original_stdout

    # Registra a sessão ativa apenas em runtime (nunca no import do módulo).
    register_session(INDEX_DIR_PATH)
    atexit.register(unregister_session, INDEX_DIR_PATH)
    try:
        # Dispara reindex incremental em background (processo separado), sem bloquear
        # o startup do MCP nem competir pelo GIL com o event loop [GA-XX]
        _spawn_background_reindex()

        # Watcher de workspace (§3.1): no-op sem ATLAS_WATCH=1
        _start_watcher()

        # Roda o servidor MCP stdio de forma síncrona
        app.run()
    finally:
        unregister_session(INDEX_DIR_PATH)


if __name__ == "__main__":
    main()
