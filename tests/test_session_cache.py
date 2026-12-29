"""Testes de `session_cache.py`: cache mtime, PID multiplataforma, sessões e dirty tree."""

import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

from filelock import FileLock

from codesteer_atlas import session_cache as sc
from codesteer_atlas.config import (
    REINDEX_LAST_TIMESTAMP_FILENAME,
    SESSIONS_LOCK_FILENAME,
    SESSIONS_REGISTRY_FILENAME,
)

# ─────────────────────────────────────────────────────────────────────────────
# MtimeJsonCache
# ─────────────────────────────────────────────────────────────────────────────


def test_mtime_json_cache_hits_invalidates_and_copies(tmp_path):
    target = tmp_path / "graph.json"
    target.write_text(json.dumps({"nodes": [1, 2]}), encoding="utf-8")
    cache = sc.MtimeJsonCache()

    first = cache.load_json(target)
    assert first == {"nodes": [1, 2]}
    # Mutação de topo não pode corromper o cache interno.
    first["nodes"] = ["mutado"]
    assert cache.load_json(target) == {"nodes": [1, 2]}

    # Alteração real (tamanho/mtime diferentes) invalida automaticamente.
    target.write_text(json.dumps({"nodes": [1, 2, 3], "extra": True}), encoding="utf-8")
    os.utime(target, (time.time() + 10, time.time() + 10))
    assert cache.load_json(target) == {"nodes": [1, 2, 3], "extra": True}

    cache.invalidate(target)
    assert cache.load_json(target) == {"nodes": [1, 2, 3], "extra": True}
    cache.invalidate()


def test_mtime_json_cache_handles_missing_corrupt_and_non_dict(tmp_path):
    cache = sc.MtimeJsonCache()
    missing = tmp_path / "missing.json"
    assert cache.load_json(missing) is None

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{invalido", encoding="utf-8")
    assert cache.load_json(corrupt) is None

    arr = tmp_path / "array.json"
    arr.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    assert cache.load_json(arr) is None


# ─────────────────────────────────────────────────────────────────────────────
# is_pid_alive (POSIX e Windows simulado)
# ─────────────────────────────────────────────────────────────────────────────


def test_is_pid_alive_invalid_values():
    assert sc.is_pid_alive(0) is False
    assert sc.is_pid_alive(-5) is False
    assert sc.is_pid_alive(True) is False  # type: ignore[arg-type]


def test_is_pid_alive_posix_branches(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert sc.is_pid_alive(os.getpid()) is True

    def _missing(_pid, _sig):
        raise ProcessLookupError

    monkeypatch.setattr(os, "kill", _missing)
    assert sc.is_pid_alive(999999) is False

    def _perm(_pid, _sig):
        raise PermissionError

    monkeypatch.setattr(os, "kill", _perm)
    assert sc.is_pid_alive(123) is True

    def _oserr(_pid, _sig):
        raise OSError("boom")

    monkeypatch.setattr(os, "kill", _oserr)
    assert sc.is_pid_alive(123) is False


def test_is_pid_alive_windows_uses_openprocess_never_os_kill(monkeypatch):
    import ctypes

    calls = []

    class _FakeFn:
        def __init__(self, impl):
            self._impl = impl
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self._impl(*args)

    class _FakeKernel32:
        def __init__(self, handle, exit_code=259):
            self._handle = handle
            self._exit_code = exit_code
            self.OpenProcess = _FakeFn(self._open)
            self.GetExitCodeProcess = _FakeFn(self._get_exit_code)
            self.CloseHandle = _FakeFn(self._close)

        def _open(self, access, inherit, pid):
            calls.append(("OpenProcess", access, inherit, pid))
            return self._handle

        def _get_exit_code(self, handle, out_ptr):
            calls.append(("GetExitCodeProcess", handle))
            out_ptr._obj.value = self._exit_code
            return 1

        def _close(self, handle):
            calls.append(("CloseHandle", handle))
            return 1

    def _forbid_kill(*_args, **_kwargs):
        raise AssertionError("os.kill(pid, 0) jamais pode ser chamado no Windows")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "kill", _forbid_kill)

    fake_windll = SimpleNamespace(kernel32=_FakeKernel32(handle=42, exit_code=259))
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)
    assert sc.is_pid_alive(4321) is True
    assert calls == [
        ("OpenProcess", 0x1000, False, 4321),
        ("GetExitCodeProcess", 42),
        ("CloseHandle", 42),
    ]

    calls.clear()
    fake_windll.kernel32 = _FakeKernel32(handle=42, exit_code=0)
    assert sc.is_pid_alive(4321) is False
    assert calls == [
        ("OpenProcess", 0x1000, False, 4321),
        ("GetExitCodeProcess", 42),
        ("CloseHandle", 42),
    ]

    calls.clear()
    fake_windll.kernel32 = _FakeKernel32(handle=0)
    assert sc.is_pid_alive(4321) is False
    assert calls == [("OpenProcess", 0x1000, False, 4321)]

    # Fallback seguro se kernel32 falhar.
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(), raising=False)
    assert sc.is_pid_alive(4321) is False


# ─────────────────────────────────────────────────────────────────────────────
# Registro de sessões ativas (.sessions.json + filelock)
# ─────────────────────────────────────────────────────────────────────────────


def test_session_registry_lifecycle_and_pruning(tmp_path, monkeypatch):
    index_dir = tmp_path / ".code-index"
    assert sc.count_active_sessions(index_dir) == 0
    assert sc.unregister_session(index_dir, pid=100) == 0

    alive_pids = {100, 200}
    monkeypatch.setattr(sc, "is_pid_alive", lambda pid: pid in alive_pids)

    assert sc.register_session(index_dir, pid=100) == 1
    assert sc.register_session(index_dir, pid=200) == 2
    assert sc.register_session(index_dir, pid=300) == 3
    assert sc.count_active_sessions(index_dir) == 2  # pid 300 morto é podado na leitura

    # Insere entrada expirada (TTL) e inválida no JSON.
    reg_path = index_dir / SESSIONS_REGISTRY_FILENAME
    reg_path.write_text(
        json.dumps(
            {
                "sessions": {
                    "100": time.time(),
                    "200": time.time() - 7200,
                    "bad": time.time(),
                }
            }
        ),
        encoding="utf-8",
    )
    assert sc.count_active_sessions(index_dir, ttl_s=3600) == 1
    assert sc.unregister_session(index_dir, pid=100) == 0


def test_session_registry_degrades_on_lock_timeout(tmp_path, monkeypatch):
    index_dir = tmp_path / ".code-index"
    index_dir.mkdir()
    monkeypatch.setattr(sc, "is_pid_alive", lambda _pid: True)
    sc.register_session(index_dir, pid=555)

    ext_lock = FileLock(str(index_dir / SESSIONS_LOCK_FILENAME), timeout=0)
    ext_lock.acquire()
    try:
        assert sc.register_session(index_dir, pid=666) == 0
        assert sc.unregister_session(index_dir, pid=555) == 0
        # Leitura degrada sem bloquear usando escrita atômica anterior.
        assert sc.count_active_sessions(index_dir) == 1
    finally:
        ext_lock.release()


def test_session_registry_corrupt_file_returns_empty(tmp_path):
    index_dir = tmp_path / ".code-index"
    index_dir.mkdir()
    (index_dir / SESSIONS_REGISTRY_FILENAME).write_text("not-json", encoding="utf-8")
    assert sc.count_active_sessions(index_dir) == 0

    (index_dir / SESSIONS_REGISTRY_FILENAME).write_text(json.dumps([]), encoding="utf-8")
    assert sc.count_active_sessions(index_dir) == 0


# ─────────────────────────────────────────────────────────────────────────────
# Debounce cross-processo (.reindex.last)
# ─────────────────────────────────────────────────────────────────────────────


def test_background_reindex_cross_process_debounce(tmp_path):
    index_dir = tmp_path / ".code-index"
    assert sc.should_skip_background_reindex(index_dir, 300.0, now=1000.0) is False

    sc.record_background_reindex(index_dir, now=1000.0)
    assert (index_dir / REINDEX_LAST_TIMESTAMP_FILENAME).exists()
    assert sc.should_skip_background_reindex(index_dir, 300.0, now=1150.0) is True
    assert sc.should_skip_background_reindex(index_dir, 300.0, now=1400.0) is False
    # Clock skew para trás não trava o auto-reindex.
    assert sc.should_skip_background_reindex(index_dir, 300.0, now=900.0) is False


# ─────────────────────────────────────────────────────────────────────────────
# get_dirty_indexed_files
# ─────────────────────────────────────────────────────────────────────────────


def _init_git_repo(root):
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)


def test_get_dirty_indexed_files_detects_modified_renamed_and_unicode(tmp_path):
    _init_git_repo(tmp_path)
    (tmp_path / "src").mkdir()
    mod_file = tmp_path / "src" / "app.py"
    unicode_file = tmp_path / "src" / "ação módulo.py"
    old_file = tmp_path / "src" / "old.py"
    ignored_file = tmp_path / "README.md"
    mod_file.write_text("v1\n", encoding="utf-8")
    unicode_file.write_text("u1\n", encoding="utf-8")
    old_file.write_text("o1\n", encoding="utf-8")
    ignored_file.write_text("r1\n", encoding="utf-8")

    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "-m", "init"], check=True)

    # Modifica indexado, modifica não-indexado, cria untracked e renomeia.
    mod_file.write_text("v2\n", encoding="utf-8")
    unicode_file.write_text("u2\n", encoding="utf-8")
    ignored_file.write_text("r2\n", encoding="utf-8")
    (tmp_path / "untracked.py").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "mv", "src/old.py", "src/new.py"], check=True)

    # Inclui barra invertida estilo Windows na lista indexada.
    indexed = [
        r"src\app.py",
        "src/ação módulo.py",
        "src/old.py",
        "src/new.py",
    ]
    dirty = sc.get_dirty_indexed_files(tmp_path, indexed, limit=10)
    assert dirty == ["src/app.py", "src/ação módulo.py", "src/new.py", "src/old.py"]

    assert sc.get_dirty_indexed_files(tmp_path, indexed, limit=2) == [
        "src/app.py",
        "src/ação módulo.py",
    ]


def test_get_dirty_indexed_files_degrades_gracefully(tmp_path, monkeypatch):
    # Sem .git
    assert sc.get_dirty_indexed_files(tmp_path, ["a.py"]) == []
    assert sc.get_dirty_indexed_files(tmp_path, ["a.py"], limit=0) == []

    (tmp_path / ".git").mkdir()
    assert sc.get_dirty_indexed_files(tmp_path, []) == []

    def _timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="git", timeout=0.1)

    monkeypatch.setattr(subprocess, "run", _timeout)
    assert sc.get_dirty_indexed_files(tmp_path, ["a.py"]) == []

    def _fail(*_args, **_kwargs):
        return SimpleNamespace(returncode=128, stdout=b"")

    monkeypatch.setattr(subprocess, "run", _fail)
    assert sc.get_dirty_indexed_files(tmp_path, ["a.py"]) == []
