"""Testes unitários e de integração do scip-guard (v4.0 / item 2.4.2)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from click.testing import CliRunner

from codesteer_atlas.config import (
    SCIP_ALLOW_DOWNGRADE_ENV_FLAG,
    SCIP_GUARD_ENV_FLAG,
)
from codesteer_atlas.graph import apply_scip_result
from codesteer_atlas.indexer import cli as indexer_cli
from codesteer_atlas.indexer import index_workspace
from codesteer_atlas.scip_guard import (
    SCIP_STATUS_BLOCKED,
    SCIP_STATUS_PRESERVED,
    ScipDowngradeError,
    evaluate_scip_guard,
    filter_surviving_scip_edges,
    has_previous_scip_coverage,
    resolve_scip_guard_mode,
)


def _patched_encode(texts, *args, **kwargs):
    return np.zeros((len(texts), 384), dtype=np.float32)


def _seed_scip_workspace(tmp_path: Path) -> tuple[Path, Path]:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "util.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    (workspace / "app.py").write_text(
        "from util import helper\n\ndef run_app():\n    return helper()\n",
        encoding="utf-8",
    )
    index_dir = tmp_path / "idx"
    with (
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode", side_effect=_patched_encode),
        patch("codesteer_atlas.indexer.get_git_head_sha", return_value="sha-scip-1"),
    ):
        index_workspace(workspace, index_dir, report_progress=False)

    apply_scip_result(
        index_path=index_dir,
        call_edges=[
            {
                "source": "sym:app.py#run_app",
                "target": "sym:util.py#helper",
                "kind": "calls",
                "origin": "scip",
                "location": {"file_path": "app.py", "lines": [4, 4]},
            }
        ],
        status="ok",
        head_sha="sha-scip-1",
        languages=["python"],
    )
    return workspace, index_dir


def test_resolve_scip_guard_mode_trata_default_e_invalido(capsys):
    assert resolve_scip_guard_mode({}) == "protect"
    assert resolve_scip_guard_mode({SCIP_GUARD_ENV_FLAG: ""}) == "protect"
    assert resolve_scip_guard_mode({SCIP_GUARD_ENV_FLAG: "STRICT"}) == "strict"
    assert resolve_scip_guard_mode({SCIP_GUARD_ENV_FLAG: "invalid"}) == "protect"
    assert "Valor inválido" in capsys.readouterr().err


def test_has_previous_scip_coverage():
    assert has_previous_scip_coverage(None) is False
    assert has_previous_scip_coverage({"status": "disabled", "edges": 5}) is False
    assert has_previous_scip_coverage({"status": "ok", "edges": 0}) is False
    assert has_previous_scip_coverage({"status": "ok", "edges": "bad"}) is False
    assert has_previous_scip_coverage({"status": "ok", "edges": 2}) is True
    assert has_previous_scip_coverage({"status": "preserved_by_guard", "edges": 1}) is True


def test_evaluate_scip_guard_todos_os_caminhos():
    prev = {"status": "ok", "edges": 3, "head_sha": "sha-1", "languages": ["python"]}

    # Sem cobertura prévia ou sem perda
    assert evaluate_scip_guard({}, "disabled", 0).action == "none"
    assert evaluate_scip_guard(prev, "ok", 2).action == "none"

    # Protect (default)
    d_protect = evaluate_scip_guard(prev, "toolchain_missing", 0, environ={})
    assert d_protect.action == "preserved_previous"
    assert d_protect.status == SCIP_STATUS_PRESERVED
    assert d_protect.preserve_edges is True
    assert "ATLAS_SCIP=1" in (d_protect.message or "")
    assert "--allow-scip-downgrade" in (d_protect.message or "")

    # Strict
    d_strict = evaluate_scip_guard(
        prev, "disabled", 0, environ={SCIP_GUARD_ENV_FLAG: "strict"}
    )
    assert d_strict.action == "blocked"
    assert d_strict.status == SCIP_STATUS_BLOCKED
    assert d_strict.preserve_edges is True

    # Allow explícito por parâmetro ou env
    d_flag = evaluate_scip_guard(prev, "disabled", 0, allow_downgrade=True, environ={})
    assert d_flag.action == "downgrade_allowed"
    assert d_flag.preserve_edges is False

    d_env = evaluate_scip_guard(
        prev, "parse_failed", 0, environ={SCIP_ALLOW_DOWNGRADE_ENV_FLAG: "1"}
    )
    assert d_env.action == "downgrade_allowed"
    assert d_env.preserve_edges is False


def test_filter_surviving_scip_edges_descarta_nos_removidos():
    edges = [
        {"source": "a", "target": "b", "kind": "calls", "origin": "scip"},
        {"source": "a", "target": "gone", "kind": "calls", "origin": "scip"},
        {"source": "a", "target": "b", "kind": "imports", "origin": "treesitter"},
    ]
    assert filter_surviving_scip_edges(edges, {"a", "b"}) == [
        {"source": "a", "target": "b", "kind": "calls", "origin": "scip"}
    ]


def test_index_workspace_protect_preserva_arestas_e_head_sha(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_SCIP", raising=False)
    monkeypatch.delenv(SCIP_GUARD_ENV_FLAG, raising=False)
    monkeypatch.delenv(SCIP_ALLOW_DOWNGRADE_ENV_FLAG, raising=False)
    workspace, index_dir = _seed_scip_workspace(tmp_path)

    # Atualiza app.py mantendo run_app e helper existentes; força rebuild sem SCIP
    (workspace / "extra.py").write_text("x = 1\n", encoding="utf-8")
    with (
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode", side_effect=_patched_encode),
        patch("codesteer_atlas.indexer.get_git_head_sha", return_value="sha-novo-2"),
    ):
        stats = index_workspace(workspace, index_dir, report_progress=False)

    assert stats.scip_status == SCIP_STATUS_PRESERVED
    assert stats.scip_edges == 1
    assert stats.scip_guard_status == "preserved_previous"
    assert stats.scip_guard_message is not None

    graph = json.loads((index_dir / "graph.json").read_text(encoding="utf-8"))
    assert graph["scip"]["status"] == SCIP_STATUS_PRESERVED
    assert graph["scip"]["head_sha"] == "sha-scip-1"
    assert graph["scip"]["edges"] == 1
    assert graph["scip"]["guard_status"] == "preserved_previous"
    assert graph["scip"]["guard_warning"]
    assert [e for e in graph["edges"] if e["kind"] == "calls"] == [
        {
            "source": "sym:app.py#run_app",
            "target": "sym:util.py#helper",
            "kind": "calls",
            "origin": "scip",
            "location": {"file_path": "app.py", "lines": [4, 4]},
        }
    ]
    assert graph["resolution_coverage"]["scip"] == ["python"]


def test_index_workspace_protect_descarta_aresta_cujo_no_foi_removido(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_SCIP", raising=False)
    workspace, index_dir = _seed_scip_workspace(tmp_path)
    (workspace / "util.py").unlink()

    with (
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode", side_effect=_patched_encode),
        patch("codesteer_atlas.indexer.get_git_head_sha", return_value="sha-novo-2"),
    ):
        stats = index_workspace(workspace, index_dir, report_progress=False)

    assert stats.scip_status == SCIP_STATUS_PRESERVED
    assert stats.scip_edges == 0
    graph = json.loads((index_dir / "graph.json").read_text(encoding="utf-8"))
    assert [e for e in graph["edges"] if e["kind"] == "calls"] == []


def test_index_workspace_strict_levanta_erro_e_cli_sai_com_1(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_SCIP", raising=False)
    monkeypatch.setenv(SCIP_GUARD_ENV_FLAG, "strict")
    workspace, index_dir = _seed_scip_workspace(tmp_path)

    with (
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode", side_effect=_patched_encode),
        patch("codesteer_atlas.indexer.get_git_head_sha", return_value="sha-novo-2"),
        pytest.raises(ScipDowngradeError),
    ):
        index_workspace(workspace, index_dir, report_progress=False)

    # Arestas permanecem intactas no disco mesmo após bloqueio strict
    graph = json.loads((index_dir / "graph.json").read_text(encoding="utf-8"))
    assert len([e for e in graph["edges"] if e["kind"] == "calls"]) == 1
    assert graph["scip"]["guard_status"] == "blocked"

    runner = CliRunner()
    with (
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode", side_effect=_patched_encode),
        patch("codesteer_atlas.indexer.get_git_head_sha", return_value="sha-novo-2"),
    ):
        result = runner.invoke(
            indexer_cli,
            ["--workspace", str(workspace), "--index-dir", str(index_dir), "--quiet"],
        )
    assert result.exit_code == 1
    assert "scip-guard (strict)" in result.output


def test_index_workspace_allow_downgrade_limpa_arestas_scip(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_SCIP", raising=False)
    monkeypatch.setenv(SCIP_GUARD_ENV_FLAG, "strict")
    workspace, index_dir = _seed_scip_workspace(tmp_path)

    with (
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode", side_effect=_patched_encode),
        patch("codesteer_atlas.indexer.get_git_head_sha", return_value="sha-novo-2"),
    ):
        stats = index_workspace(
            workspace, index_dir, report_progress=False, allow_scip_downgrade=True
        )

    assert stats.scip_status == "disabled"
    assert stats.scip_edges == 0
    assert stats.scip_guard_status == "downgrade_allowed"
    graph = json.loads((index_dir / "graph.json").read_text(encoding="utf-8"))
    assert [e for e in graph["edges"] if e["kind"] == "calls"] == []
    assert graph["scip"]["guard_status"] == "downgrade_allowed"


def test_index_workspace_scip_ligada_toolchain_ausente_aciona_protect(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_SCIP", "1")
    monkeypatch.delenv(SCIP_GUARD_ENV_FLAG, raising=False)
    workspace, index_dir = _seed_scip_workspace(tmp_path)

    with (
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode", side_effect=_patched_encode),
        patch("codesteer_atlas.indexer.get_git_head_sha", return_value="sha-novo-2"),
        patch("codesteer_atlas.scip_ingest.detect_toolchains", return_value={}),
    ):
        stats = index_workspace(workspace, index_dir, report_progress=False)

    assert stats.scip_status == SCIP_STATUS_PRESERVED
    assert stats.scip_edges == 1
    assert stats.scip_guard_status == "preserved_previous"


def test_index_workspace_scip_excecao_aciona_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_SCIP", "1")
    monkeypatch.delenv(SCIP_GUARD_ENV_FLAG, raising=False)
    workspace, index_dir = _seed_scip_workspace(tmp_path)

    with (
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode", side_effect=_patched_encode),
        patch("codesteer_atlas.indexer.get_git_head_sha", return_value="sha-novo-2"),
        patch("codesteer_atlas.scip_ingest.ingest_workspace", side_effect=RuntimeError("boom")),
    ):
        stats = index_workspace(workspace, index_dir, report_progress=False)

    assert stats.scip_status == SCIP_STATUS_PRESERVED
    assert stats.scip_guard_status == "preserved_previous"


def test_server_exibe_scip_guard_sem_import_top_level(tmp_path):
    from codesteer_atlas import server

    graph_path = tmp_path / "graph.json"
    graph_path.write_text(
        json.dumps(
            {
                "scip": {
                    "status": "preserved_by_guard",
                    "edges": 4,
                    "guard_status": "preserved_previous",
                    "guard_warning": "aviso",
                    "head_sha": "sha-1",
                }
            }
        ),
        encoding="utf-8",
    )
    block = server._scip_guard_status_block(graph_path)
    assert block == {
        "scip_guard": {
            "status": "preserved_by_guard",
            "edges": 4,
            "guard_status": "preserved_previous",
            "guard_warning": "aviso",
            "head_sha": "sha-1",
        }
    }
    assert server._scip_guard_status_block(tmp_path / "missing.json") == {}

    # Verifica em subprocesso limpo que nem `census` nem `scip_guard` carregam no startup
    import subprocess

    server_src = Path(server.__file__).read_text(encoding="utf-8")
    assert "from codesteer_atlas.census import" not in server_src
    assert "import codesteer_atlas.census" not in server_src
    assert "from codesteer_atlas.scip_guard import" not in server_src
    assert "import codesteer_atlas.scip_guard" not in server_src
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, codesteer_atlas.server; "
                "assert 'codesteer_atlas.census' not in sys.modules; "
                "assert 'codesteer_atlas.scip_guard' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
