"""
Cache leve por mtime, registro multi-sessão e detecção rápida de working tree sujo.

Multiplataforma (usa `filelock` em vez de `fcntl` e `OpenProcess` no Windows) e
com degradação transparente em erros de I/O, lock ou ausência de Git.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Optional

from filelock import FileLock, Timeout

from codesteer_atlas.config import (
    GIT_DIRTY_TIMEOUT_S,
    PENDING_FILES_STATUS_LIMIT,
    REINDEX_LAST_TIMESTAMP_FILENAME,
    SESSION_STALE_TTL_S,
    SESSIONS_LOCK_FILENAME,
    SESSIONS_REGISTRY_FILENAME,
)

_SESSIONS_LOCK_TIMEOUT_S = 0.2
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class MtimeJsonCache:
    """
    Cache thread-safe em memória para arquivos JSON locais, invalidado por
    `(caminho resolvido, st_mtime_ns, st_size)`. Devolve cópia rasa do `dict`
    para evitar que mutações de topo corrompam o estado em cache.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[int, int, dict[str, Any]]] = {}

    def load_json(self, path: Path) -> Optional[dict[str, Any]]:
        """Lê e mantém em cache um objeto JSON; devolve `None` se ausente/inválido."""
        key = str(Path(path).resolve())
        try:
            stat = Path(path).stat()
        except OSError:
            with self._lock:
                self._entries.pop(key, None)
            return None

        signature = (stat.st_mtime_ns, stat.st_size)
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None and cached[0] == signature[0] and cached[1] == signature[1]:
                return dict(cached[2])

        try:
            with open(path, "r", encoding="utf-8") as handle:
                parsed = json.load(handle)
        except Exception:
            with self._lock:
                self._entries.pop(key, None)
            return None

        if not isinstance(parsed, dict):
            with self._lock:
                self._entries.pop(key, None)
            return None

        with self._lock:
            self._entries[key] = (signature[0], signature[1], parsed)
        return dict(parsed)

    def invalidate(self, path: Optional[Path] = None) -> None:
        """Invalida uma entrada específica ou limpa todo o cache."""
        with self._lock:
            if path is None:
                self._entries.clear()
            else:
                self._entries.pop(str(Path(path).resolve()), None)


def is_pid_alive(pid: int) -> bool:
    """
    Verifica de forma multiplataforma se `pid` ainda está em execução.
    No Windows usa `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` — nunca
    `os.kill(pid, 0)`, que envia sinal de terminação na plataforma.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False

    if sys.platform == "win32":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            # Tipos ctypes portáveis evitam ImportError de wintypes fora do Windows e mantêm HANDLE 64-bit.
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int

            handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_uint32()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                # STILL_ACTIVE (259) distingue processo vivo de handle pendente de pai.
                return int(exit_code.value) == 259
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _atomic_write_text(path: Path, text: str) -> None:
    """Escrita atômica via arquivo temporário no mesmo diretório + `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(text)
            handle.flush()
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise


def _read_sessions_raw(registry_path: Path) -> dict[str, float]:
    try:
        with open(registry_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:
        return {}
    raw_sessions = data.get("sessions") if isinstance(data, dict) else None
    if not isinstance(raw_sessions, dict):
        return {}
    sessions: dict[str, float] = {}
    for pid_key, ts_val in raw_sessions.items():
        try:
            sessions[str(int(pid_key))] = float(ts_val)
        except (TypeError, ValueError):
            continue
    return sessions


def _prune_sessions(
    sessions: dict[str, float], *, now: float, ttl_s: float
) -> dict[str, float]:
    alive: dict[str, float] = {}
    for pid_key, ts_val in sessions.items():
        try:
            pid = int(pid_key)
        except ValueError:
            continue
        if (now - ts_val) > ttl_s:
            continue
        if not is_pid_alive(pid):
            continue
        alive[str(pid)] = ts_val
    return alive


def _write_sessions(registry_path: Path, sessions: dict[str, float]) -> None:
    payload = json.dumps({"sessions": sessions}, separators=(",", ":"), sort_keys=True)
    _atomic_write_text(registry_path, payload)


def register_session(
    index_dir: Path,
    pid: Optional[int] = None,
    *,
    ttl_s: float = SESSION_STALE_TTL_S,
) -> int:
    """Registra `pid` (default: processo atual) em `.sessions.json` e retorna o total ativo."""
    target_pid = os.getpid() if pid is None else int(pid)
    index_path = Path(index_dir)
    try:
        index_path.mkdir(parents=True, exist_ok=True)
    except OSError:
        return 0

    lock = FileLock(str(index_path / SESSIONS_LOCK_FILENAME), timeout=_SESSIONS_LOCK_TIMEOUT_S)
    registry_path = index_path / SESSIONS_REGISTRY_FILENAME
    now = time.time()
    try:
        with lock:
            sessions = _prune_sessions(_read_sessions_raw(registry_path), now=now, ttl_s=ttl_s)
            sessions[str(target_pid)] = now
            _write_sessions(registry_path, sessions)
            return len(sessions)
    except (Timeout, OSError) as e:
        print(f"[atlas] Registro de sessão indisponível: {e}", file=sys.stderr)
        return 0


def unregister_session(
    index_dir: Path,
    pid: Optional[int] = None,
    *,
    ttl_s: float = SESSION_STALE_TTL_S,
) -> int:
    """Remove `pid` (default: processo atual) de `.sessions.json` e retorna o total ativo."""
    target_pid = os.getpid() if pid is None else int(pid)
    index_path = Path(index_dir)
    if not index_path.exists():
        return 0

    lock = FileLock(str(index_path / SESSIONS_LOCK_FILENAME), timeout=_SESSIONS_LOCK_TIMEOUT_S)
    registry_path = index_path / SESSIONS_REGISTRY_FILENAME
    now = time.time()
    try:
        with lock:
            sessions = _prune_sessions(_read_sessions_raw(registry_path), now=now, ttl_s=ttl_s)
            sessions.pop(str(target_pid), None)
            _write_sessions(registry_path, sessions)
            return len(sessions)
    except (Timeout, OSError) as e:
        print(f"[atlas] Desregistro de sessão indisponível: {e}", file=sys.stderr)
        return 0


def count_active_sessions(
    index_dir: Path, *, ttl_s: float = SESSION_STALE_TTL_S
) -> int:
    """Conta sessões vivas em `.sessions.json`, podando entradas mortas/expiradas."""
    index_path = Path(index_dir)
    if not index_path.exists():
        return 0

    lock = FileLock(str(index_path / SESSIONS_LOCK_FILENAME), timeout=_SESSIONS_LOCK_TIMEOUT_S)
    registry_path = index_path / SESSIONS_REGISTRY_FILENAME
    now = time.time()
    try:
        with lock:
            raw = _read_sessions_raw(registry_path)
            alive = _prune_sessions(raw, now=now, ttl_s=ttl_s)
            if alive != raw and (raw or registry_path.exists()):
                _write_sessions(registry_path, alive)
            return len(alive)
    except Timeout:
        # Escritas são atômicas (`os.replace`): leitura sem lock é segura em contenção.
        return len(_prune_sessions(_read_sessions_raw(registry_path), now=now, ttl_s=ttl_s))
    except OSError:
        return 0


def should_skip_background_reindex(
    index_dir: Path, min_interval_s: float, *, now: Optional[float] = None
) -> bool:
    """Debounce cross-processo via `.reindex.last`: evita disparos duplicados no startup."""
    timestamp_path = Path(index_dir) / REINDEX_LAST_TIMESTAMP_FILENAME
    try:
        raw = timestamp_path.read_text(encoding="utf-8").strip()
        last_ts = float(raw)
    except (OSError, ValueError):
        return False

    current = time.time() if now is None else now
    elapsed = current - last_ts
    return 0.0 <= elapsed < min_interval_s


def record_background_reindex(index_dir: Path, *, now: Optional[float] = None) -> None:
    """Grava atomicamente o timestamp Unix do último disparo de reindexação em background."""
    current = time.time() if now is None else now
    try:
        _atomic_write_text(
            Path(index_dir) / REINDEX_LAST_TIMESTAMP_FILENAME,
            f"{current:.6f}\n",
        )
    except OSError:
        return


def _normalize_rel_posix(raw: str) -> str:
    return PurePosixPath(raw.replace("\\", "/")).as_posix()


def get_dirty_indexed_files(
    workspace_root: Path,
    indexed_files: Iterable[str],
    *,
    timeout_s: float = GIT_DIRTY_TIMEOUT_S,
    limit: Optional[int] = PENDING_FILES_STATUS_LIMIT,
) -> list[str]:
    """
    Lista arquivos indexados com alterações locais via `git status --porcelain -z`.
    Degrada para `[]` sem `.git`, sem `git`, em timeout ou erro.
    """
    if limit is not None and limit <= 0:
        return []
    root = Path(workspace_root)
    if not (root / ".git").exists():
        return []
    indexed_set = {_normalize_rel_posix(path) for path in indexed_files if path}
    if not indexed_set:
        return []

    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "status",
                "--porcelain",
                "--untracked-files=no",
                "-z",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            shell=False,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []

    if proc.returncode != 0 or not proc.stdout:
        return []

    tokens = proc.stdout.split(b"\0")
    dirty: set[str] = set()
    idx = 0
    while idx < len(tokens):
        raw_entry = tokens[idx]
        idx += 1
        if len(raw_entry) < 4:
            continue
        status = raw_entry[:2].decode("ascii", errors="ignore")
        rel_new = _normalize_rel_posix(raw_entry[3:].decode("utf-8", errors="replace"))
        if rel_new in indexed_set:
            dirty.add(rel_new)
        if "R" in status or "C" in status:
            if idx < len(tokens) and tokens[idx]:
                rel_old = _normalize_rel_posix(tokens[idx].decode("utf-8", errors="replace"))
                if rel_old in indexed_set:
                    dirty.add(rel_old)
            idx += 1

    ordered = sorted(dirty)
    if limit is not None:
        return ordered[:limit]
    return ordered
