"""
Watcher de workspace (§3.1) — observa alterações e agenda a reindexação.

@MindContext: fecha a janela em que o índice fica velho enquanto o servidor MCP
está no ar; o startup já cobre `git pull` com o servidor desligado.
@MindDecision: DECISÃO-004 (Opção A) — thread daemon do `watchdog` que apenas
observa e agenda; o trabalho pesado sai para o subprocesso injetado. Indexar
in-process reintroduziria o bug já diagnosticado em `_spawn_background_reindex`
(LanceDB/tantivy e fastembed/onnxruntime retêm o GIL e o servidor para de
responder).
@MindWhy: o `import watchdog` mora dentro de `start_watcher_if_enabled`
(Princípio V) e o spawner é injetado — este módulo não importa `server.py` e não
tem acesso a nenhum caminho de indexação.
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Callable, Mapping, Optional

from codesteer_atlas.config import (
    PENDING_FILES_STATUS_LIMIT,
    WATCH_DEBOUNCE_S,
    WATCH_ENV_FLAG,
)
from codesteer_atlas.indexer import load_atlasignore_spec, should_ignore

# Estados declarados do watcher (Princípio VI): `atlas_status` sempre diz por que
# o watcher não está observando, em vez de silenciar.
WATCH_DISABLED = "disabled"
WATCH_ACTIVE = "active"
WATCH_UNAVAILABLE = "unavailable"
WATCH_FAILED = "failed"

# Registro leve dos triggers ativos indexado por `index_dir` resolvido, para que
# `atlas_status` consulte `pending_files` sem quebrar o retorno str da ativação.
_ACTIVE_TRIGGERS_LOCK = threading.Lock()
_ACTIVE_TRIGGERS: dict[str, "DebouncedReindexTrigger"] = {}


def _registry_key(index_dir: Path) -> str:
    return str(Path(index_dir).resolve())


def get_active_pending_files(
    index_dir: Path, limit: Optional[int] = PENDING_FILES_STATUS_LIMIT
) -> list[str]:
    """Devolve os arquivos pendentes do watcher ativo associado a `index_dir`."""
    with _ACTIVE_TRIGGERS_LOCK:
        trigger = _ACTIVE_TRIGGERS.get(_registry_key(index_dir))
    if trigger is None:
        return []
    return trigger.pending_files(limit=limit)


def clear_active_watcher(index_dir: Path) -> None:
    """Remove e cancela o trigger ativo registrado para `index_dir`."""
    with _ACTIVE_TRIGGERS_LOCK:
        trigger = _ACTIVE_TRIGGERS.pop(_registry_key(index_dir), None)
    if trigger is not None:
        trigger.cancel()


def event_paths(event: object) -> list[Path]:
    """
    Caminhos afetados por um evento do `watchdog` (`src_path` e, em `moved`,
    `dest_path`). Tipado como `object` de propósito: o tipo real vive na
    dependência opcional, que pode não estar instalada.
    """
    paths = []
    for attr in ("src_path", "dest_path"):
        raw = getattr(event, attr, None)
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        if isinstance(raw, str) and raw:
            paths.append(Path(raw))
    return paths


class DebouncedReindexTrigger:
    """
    Filtra eventos e coalesce a rajada em um único disparo do spawner.

    @MindSpec: Input: `notify(path)` por evento | Output: no máximo um
    `spawn()` por janela de `debounce_s` | Error: exceção do spawner é logada em
    stderr e nunca sobe para a thread do observer.
    @MindWhy: o filtro reusa `should_ignore` + `load_atlasignore_spec`, as mesmas
    funções da varredura, e adiciona o `index_dir` EFETIVAMENTE resolvido. Só o
    nome literal `.code-index` de `IGNORE_DIRS` não basta: `--index-dir` /
    `ATLAS_INDEX_DIR` (DECISÃO-002) renomeiam o diretório, e as escritas da
    própria indexação voltariam como eventos → loop de reindexação infinito.
    """

    def __init__(
        self,
        workspace_path: Path,
        spawn: Callable[[], object],
        debounce_s: float = WATCH_DEBOUNCE_S,
        timer_factory: Callable[[float, Callable[[], None]], threading.Timer] = threading.Timer,
        index_dir: Optional[Path] = None,
    ) -> None:
        self.workspace_path = Path(workspace_path)
        self._spawn = spawn
        self._debounce_s = debounce_s
        self._timer_factory = timer_factory
        self._atlas_spec = load_atlasignore_spec(self.workspace_path)
        self._index_dir = Path(index_dir).resolve() if index_dir is not None else None
        self._lock = threading.Lock()
        self._timer: Optional[threading.Timer] = None
        self._pending_files: set[str] = set()

    def _relative_posix(self, path: Path) -> Optional[str]:
        try:
            rel = path.relative_to(self.workspace_path)
        except ValueError:
            return None
        return rel.as_posix()

    def pending_files(self, limit: Optional[int] = None) -> list[str]:
        """Retorna lista ordenada dos caminhos relativos pendentes desde o último disparo."""
        with self._lock:
            items = sorted(self._pending_files)
        if limit is not None:
            return items[: max(0, limit)]
        return items

    def has_pending_changes(self) -> bool:
        """True quando há ao menos um arquivo aceito aguardando reindexação."""
        with self._lock:
            return bool(self._pending_files)

    def clear_pending(self) -> list[str]:
        """Limpa o conjunto de pendentes e devolve o snapshot ordenado."""
        with self._lock:
            snapshot = sorted(self._pending_files)
            self._pending_files.clear()
        return snapshot

    def accepts(self, path: Path) -> bool:
        """True quando o caminho é relevante para a indexação."""
        try:
            path.relative_to(self.workspace_path)
        except ValueError:
            return False
        if self._is_inside_index_dir(path):
            return False
        return not should_ignore(path, self.workspace_path, self._atlas_spec)

    def _is_inside_index_dir(self, path: Path) -> bool:
        """
        True quando o caminho pertence ao índice resolvido, qualquer que seja o
        nome do diretório. Ambos os lados são resolvidos para que symlinks no
        caminho (ex.: /tmp → /private/tmp) não escapem da comparação.
        """
        if self._index_dir is None:
            return False
        try:
            Path(path).resolve().relative_to(self._index_dir)
        except (ValueError, OSError):
            return False
        return True

    def notify(self, path: Path) -> bool:
        """
        Registra um evento. Retorna True quando ele agendou um disparo novo.

        @MindWhy: a janela NÃO é reiniciada a cada evento — um build rodando
        adiaria a reindexação indefinidamente. O primeiro evento agenda; os
        seguintes são absorvidos pelo disparo já pendente.
        """
        if not self.accepts(path):
            return False

        rel_path = self._relative_posix(path)
        with self._lock:
            if rel_path is not None:
                self._pending_files.add(rel_path)
            if self._timer is not None:
                return False
            timer = self._timer_factory(self._debounce_s, self._fire)
            self._timer = timer

        timer.daemon = True
        timer.start()
        return True

    def _fire(self) -> None:
        with self._lock:
            snapshot = sorted(self._pending_files)
            self._pending_files.clear()
            self._timer = None
        try:
            self._spawn()
        except Exception as e:
            # Preserva os caminhos pendentes se o spawn falhar, evitando perda de staleness.
            if snapshot:
                with self._lock:
                    self._pending_files.update(snapshot)
            print(f"[atlas] Watcher: falha ao disparar a reindexação: {e}", file=sys.stderr)

    def cancel(self) -> None:
        """Cancela um disparo pendente (usado no encerramento e nos testes)."""
        with self._lock:
            timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()


def start_watcher_if_enabled(
    workspace_path: Path,
    spawn: Callable[[], object],
    env: Optional[Mapping[str, str]] = None,
    debounce_s: float = WATCH_DEBOUNCE_S,
    index_dir: Optional[Path] = None,
) -> str:
    """
    Ativa o watcher atrás de `ATLAS_WATCH` e devolve o estado para `atlas_status`.

    @MindSpec: Output: "disabled" | "unavailable" | "failed" | "active" | Error:
    nenhum — falha de ativação vira estado e log em stderr; o servidor sobe.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    if environ.get(WATCH_ENV_FLAG) != "1":
        return WATCH_DISABLED

    try:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer
    except ImportError as e:
        print(
            f"[atlas] Watcher indisponível: watchdog não instalado ({e}). "
            "Instale o extra opcional 'watch' para habilitar a reindexação automática.",
            file=sys.stderr,
        )
        return WATCH_UNAVAILABLE

    trigger = DebouncedReindexTrigger(
        workspace_path, spawn, debounce_s=debounce_s, index_dir=index_dir
    )

    class _TriggerHandler(FileSystemEventHandler):  # type: ignore[misc, valid-type]
        def on_any_event(self, event: object) -> None:
            for path in event_paths(event):
                trigger.notify(path)

    try:
        observer = Observer()
        observer.daemon = True
        observer.schedule(_TriggerHandler(), str(workspace_path), recursive=True)
        observer.start()
    except Exception as e:
        trigger.cancel()
        print(
            f"[atlas] Watcher não pôde observar '{workspace_path}': {e}. "
            "O índice segue sendo atualizado no startup e por atlas_index.",
            file=sys.stderr,
        )
        return WATCH_FAILED

    if index_dir is not None:
        with _ACTIVE_TRIGGERS_LOCK:
            _ACTIVE_TRIGGERS[_registry_key(index_dir)] = trigger

    print(
        f"[atlas] Watcher ativo em '{workspace_path}' "
        f"(debounce={debounce_s}s; reindexação incremental em subprocesso).",
        file=sys.stderr,
    )
    return WATCH_ACTIVE
