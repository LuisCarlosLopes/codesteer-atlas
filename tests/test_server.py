import asyncio
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from codesteer_atlas.config import BRIEF_LEVEL0_MAX_CHARS, GRAPH_RESPONSE_MAX_CHARS
from codesteer_atlas.models import IndexManifest, IndexStats, SearchOutcome, SearchResult
from codesteer_atlas.server import (
    _file_uri_to_path,
    _list_roots_sync,
    _resolve_index_dir_via_roots,
    _safe_responder_respond,
    _spawn_background_reindex,
    _spawn_index_subprocess,
    _start_watcher,
    _trim_background_reindex_log,
    _watch_spawn_reindex,
    atlas_brief,
    atlas_context,
    atlas_graph,
    atlas_index,
    atlas_search,
    atlas_status,
    main,
    resolve_index_dir,
)

# Mock do manifesto de índice de teste
MOCK_MANIFEST = IndexManifest(
    total_chunks=10,
    repos_indexed=["my-project"],
    embedding_model="sentence-transformers/all-MiniLM-L6-v2",
    embedding_dim=384,
    embedding_backend="fastembed",
    storage_backend="lancedb",
    last_indexed_at="2026-06-05T12:00:00Z",
    git_head_sha="sha_98765",
    languages_indexed=["python"],
    index_version="2.0.0",
)


def test_atlas_status_endpoint_no_index():
    """
    Testa o retorno da ferramenta atlas_status quando o índice ainda
    não foi criado no filesystem.
    """
    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=False),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
    ):
        result_json = atlas_status()
        result = json.loads(result_json)

        assert result["index_exists"] is False
        assert result["total_chunks"] == 0
        assert result["last_indexed_at"] is None


def test_atlas_status_endpoint_with_index():
    """
    Testa o diagnóstico da ferramenta atlas_status quando o índice existe
    e retorna informações válidas do manifest.
    """
    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch("codesteer_atlas.server.get_git_head_sha", return_value="sha_98765"),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
    ):
        result_json = atlas_status()
        result = json.loads(result_json)

        assert result["index_exists"] is True
        assert result["total_chunks"] == 10
        assert "my-project" in result["repos_indexed"]
        assert result["git_head_sha"] == "sha_98765"
        assert result["is_stale"] is False


def test_atlas_search_success():
    """
    Testa a chamada bem-sucedida de atlas_search validando a geração
    de embedding da query e chamada ao storage.
    """
    mock_results = [
        SearchResult(
            file_path="src/app.py",
            start_line=10,
            end_line=20,
            scope_type="function",
            scope_name="run",
            language="python",
            content="def run(): pass",
            score=0.15,
            repo="my-project",
        )
    ]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ) as mock_encode,
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ) as mock_search,
    ):
        # include_content=True explícito: o default agora é False (metadata only)
        result_json = atlas_search(query="how to run app", top_k=2, include_content=True)
        result = json.loads(result_json)

        # Garante que a query foi convertida em vetor síncronamente
        mock_encode.assert_called_once_with("how to run app")

        # Garante que a busca híbrida foi disparada com os parâmetros corretos
        mock_search.assert_called_once()

        assert len(result["results"]) == 1
        assert result["results"][0]["symbol"] == "run"
        assert result["results"][0]["score"] == 0.15
        assert result["results"][0]["content"] == "def run(): pass"
        assert result["total_chunks_searched"] == 10

        # JSON sem indentação (separators compactos: sem ', ' nem ': ' fora de strings)
        assert "\n" not in result_json
        assert '", "' not in result_json
        assert '": ' not in result_json


def test_atlas_search_default_omits_content():
    """O default de `include_content` é False: a chamada padrão omite 'content'."""
    mock_results = [
        SearchResult(
            file_path="src/app.py",
            start_line=10,
            end_line=20,
            scope_type="function",
            scope_name="run",
            language="python",
            content="def run(): pass",
            score=0.15,
            repo="my-project",
        )
    ]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result = json.loads(atlas_search(query="how to run app", top_k=2))

        assert len(result["results"]) == 1
        assert "content" not in result["results"][0]


def test_atlas_search_include_content_false_omits_content():
    """`include_content=false` omite o campo 'content' e reduz o payload."""
    mock_results = [
        SearchResult(
            file_path="src/app.py",
            start_line=10,
            end_line=20,
            scope_type="function",
            scope_name="run",
            language="python",
            # Conteúdo grande o bastante para a comparação de tamanho continuar válida
            # mesmo com os metadados de orçamento (budget/response_*) agora obrigatórios
            # na resposta — ambas as respostas carregam o mesmo bloco de metadados de
            # tamanho fixo, então só um conteúdo grande deixa a omissão dominar a razão.
            content="def run(): pass " * 400,
            score=0.15,
            repo="my-project",
        )
    ]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result_full = atlas_search(query="how to run app", top_k=2, include_content=True)
        result_compact = atlas_search(query="how to run app", top_k=2, include_content=False)

        full = json.loads(result_full)
        compact = json.loads(result_compact)

        assert "content" in full["results"][0]
        assert "content" not in compact["results"][0]

        # Resposta compacta deve ser ao menos 50% menor que a resposta completa
        assert len(result_compact) <= len(result_full) * 0.5


def test_atlas_search_limit_alias_overrides_top_k():
    """`limit` é aceito como alias de `top_k` e sobrescreve seu valor."""
    mock_results = []

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ) as mock_search,
    ):
        atlas_search(query="how to run app", top_k=5, limit=10)

        mock_search.assert_called_once()
        assert mock_search.call_args.kwargs["top_k"] == 10


def test_atlas_search_markdown_chunk_with_link_includes_references():
    """Chunk markdown com link para outro .md (sem anchor) ganha `markdown_references`."""
    mock_results = [
        SearchResult(
            file_path="docs/index.md",
            start_line=1,
            end_line=5,
            scope_type="section",
            scope_name="Intro",
            language="markdown",
            content="Ver também [outros docs](other.md) para mais detalhes.",
            score=0.2,
            repo="my-project",
        )
    ]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result = json.loads(atlas_search(query="docs", top_k=1))

        refs = result["results"][0]["markdown_references"]
        assert refs == [{"file_path": "docs/other.md", "anchor": None, "resolved_section": None}]


def test_atlas_search_markdown_link_with_resolved_anchor():
    """Link com #anchor que corresponde a uma seção indexada (após slugify) resolve `resolved_section`."""
    mock_results = [
        SearchResult(
            file_path="docs/index.md",
            start_line=1,
            end_line=5,
            scope_type="section",
            scope_name="Intro",
            language="markdown",
            content="[ver Decisão 007](decisions.md#decisao-007)",
            score=0.2,
            repo="my-project",
        )
    ]
    mock_sections = [
        {"scope_type": "section", "scope_name": "Decisão 007"},
        {"scope_type": "section", "scope_name": "Decisão 008"},
    ]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.get_sections_by_file_path",
            return_value=mock_sections,
        ),
    ):
        result = json.loads(atlas_search(query="docs", top_k=1))

        refs = result["results"][0]["markdown_references"]
        assert refs == [
            {
                "file_path": "docs/decisions.md",
                "anchor": "decisao-007",
                "resolved_section": "Decisão 007",
            }
        ]


def test_atlas_search_markdown_link_with_unresolved_anchor_is_null():
    """Link com #anchor sem correspondência em seções indexadas retorna `resolved_section: null`."""
    mock_results = [
        SearchResult(
            file_path="docs/index.md",
            start_line=1,
            end_line=5,
            scope_type="section",
            scope_name="Intro",
            language="markdown",
            content="[ver](decisions.md#secao-inexistente)",
            score=0.2,
            repo="my-project",
        )
    ]
    mock_sections = [
        {"scope_type": "section", "scope_name": "Decisão 007"},
    ]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.get_sections_by_file_path",
            return_value=mock_sections,
        ),
    ):
        result = json.loads(atlas_search(query="docs", top_k=1))

        refs = result["results"][0]["markdown_references"]
        assert refs == [
            {
                "file_path": "docs/decisions.md",
                "anchor": "secao-inexistente",
                "resolved_section": None,
            }
        ]


def test_atlas_search_markdown_chunk_without_links_omits_field():
    """Chunk markdown sem nenhum link .md não recebe a chave `markdown_references`."""
    mock_results = [
        SearchResult(
            file_path="docs/index.md",
            start_line=1,
            end_line=5,
            scope_type="section",
            scope_name="Intro",
            language="markdown",
            content="Apenas texto, sem links para outros documentos.",
            score=0.2,
            repo="my-project",
        )
    ]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result = json.loads(atlas_search(query="docs", top_k=1))

        assert "markdown_references" not in result["results"][0]


def test_atlas_search_non_markdown_chunk_omits_field():
    """Chunk não-markdown nunca recebe a chave `markdown_references`, mesmo com texto similar a link."""
    mock_results = [
        SearchResult(
            file_path="src/app.py",
            start_line=1,
            end_line=5,
            scope_type="function",
            scope_name="run",
            language="python",
            content="# [doc](other.md) — comentário com sintaxe de link",
            score=0.2,
            repo="my-project",
        )
    ]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result = json.loads(atlas_search(query="docs", top_k=1))

        assert "markdown_references" not in result["results"][0]


def test_atlas_search_includes_rationale_refs_for_code_chunk_with_resolved_cite():
    mock_results = [
        SearchResult(
            file_path="src/app.py",
            start_line=1,
            end_line=5,
            scope_type="function",
            scope_name="run",
            language="python",
            content="def run(): pass",
            score=0.2,
            repo="my-project",
            references=["cite:dec-002", "why:cache local"],
        )
    ]
    manifest_with_files = MOCK_MANIFEST.model_copy(
        update={"files": {"cognitive-base/decisions/dec-002-index-dir.md": "sha_1"}}
    )

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch(
            "codesteer_atlas.storage.StorageBackend.get_manifest",
            return_value=manifest_with_files,
        ),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result = json.loads(atlas_search(query="run", top_k=1))

    assert result["results"][0]["rationale_refs"] == [
        {
            "kind": "cite",
            "key": "dec-002",
            "note_path": "cognitive-base/decisions/dec-002-index-dir.md",
        },
        {"kind": "annotation", "key": "why", "text": "cache local"},
    ]


def test_atlas_search_omits_rationale_refs_when_references_are_empty():
    mock_results = [
        SearchResult(
            file_path="src/app.py",
            start_line=1,
            end_line=5,
            scope_type="function",
            scope_name="run",
            language="python",
            content="def run(): pass",
            score=0.2,
            repo="my-project",
            references=[],
        )
    ]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result = json.loads(atlas_search(query="run", top_k=1))

    assert "rationale_refs" not in result["results"][0]


def test_atlas_search_resolves_note_path_by_prefix():
    mock_results = [
        SearchResult(
            file_path="src/app.py",
            start_line=1,
            end_line=5,
            scope_type="function",
            scope_name="run",
            language="python",
            content="def run(): pass",
            score=0.2,
            repo="my-project",
            references=["cite:dec-002"],
        )
    ]
    manifest_with_files = MOCK_MANIFEST.model_copy(
        update={"files": {"docs/dec-002-resolucao-index-dir.md": "sha_1"}}
    )

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch(
            "codesteer_atlas.storage.StorageBackend.get_manifest",
            return_value=manifest_with_files,
        ),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result = json.loads(atlas_search(query="run", top_k=1))

    assert result["results"][0]["rationale_refs"][0]["note_path"] == "docs/dec-002-resolucao-index-dir.md"


def test_atlas_search_include_content_false_still_includes_references():
    """`include_content=false` omite `content`, mas `markdown_references` permanece presente."""
    mock_results = [
        SearchResult(
            file_path="docs/index.md",
            start_line=1,
            end_line=5,
            scope_type="section",
            scope_name="Intro",
            language="markdown",
            content="Ver também [outros docs](other.md) para mais detalhes.",
            score=0.2,
            repo="my-project",
        )
    ]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result = json.loads(atlas_search(query="docs", top_k=1, include_content=False))

        item = result["results"][0]
        assert "content" not in item
        assert item["markdown_references"] == [
            {"file_path": "docs/other.md", "anchor": None, "resolved_section": None}
        ]


def test_atlas_search_wikilink_resolved_via_manifest_files():
    """[[mcp-server]] com manifest.files contendo 1 mcp-server.md resolve file_path."""
    mock_results = [
        SearchResult(
            file_path="docs/index.md",
            start_line=1,
            end_line=5,
            scope_type="section",
            scope_name="Intro",
            language="markdown",
            content="Ver [[mcp-server]] para detalhes.",
            score=0.2,
            repo="my-project",
        )
    ]
    manifest_with_files = MOCK_MANIFEST.model_copy(
        update={"files": {"docs/mcp-server.md": "sha_1"}}
    )

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch(
            "codesteer_atlas.storage.StorageBackend.get_manifest",
            return_value=manifest_with_files,
        ),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result = json.loads(atlas_search(query="docs", top_k=1))

        refs = result["results"][0]["markdown_references"]
        assert refs == [
            {"file_path": "docs/mcp-server.md", "anchor": None, "resolved_section": None}
        ]


def test_atlas_search_wikilink_ambiguous_returns_candidates():
    """[[mcp-server]] com 2 arquivos mcp-server.md em manifest.files retorna candidates e file_path=null."""
    mock_results = [
        SearchResult(
            file_path="docs/index.md",
            start_line=1,
            end_line=5,
            scope_type="section",
            scope_name="Intro",
            language="markdown",
            content="[[mcp-server]]",
            score=0.2,
            repo="my-project",
        )
    ]
    manifest_with_files = MOCK_MANIFEST.model_copy(
        update={
            "files": {
                "docs/a/mcp-server.md": "sha_1",
                "docs/b/mcp-server.md": "sha_2",
            }
        }
    )

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch(
            "codesteer_atlas.storage.StorageBackend.get_manifest",
            return_value=manifest_with_files,
        ),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result = json.loads(atlas_search(query="docs", top_k=1))

        refs = result["results"][0]["markdown_references"]
        assert refs == [
            {
                "file_path": None,
                "anchor": None,
                "resolved_section": None,
                "candidates": ["docs/a/mcp-server.md", "docs/b/mcp-server.md"],
            }
        ]


def test_atlas_search_wikilink_with_alias_includes_alias_field():
    """[[mcp-server|Servidor MCP]] inclui o campo alias em markdown_references."""
    mock_results = [
        SearchResult(
            file_path="docs/index.md",
            start_line=1,
            end_line=5,
            scope_type="section",
            scope_name="Intro",
            language="markdown",
            content="[[mcp-server|Servidor MCP]]",
            score=0.2,
            repo="my-project",
        )
    ]
    manifest_with_files = MOCK_MANIFEST.model_copy(
        update={"files": {"docs/mcp-server.md": "sha_1"}}
    )

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch(
            "codesteer_atlas.storage.StorageBackend.get_manifest",
            return_value=manifest_with_files,
        ),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result = json.loads(atlas_search(query="docs", top_k=1))

        refs = result["results"][0]["markdown_references"]
        assert refs == [
            {
                "file_path": "docs/mcp-server.md",
                "anchor": None,
                "resolved_section": None,
                "alias": "Servidor MCP",
            }
        ]


def test_atlas_search_wikilink_with_anchor_resolves_section():
    """[[mcp-server#Visão Geral]] com seção indexada resolve resolved_section."""
    mock_results = [
        SearchResult(
            file_path="docs/index.md",
            start_line=1,
            end_line=5,
            scope_type="section",
            scope_name="Intro",
            language="markdown",
            content="[[mcp-server#Visão Geral]]",
            score=0.2,
            repo="my-project",
        )
    ]
    manifest_with_files = MOCK_MANIFEST.model_copy(
        update={"files": {"docs/mcp-server.md": "sha_1"}}
    )
    mock_sections = [
        {"scope_type": "section", "scope_name": "Visão Geral"},
    ]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch(
            "codesteer_atlas.storage.StorageBackend.get_manifest",
            return_value=manifest_with_files,
        ),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.get_sections_by_file_path",
            return_value=mock_sections,
        ),
    ):
        result = json.loads(atlas_search(query="docs", top_k=1))

        refs = result["results"][0]["markdown_references"]
        assert refs == [
            {
                "file_path": "docs/mcp-server.md",
                "anchor": "Visão Geral",
                "resolved_section": "Visão Geral",
            }
        ]


def test_atlas_search_wikilink_vault_path_resolves_file_and_section():
    """[[meta/glossary#crudservice]] a partir de nota aninhada resolve arquivo e seção."""
    mock_results = [
        SearchResult(
            file_path="cognitive-base/system/sys-008.md",
            start_line=1,
            end_line=5,
            scope_type="section",
            scope_name="Fiscal",
            language="markdown",
            content="Ver [[meta/glossary#crudservice]].",
            score=0.2,
            repo="my-project",
        )
    ]
    manifest_with_files = MOCK_MANIFEST.model_copy(
        update={"files": {"cognitive-base/meta/glossary.md": "sha_1"}}
    )
    mock_sections = [
        {"scope_type": "section", "scope_name": "CrudService"},
    ]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch(
            "codesteer_atlas.storage.StorageBackend.get_manifest",
            return_value=manifest_with_files,
        ),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.get_sections_by_file_path",
            return_value=mock_sections,
        ),
    ):
        result = json.loads(atlas_search(query="docs", top_k=1))

        refs = result["results"][0]["markdown_references"]
        assert refs == [
            {
                "file_path": "cognitive-base/meta/glossary.md",
                "anchor": "crudservice",
                "resolved_section": "CrudService",
            }
        ]


def test_resolve_index_dir_precedence_arg_over_env_and_discovery(tmp_path):
    """`--index-dir` (cli_arg) tem prioridade sobre env e discovery."""
    env_dir = tmp_path / "env-index"
    cli_dir = tmp_path / "cli-index"

    result = resolve_index_dir(cli_arg=str(cli_dir), env={"ATLAS_INDEX_DIR": str(env_dir)})

    assert Path(result) == cli_dir


def test_resolve_index_dir_uses_env_when_no_arg(tmp_path):
    """Sem `cli_arg`, usa `ATLAS_INDEX_DIR` quando definido."""
    env_dir = tmp_path / "env-index"

    result = resolve_index_dir(cli_arg=None, env={"ATLAS_INDEX_DIR": str(env_dir)})

    assert Path(result) == env_dir


def test_resolve_index_dir_discovers_ascending_from_subdir(tmp_path):
    """Descobre `.code-index` subindo a partir de um subdiretório do workspace."""
    index_dir = tmp_path / ".code-index"
    index_dir.mkdir()

    sub_dir = tmp_path / "src" / "nested"
    sub_dir.mkdir(parents=True)

    result = resolve_index_dir(cli_arg=None, env={}, start_dir=sub_dir)

    assert Path(result).resolve() == index_dir.resolve()


def test_resolve_index_dir_falls_back_to_default_when_nothing_resolves(tmp_path):
    """Quando nada resolve (sem arg, env ou .code-index ascendente), usa o default."""
    from codesteer_atlas.config import DEFAULT_INDEX_DIR

    isolated_dir = tmp_path / "isolated"
    isolated_dir.mkdir()

    result = resolve_index_dir(cli_arg=None, env={}, start_dir=isolated_dir)

    assert Path(result) == DEFAULT_INDEX_DIR


def test_resolve_index_dir_discovers_via_claude_project_dir_when_cwd_differs(tmp_path):
    """Quando o CWD do processo (ex.: HOME do usuário em plugins) não tem
    `.code-index` ascendente, mas `CLAUDE_PROJECT_DIR` aponta para a raiz do
    projeto que tem, usa a discovery a partir de `CLAUDE_PROJECT_DIR`."""
    project_dir = tmp_path / "project"
    index_dir = project_dir / ".code-index"
    index_dir.mkdir(parents=True)

    other_cwd = tmp_path / "home"
    other_cwd.mkdir()

    result = resolve_index_dir(
        cli_arg=None,
        env={"CLAUDE_PROJECT_DIR": str(project_dir)},
        start_dir=other_cwd,
    )

    assert Path(result).resolve() == index_dir.resolve()


def test_resolve_index_dir_falls_back_to_claude_project_dir_default(tmp_path):
    """Quando nem o CWD nem `CLAUDE_PROJECT_DIR` têm `.code-index`, o default
    passa a ser relativo a `CLAUDE_PROJECT_DIR` (não ao CWD do plugin)."""
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    other_cwd = tmp_path / "home"
    other_cwd.mkdir()

    result = resolve_index_dir(
        cli_arg=None,
        env={"CLAUDE_PROJECT_DIR": str(project_dir)},
        start_dir=other_cwd,
    )

    assert Path(result).resolve() == (project_dir / ".code-index").resolve()


def test_resolve_index_dir_discovers_via_workspace_folder_paths_when_cwd_differs(tmp_path):
    """Cursor/VS Code expõem a raiz do workspace via `WORKSPACE_FOLDER_PATHS`
    (sem `CLAUDE_PROJECT_DIR`). Quando o CWD do processo não tem `.code-index`
    ascendente, a discovery deve cair para `WORKSPACE_FOLDER_PATHS`."""
    project_dir = tmp_path / "project"
    index_dir = project_dir / ".code-index"
    index_dir.mkdir(parents=True)

    other_dir = tmp_path / "other-workspace"
    other_dir.mkdir()

    other_cwd = tmp_path / "cursor-internal"
    other_cwd.mkdir()

    result = resolve_index_dir(
        cli_arg=None,
        env={"WORKSPACE_FOLDER_PATHS": os.pathsep.join([str(project_dir), str(other_dir)])},
        start_dir=other_cwd,
    )

    assert Path(result).resolve() == index_dir.resolve()


def test_resolve_index_dir_falls_back_to_workspace_folder_paths_default(tmp_path):
    """Quando nem o CWD nem `WORKSPACE_FOLDER_PATHS` têm `.code-index`, o
    default passa a ser relativo ao primeiro path de `WORKSPACE_FOLDER_PATHS`."""
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    other_cwd = tmp_path / "cursor-internal"
    other_cwd.mkdir()

    result = resolve_index_dir(
        cli_arg=None,
        env={"WORKSPACE_FOLDER_PATHS": str(project_dir)},
        start_dir=other_cwd,
    )

    assert Path(result).resolve() == (project_dir / ".code-index").resolve()


def test_atlas_index_dry_run_does_not_create_index(tmp_path):
    """`dry_run=true` retorna candidates com eligible_files e não cria/altera o índice."""
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "main.py").write_text("def main(): pass\n")
    (workspace / "src" / "helper.py").write_text("def helper(): pass\n")
    (workspace / "README.md").write_text("# Project\n")

    with patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / ".code-index"):
        result_json = atlas_index(workspace=str(workspace), dry_run=True)

    result = json.loads(result_json)

    assert not (tmp_path / ".code-index").exists()
    assert "candidates" in result
    paths = {c["path"]: c["eligible_files"] for c in result["candidates"]}
    assert paths.get("src") == 2
    assert paths.get("README.md") == 1
    assert result["total_eligible_files"] == 3
    assert result["recommended_mode"] in {"workspace", "paths"}
    assert "message" in result


def test_atlas_index_dry_run_respects_atlasignore(tmp_path):
    """`dry_run=true` exclui de candidates/total_eligible arquivos casados por `.atlasignore`."""
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "main.py").write_text("def main(): pass\n")
    (workspace / "src" / "helper.py").write_text("def helper(): pass\n")
    (workspace / "README.md").write_text("# Project\n")
    (workspace / ".atlasignore").write_text("README.md\nsrc/helper.py\n", encoding="utf-8")

    with patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / ".code-index"):
        result_json = atlas_index(workspace=str(workspace), dry_run=True)

    result = json.loads(result_json)

    paths = {c["path"]: c["eligible_files"] for c in result["candidates"]}
    assert paths.get("src") == 1
    assert "README.md" not in paths
    assert result["total_eligible_files"] == 1


def test_atlas_index_paths_outside_workspace_raises_value_error(tmp_path):
    """`paths` com traversal (ex: '../x') ou absoluto fora do workspace -> ValueError."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / ".code-index"),
        pytest.raises(ValueError),
    ):
        atlas_index(workspace=str(workspace), paths=["../outside"], dry_run=True)


def test_atlas_index_docstring_instructs_asking_user():
    """Regressão de contrato: a docstring deve instruir o agente a perguntar ao usuário."""
    doc = atlas_index.__doc__ or ""
    assert "ASK" in doc
    assert "dry_run" in doc


# --- Resolução do índice via MCP roots ---


def test_file_uri_to_path_basic():
    """`file:///abs/path` -> Path('/abs/path')."""
    assert _file_uri_to_path("file:///Users/me/project") == Path("/Users/me/project")


def test_file_uri_to_path_decodes_percent_encoding():
    """Espaços/caracteres percent-encoded são decodificados."""
    assert _file_uri_to_path("file:///Users/me/my%20project") == Path("/Users/me/my project")


def test_file_uri_to_path_non_file_scheme_returns_none():
    """Esquemas não-`file` (ex.: http) retornam None."""
    assert _file_uri_to_path("https://example.com/x") is None


def test_list_roots_sync_none_ctx_returns_empty():
    """Sem contexto MCP (chamada direta), não há roots a consultar."""
    assert _list_roots_sync(None) == []


def test_resolve_via_roots_noop_when_ctx_none(monkeypatch):
    """`ctx=None` (testes/uso direto) é no-op: não toca globals nem o done flag."""
    monkeypatch.setattr("codesteer_atlas.server._ROOTS_RESOLUTION_DONE", False)
    monkeypatch.setattr("codesteer_atlas.server.INDEX_RESOLUTION_SOURCE", "cwd-fallback")
    monkeypatch.setattr("codesteer_atlas.server.INDEX_DIR_PATH", Path("/unchanged/.code-index"))

    _resolve_index_dir_via_roots(None)

    import codesteer_atlas.server as s
    assert s._ROOTS_RESOLUTION_DONE is False
    assert Path("/unchanged/.code-index") == s.INDEX_DIR_PATH


def test_resolve_via_roots_skips_high_confidence_source(monkeypatch):
    """Quando o startup já resolveu por discovery/cli/env, roots não sobrescreve."""
    import codesteer_atlas.server as s

    monkeypatch.setattr(s, "_ROOTS_RESOLUTION_DONE", False)
    monkeypatch.setattr(s, "INDEX_RESOLUTION_SOURCE", "discovery")
    monkeypatch.setattr(s, "INDEX_DIR_PATH", Path("/already/.code-index"))
    monkeypatch.setattr(
        s, "_list_roots_sync", lambda ctx: (_ for _ in ()).throw(AssertionError("não deveria consultar roots"))
    )

    _resolve_index_dir_via_roots(object())

    assert Path("/already/.code-index") == s.INDEX_DIR_PATH
    assert s.INDEX_RESOLUTION_SOURCE == "discovery"
    assert s._ROOTS_RESOLUTION_DONE is True


def test_resolve_via_roots_finds_existing_index(monkeypatch, tmp_path):
    """Startup em fallback + root com `.code-index` existente -> resolve via roots."""
    import codesteer_atlas.server as s

    index_dir = tmp_path / ".code-index"
    index_dir.mkdir()

    monkeypatch.setattr(s, "_ROOTS_RESOLUTION_DONE", False)
    monkeypatch.setattr(s, "INDEX_RESOLUTION_SOURCE", "cwd-fallback")
    monkeypatch.setattr(s, "INDEX_DIR_PATH", Path.home() / ".code-index")
    monkeypatch.setattr(s, "_list_roots_sync", lambda ctx: [tmp_path])

    _resolve_index_dir_via_roots(object())

    assert s.INDEX_DIR_PATH.resolve() == index_dir.resolve()
    assert s.INDEX_RESOLUTION_SOURCE == "roots"
    assert s._ROOTS_RESOLUTION_DONE is True


def test_resolve_via_roots_discovers_index_in_ancestor_of_root(monkeypatch, tmp_path):
    """A discovery sobe a partir do root: `.code-index` num ancestral é encontrado."""
    import codesteer_atlas.server as s

    index_dir = tmp_path / ".code-index"
    index_dir.mkdir()
    nested_root = tmp_path / "packages" / "app"
    nested_root.mkdir(parents=True)

    monkeypatch.setattr(s, "_ROOTS_RESOLUTION_DONE", False)
    monkeypatch.setattr(s, "INDEX_RESOLUTION_SOURCE", "cwd-fallback")
    monkeypatch.setattr(s, "INDEX_DIR_PATH", Path.home() / ".code-index")
    monkeypatch.setattr(s, "_list_roots_sync", lambda ctx: [nested_root])

    _resolve_index_dir_via_roots(object())

    assert s.INDEX_DIR_PATH.resolve() == index_dir.resolve()
    assert s.INDEX_RESOLUTION_SOURCE == "roots"


def test_resolve_via_roots_points_to_root_when_no_index(monkeypatch, tmp_path):
    """Fallback + root SEM `.code-index` -> aponta para `<root>/.code-index` (roots-fallback)."""
    import codesteer_atlas.server as s

    monkeypatch.setattr(s, "_ROOTS_RESOLUTION_DONE", False)
    monkeypatch.setattr(s, "INDEX_RESOLUTION_SOURCE", "cwd-fallback")
    monkeypatch.setattr(s, "INDEX_DIR_PATH", Path.home() / ".code-index")
    monkeypatch.setattr(s, "_list_roots_sync", lambda ctx: [tmp_path])

    _resolve_index_dir_via_roots(object())

    assert s.INDEX_DIR_PATH.resolve() == (tmp_path / ".code-index").resolve()
    assert s.INDEX_RESOLUTION_SOURCE == "roots-fallback"
    assert s._ROOTS_RESOLUTION_DONE is True


def test_resolve_via_roots_runs_only_once(monkeypatch):
    """Já resolvido (done=True): não consulta roots de novo nem altera globals."""
    import codesteer_atlas.server as s

    monkeypatch.setattr(s, "_ROOTS_RESOLUTION_DONE", True)
    monkeypatch.setattr(s, "INDEX_RESOLUTION_SOURCE", "cwd-fallback")
    monkeypatch.setattr(s, "INDEX_DIR_PATH", Path("/keep/.code-index"))
    monkeypatch.setattr(
        s, "_list_roots_sync", lambda ctx: (_ for _ in ()).throw(AssertionError("não deveria reconsultar"))
    )

    _resolve_index_dir_via_roots(object())

    assert Path("/keep/.code-index") == s.INDEX_DIR_PATH


def test_resolve_via_roots_keeps_fallback_when_no_roots(monkeypatch):
    """Cliente sem suporte a roots (lista vazia): mantém o fallback e marca done."""
    import codesteer_atlas.server as s

    monkeypatch.setattr(s, "_ROOTS_RESOLUTION_DONE", False)
    monkeypatch.setattr(s, "INDEX_RESOLUTION_SOURCE", "cwd-fallback")
    monkeypatch.setattr(s, "INDEX_DIR_PATH", Path("/fallback/.code-index"))
    monkeypatch.setattr(s, "_list_roots_sync", lambda ctx: [])

    _resolve_index_dir_via_roots(object())

    assert Path("/fallback/.code-index") == s.INDEX_DIR_PATH
    assert s.INDEX_RESOLUTION_SOURCE == "cwd-fallback"
    assert s._ROOTS_RESOLUTION_DONE is True


def test_atlas_search_docstring_instructs_proactive_use():
    """Regressão de contrato: a docstring deve orientar uso proativo e citar documentos."""
    doc = (atlas_search.__doc__ or "").lower()
    # orientação de uso proativo (explorar/investigar/primeiro)
    assert any(k in doc for k in ("explore", "investigate", "first"))
    # escopo cobre documentos, não só código-fonte
    assert "document" in doc


def test_background_reindex_skips_when_no_index(tmp_path, capsys):
    """Sem índice existente, `_spawn_background_reindex` não inicia subprocesso e loga 'pulando'."""
    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / ".code-index"),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=False),
        patch("codesteer_atlas.server.subprocess.Popen") as mock_popen,
    ):
        _spawn_background_reindex()

    mock_popen.assert_not_called()
    err = capsys.readouterr().err
    assert "[atlas]" in err
    assert "pulando reindex automático" in err


def test_background_reindex_runs_incremental_when_index_exists(tmp_path, capsys):
    """Com índice existente e workspace válido, inicia subprocesso de reindex incremental."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    index_dir = workspace / ".code-index"
    index_dir.mkdir()

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.server._index_workspace_root", return_value=workspace),
        patch("codesteer_atlas.server.subprocess.Popen") as mock_popen,
    ):
        _spawn_background_reindex()

    # Garante que o subprocesso de reindex foi iniciado com workspace e índice corretos,
    # sem stdin (não bloqueia esperando input) e sem o flag --full
    mock_popen.assert_called_once()
    args, kwargs = mock_popen.call_args
    cmd = args[0]
    assert cmd[:3] == [sys.executable, "-m", "codesteer_atlas.indexer"]
    assert "--workspace" in cmd and str(workspace) in cmd
    assert "--index-dir" in cmd and str(index_dir) in cmd
    assert "--full" not in cmd
    assert kwargs["stdin"] == subprocess.DEVNULL

    err = capsys.readouterr().err
    assert "[atlas]" in err
    assert "processo separado" in err


def test_background_reindex_captures_exception_and_logs(tmp_path, capsys):
    """Exceção ao iniciar o subprocesso é capturada, logada com prefixo `[atlas]` e não propaga."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    index_dir = workspace / ".code-index"
    index_dir.mkdir()

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.server._index_workspace_root", return_value=workspace),
        patch("codesteer_atlas.server.subprocess.Popen", side_effect=Exception("boom")),
    ):
        # Não deve propagar
        _spawn_background_reindex()

    err = capsys.readouterr().err
    assert "[atlas] Erro ao iniciar reindex automático em background: boom" in err


def test_main_spawns_background_reindex_without_blocking(monkeypatch, tmp_path):
    """`main()` dispara o reindex em background (subprocesso, sem aguardar) e chama `app.run()`."""
    monkeypatch.setattr("sys.argv", ["atlas-serve"])

    with (
        patch("codesteer_atlas.server._spawn_background_reindex") as mock_spawn,
        patch("codesteer_atlas.server.app.run") as mock_app_run,
        patch("codesteer_atlas.server.resolve_index_dir", return_value=tmp_path / ".code-index"),
    ):
        main()

    mock_spawn.assert_called_once_with()
    mock_app_run.assert_called_once_with()


class _FakeResponder:
    def __init__(self, completed: bool):
        self._completed = completed
        self.request_id = "req-123"


def test_safe_responder_respond_ignores_late_response_when_completed(capsys):
    """Resposta tardia a uma request já cancelada/concluída é ignorada (não levanta AssertionError)."""
    responder = _FakeResponder(completed=True)

    asyncio.run(_safe_responder_respond(responder, "result"))

    err = capsys.readouterr().err
    assert "[atlas]" in err
    assert "Ignorando resposta tardia" in err
    assert "req-123" in err


def test_atlas_index_full_true_returns_async_status_without_calling_index_workspace(tmp_path):
    """`full=True` retorna status assíncrono via `_spawn_index_subprocess`,
    sem chamar `index_workspace` diretamente."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / ".code-index"),
        patch(
            "codesteer_atlas.server._spawn_index_subprocess",
            return_value={"status": "started", "pid": 1234, "log_path": "/tmp/log"},
        ) as mock_spawn,
        patch("codesteer_atlas.server.index_workspace") as mock_index_workspace,
    ):
        result_json = atlas_index(workspace=str(workspace), full=True, dry_run=False)

    result = json.loads(result_json)
    assert result["status"] == "started"
    assert result["pid"] == 1234
    assert "message" in result
    mock_spawn.assert_called_once()
    mock_index_workspace.assert_not_called()


def test_atlas_index_paths_none_returns_async_status_without_calling_index_workspace(tmp_path):
    """`paths=None` (com `full=False`, `dry_run=False`) retorna status assíncrono,
    sem chamar `index_workspace` diretamente."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / ".code-index"),
        patch(
            "codesteer_atlas.server._spawn_index_subprocess",
            return_value={"status": "skipped", "reason": "reindex_in_progress", "log_path": "/tmp/log"},
        ) as mock_spawn,
        patch("codesteer_atlas.server.index_workspace") as mock_index_workspace,
    ):
        result_json = atlas_index(workspace=str(workspace), paths=None, full=False, dry_run=False)

    result = json.loads(result_json)
    assert result["status"] == "skipped"
    assert result["reason"] == "reindex_in_progress"
    assert "message" in result
    mock_spawn.assert_called_once()
    mock_index_workspace.assert_not_called()


def test_atlas_index_paths_non_empty_full_false_remains_synchronous(tmp_path):
    """`paths=[...]` e `full=False` continua síncrono, retornando IndexStats completo."""
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)

    mock_stats = IndexStats(
        files_processed=2,
        files_scanned=2,
        files_eligible=2,
        files_skipped_unchanged=0,
        files_removed=0,
        chunks_persisted=5,
        chunks_generated=5,
        duration_s=0.1,
        git_head_sha="sha123",
        phase_durations_s={"scan": 0.01, "hash": 0.01, "chunk": 0.01, "embed": 0.01, "persist": 0.01, "graph": 0.01},
        graph_strategy="full",
        graph_nodes=12,
        graph_edges=8,
        graph_bytes=100,
        graph_html_bytes=200,
    )

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / ".code-index"),
        patch("codesteer_atlas.server.index_workspace", return_value=mock_stats) as mock_index,
        patch("codesteer_atlas.server._spawn_index_subprocess") as mock_spawn,
    ):
        result_json = atlas_index(workspace=str(workspace), paths=["src"], full=False, dry_run=False)

    result = json.loads(result_json)
    assert result["files_processed"] == 2
    assert result["files_scanned"] == 2
    assert result["chunks_persisted"] == 5
    assert result["git_head_sha"] == "sha123"
    assert result["graph_strategy"] == "full"
    assert "skipped_reason" not in result
    mock_index.assert_called_once()
    mock_spawn.assert_not_called()


def test_atlas_index_sync_propagates_skipped_reason(tmp_path):
    """Quando `index_workspace` retorna `skipped_reason`, a resposta inclui
    `skipped_reason` e `message`."""
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)

    mock_stats = IndexStats(
        files_processed=0,
        files_skipped_unchanged=0,
        files_removed=0,
        chunks_persisted=0,
        duration_s=0.0,
        git_head_sha=None,
        skipped_reason="reindex_in_progress",
    )

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / ".code-index"),
        patch("codesteer_atlas.server.index_workspace", return_value=mock_stats),
    ):
        result_json = atlas_index(workspace=str(workspace), paths=["src"], full=False, dry_run=False)

    result = json.loads(result_json)
    assert result["skipped_reason"] == "reindex_in_progress"
    assert "message" in result


def test_atlas_index_dry_run_recommends_partial_paths_for_large_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    for folder in ("src", "docs", "packages"):
        target = workspace / folder
        target.mkdir(parents=True, exist_ok=True)
        for index in range(90):
            suffix = ".md" if folder == "docs" else ".py"
            target_file = target / f"f_{index}{suffix}"
            target_file.write_text("def run():\n    pass\n", encoding="utf-8")

    with patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / ".code-index"):
        result = json.loads(atlas_index(workspace=str(workspace), dry_run=True))

    assert result["recommended_mode"] == "paths"
    assert result["recommended_paths"]


def test_spawn_index_subprocess_skips_when_locked(tmp_path):
    """Quando `is_reindex_locked=True`, NÃO chama `subprocess.Popen` e retorna status='skipped'."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    index_dir = tmp_path / ".code-index"
    index_dir.mkdir()

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=True),
        patch("codesteer_atlas.server.subprocess.Popen") as mock_popen,
    ):
        result = _spawn_index_subprocess(workspace, paths=None, full=False)

    assert result["status"] == "skipped"
    assert result["reason"] == "reindex_in_progress"
    mock_popen.assert_not_called()


def test_spawn_background_reindex_skips_recent_manifest_with_same_git_head(tmp_path, capsys):
    index_dir = tmp_path / ".code-index"
    index_dir.mkdir()
    manifest = MOCK_MANIFEST.model_copy(
        update={
            "index_version": "2.3.0",
            "last_indexed_at": datetime.now(timezone.utc).isoformat(),
        }
    )

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=manifest),
        patch("codesteer_atlas.server._index_workspace_root", return_value=tmp_path),
        patch("codesteer_atlas.server.get_git_head_sha", return_value="sha_98765"),
        patch("codesteer_atlas.server._spawn_index_subprocess") as mock_spawn,
    ):
        _spawn_background_reindex()

    assert "índice recente" in capsys.readouterr().err.lower()
    mock_spawn.assert_not_called()


def test_spawn_background_reindex_converte_indice_legado_com_full(tmp_path, capsys):
    """Índice 2.1.0 recente não pode incremental; a abertura sobe com --full."""
    index_dir = tmp_path / ".code-index"
    index_dir.mkdir()
    manifest = MOCK_MANIFEST.model_copy(
        update={
            "index_version": "2.1.0",
            "last_indexed_at": datetime.now(timezone.utc).isoformat(),
        }
    )

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=manifest),
        patch("codesteer_atlas.server._index_workspace_root", return_value=tmp_path),
        patch("codesteer_atlas.server.get_git_head_sha", return_value="sha_98765"),
        patch("codesteer_atlas.server._spawn_index_subprocess") as mock_spawn,
    ):
        mock_spawn.return_value = {"status": "started", "pid": 1, "log_path": "run.log"}
        _spawn_background_reindex()

    err = capsys.readouterr().err
    assert "integral" in err
    mock_spawn.assert_called_once_with(tmp_path, paths=None, full=True)


def test_spawn_index_subprocess_started_with_full_and_paths(tmp_path):
    """Quando `is_reindex_locked=False`, chama `subprocess.Popen` com
    --workspace/--index-dir/--full/--paths e retorna status='started' com pid."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    index_dir = tmp_path / ".code-index"
    index_dir.mkdir()

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
        patch("codesteer_atlas.server.subprocess.Popen") as mock_popen,
    ):
        mock_popen.return_value.pid = 4242
        result = _spawn_index_subprocess(workspace, paths=["src", "docs"], full=True)

    assert result["status"] == "started"
    assert result["pid"] == 4242

    args, kwargs = mock_popen.call_args
    cmd = args[0]
    assert cmd[:3] == [sys.executable, "-m", "codesteer_atlas.indexer"]
    assert "--workspace" in cmd and str(workspace) in cmd
    assert "--index-dir" in cmd and str(index_dir) in cmd
    assert "--full" in cmd
    assert cmd.count("--paths") == 2
    assert "src" in cmd and "docs" in cmd
    assert kwargs["stdin"] == subprocess.DEVNULL


def test_spawn_index_subprocess_writes_timestamped_header_to_log(tmp_path):
    """O log recebe um cabeçalho com data/hora (ISO 8601) antes do output do subprocesso."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    index_dir = tmp_path / ".code-index"
    index_dir.mkdir()

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
        patch("codesteer_atlas.server.subprocess.Popen") as mock_popen,
    ):
        mock_popen.return_value.pid = 7
        _spawn_index_subprocess(workspace, paths=["src"], full=False)

    log_content = (index_dir / "background_reindex.log").read_text(encoding="utf-8")
    # Timestamp ISO 8601 (data + hora) no cabeçalho do run
    assert re.search(r"\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", log_content)
    assert "Reindex iniciado" in log_content
    assert "modo=incremental" in log_content
    assert "paths=src" in log_content


def test_trim_background_reindex_log_noop_when_missing(tmp_path):
    missing = tmp_path / "background_reindex.log"
    _trim_background_reindex_log(missing)
    assert not missing.exists()


def test_trim_background_reindex_log_noop_when_under_limit(tmp_path):
    log_path = tmp_path / "background_reindex.log"
    payload = b"keep-me\n"
    log_path.write_bytes(payload)
    _trim_background_reindex_log(log_path)
    assert log_path.read_bytes() == payload


def test_trim_background_reindex_log_keeps_tail_when_over_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "codesteer_atlas.server.BACKGROUND_REINDEX_LOG_MAX_BYTES", 16
    )
    log_path = tmp_path / "background_reindex.log"
    log_path.write_bytes(b"DROP_PREFIX\n" + b"Y" * 16)
    _trim_background_reindex_log(log_path)
    data = log_path.read_bytes()
    assert len(data) <= 16
    assert data == b"Y" * 16


def test_trim_background_reindex_log_aligns_to_first_newline(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "codesteer_atlas.server.BACKGROUND_REINDEX_LOG_MAX_BYTES", 10
    )
    log_path = tmp_path / "background_reindex.log"
    # € = 3 bytes; seek(-10) começa no meio da sequência UTF-8.
    log_path.write_bytes(b"XXXX" + "€".encode("utf-8") + b"\nTAIL\n")
    _trim_background_reindex_log(log_path)
    assert log_path.read_bytes() == b"TAIL\n"


def test_trim_background_reindex_log_oserror_does_not_propagate(tmp_path):
    log_path = tmp_path / "background_reindex.log"
    log_path.write_bytes(b"hello")
    with (
        patch.object(Path, "is_file", return_value=True),
        patch.object(Path, "stat", side_effect=OSError("boom")),
    ):
        _trim_background_reindex_log(log_path)


def test_spawn_index_subprocess_trims_oversized_log(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    index_dir = tmp_path / ".code-index"
    index_dir.mkdir()
    log_path = index_dir / "background_reindex.log"
    monkeypatch.setattr(
        "codesteer_atlas.server.BACKGROUND_REINDEX_LOG_MAX_BYTES", 32
    )
    log_path.write_bytes(b"OLD_PREFIX\n" + b"Z" * 40)

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
        patch("codesteer_atlas.server.subprocess.Popen") as mock_popen,
    ):
        mock_popen.return_value.pid = 9
        result = _spawn_index_subprocess(workspace, paths=None, full=False)

    assert result["status"] == "started"
    content = log_path.read_text(encoding="utf-8")
    assert "OLD_PREFIX" not in content
    assert "Reindex iniciado" in content
    assert re.search(r"\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", content)


def test_spawn_index_subprocess_skipped_does_not_trim(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    index_dir = tmp_path / ".code-index"
    index_dir.mkdir()
    log_path = index_dir / "background_reindex.log"
    monkeypatch.setattr(
        "codesteer_atlas.server.BACKGROUND_REINDEX_LOG_MAX_BYTES", 16
    )
    original = b"KEEP_THIS_OVERSIZED_PREFIX\n" + b"W" * 50
    log_path.write_bytes(original)

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=True),
        patch("codesteer_atlas.server.subprocess.Popen") as mock_popen,
    ):
        result = _spawn_index_subprocess(workspace, paths=None, full=False)

    assert result["status"] == "skipped"
    mock_popen.assert_not_called()
    assert log_path.read_bytes() == original


def test_spawn_index_subprocess_popen_raises_returns_error(tmp_path):
    """Quando `Popen` lança exceção, retorna status='error' com a mensagem."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    index_dir = tmp_path / ".code-index"
    index_dir.mkdir()

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
        patch("codesteer_atlas.server.subprocess.Popen", side_effect=Exception("boom")),
    ):
        result = _spawn_index_subprocess(workspace, paths=None, full=False)

    assert result["status"] == "error"
    assert "boom" in result["error"]


def test_atlas_status_reindexing_true_when_locked():
    """`atlas_status` retorna `reindexing=True` quando `is_reindex_locked` retorna True."""
    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=False),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=True),
    ):
        result = json.loads(atlas_status())

    assert result["reindexing"] is True


def test_atlas_status_reindexing_false_when_unlocked():
    """`atlas_status` retorna `reindexing=False` quando `is_reindex_locked` retorna False."""
    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch("codesteer_atlas.server.get_git_head_sha", return_value="sha_98765"),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
    ):
        result = json.loads(atlas_status())

    assert result["reindexing"] is False


def test_safe_responder_respond_delegates_when_not_completed():
    """Quando a request ainda não foi concluída, delega normalmente para `respond()` original."""
    responder = _FakeResponder(completed=False)
    calls = []

    async def fake_original(self, response):
        calls.append((self, response))

    with patch("codesteer_atlas.server._original_responder_respond", fake_original):
        asyncio.run(_safe_responder_respond(responder, "result"))

    assert calls == [(responder, "result")]


def test_atlas_status_includes_index_resolution_source():
    """`atlas_status` expõe `index_resolution` com a origem registrada pela última
    chamada de `resolve_index_dir` (autodiagnóstico de configuração do cliente)."""
    import codesteer_atlas.server as server_module

    original_source = server_module.INDEX_RESOLUTION_SOURCE
    try:
        resolve_index_dir(cli_arg=None, env={"ATLAS_INDEX_DIR": "/tmp/fake-index"})
        with (
            patch("codesteer_atlas.storage.StorageBackend.exists", return_value=False),
            patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
        ):
            result = json.loads(atlas_status())

        assert result["index_resolution"] == "env"
    finally:
        server_module.INDEX_RESOLUTION_SOURCE = original_source


def test_resolve_index_dir_records_resolution_source(tmp_path):
    """`resolve_index_dir` registra a origem usada em `INDEX_RESOLUTION_SOURCE`
    para cada mecanismo da cadeia DECISAO-002."""
    import codesteer_atlas.server as server_module

    original_source = server_module.INDEX_RESOLUTION_SOURCE
    try:
        resolve_index_dir(cli_arg=str(tmp_path / "cli"))
        assert server_module.INDEX_RESOLUTION_SOURCE == "cli-arg"

        resolve_index_dir(cli_arg=None, env={"ATLAS_INDEX_DIR": str(tmp_path / "env")})
        assert server_module.INDEX_RESOLUTION_SOURCE == "env"

        # Fallback é verificado antes de criar `.code-index`, para a discovery
        # ascendente a partir de tmp_path não encontrar nada
        isolated = tmp_path / "isolated"
        isolated.mkdir()
        resolve_index_dir(cli_arg=None, env={}, start_dir=isolated)
        assert server_module.INDEX_RESOLUTION_SOURCE == "cwd-fallback"

        (tmp_path / ".code-index").mkdir()
        sub_dir = tmp_path / "a" / "b"
        sub_dir.mkdir(parents=True)
        resolve_index_dir(cli_arg=None, env={}, start_dir=sub_dir)
        assert server_module.INDEX_RESOLUTION_SOURCE == "discovery"
    finally:
        server_module.INDEX_RESOLUTION_SOURCE = original_source


def test_atlas_graph_hubs_returns_top_n_with_labels(tmp_path):
    graph = {
        "nodes": [
            {"id": "file:pkg/a.py", "kind": "file", "label": "a.py", "degree": 3},
            {"id": "file:pkg/b.py", "kind": "file", "label": "b.py", "degree": 2},
        ],
        "edges": [],
        "metrics": {
            "top_hubs": [
                {"id": "file:pkg/a.py", "degree": 3},
                {"id": "file:pkg/b.py", "degree": 2},
            ]
        },
    }
    (tmp_path / "graph.json").write_text(json.dumps(graph), encoding="utf-8")

    with patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path):
        result = json.loads(atlas_graph(mode="hubs", top_n=1))

    assert result["items"] == [
        {
            "id": "file:pkg/a.py",
            "label": "a.py",
            "kind": "file",
            "degree": 3,
            "file_path": None,
        }
    ]


def test_atlas_graph_path_accepts_partial_names(tmp_path):
    graph = {
        "nodes": [
            {"id": "file:pkg/a.py", "kind": "file", "label": "a.py", "file_path": "pkg/a.py", "degree": 1},
            {"id": "file:pkg/b.py", "kind": "file", "label": "b.py", "file_path": "pkg/b.py", "degree": 1},
        ],
        "edges": [{"source": "file:pkg/a.py", "target": "file:pkg/b.py", "kind": "imports"}],
        "metrics": {"top_hubs": []},
    }
    (tmp_path / "graph.json").write_text(json.dumps(graph), encoding="utf-8")

    with patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path):
        result = json.loads(atlas_graph(mode="path", source="a.py", target="pkg/b.py"))

    assert result["found"] is True
    assert result["path"][0]["edge_kind_to_next"] == "imports"


def test_atlas_graph_explain_groups_neighbors_and_notes(tmp_path):
    graph = {
        "nodes": [
            {"id": "sym:pkg/a.py#run", "kind": "symbol", "label": "run", "file_path": "pkg/a.py", "lines": [1, 4], "degree": 2},
            {"id": "file:docs/dec-002.md", "kind": "doc", "label": "dec-002.md", "file_path": "docs/dec-002.md", "lines": None, "degree": 1},
            {"id": "rat:abc", "kind": "rationale", "label": "cache local", "file_path": "pkg/a.py", "lines": [2, 2], "degree": 1},
        ],
        "edges": [
            {"source": "sym:pkg/a.py#run", "target": "file:docs/dec-002.md", "kind": "cites"},
            {"source": "sym:pkg/a.py#run", "target": "rat:abc", "kind": "annotates"},
        ],
        "metrics": {"top_hubs": []},
    }
    (tmp_path / "graph.json").write_text(json.dumps(graph), encoding="utf-8")

    with patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path):
        result = json.loads(atlas_graph(mode="explain", target="run"))

    assert "doc" in result["neighbors"]
    assert result["notes"] == [
        {
            "id": "file:docs/dec-002.md",
            "label": "dec-002.md",
            "file_path": "docs/dec-002.md",
            "lines": None,
        }
    ]


def test_atlas_graph_without_graph_json_raises_actionable_error(tmp_path):
    with patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path):
        try:
            atlas_graph(mode="hubs")
        except FileNotFoundError as e:
            assert "Execute atlas_index" in str(e)
        else:
            raise AssertionError("Esperava FileNotFoundError")


def test_atlas_graph_invalid_mode_raises_value_error():
    try:
        atlas_graph(mode="invalid")
    except ValueError as e:
        assert "mode" in str(e)
    else:
        raise AssertionError("Esperava ValueError")


def test_atlas_graph_mode_rejects_unknown():
    try:
        atlas_graph(mode="shortest")
    except ValueError as e:
        assert "affected" in str(e)
        assert "explain" in str(e)
    else:
        raise AssertionError("Esperava ValueError")


def test_atlas_graph_affected_requires_target(tmp_path):
    graph = {
        "nodes": [{"id": "file:pkg/a.py", "kind": "file", "label": "a.py", "file_path": "pkg/a.py", "degree": 0}],
        "edges": [],
        "metrics": {"top_hubs": []},
    }
    (tmp_path / "graph.json").write_text(json.dumps(graph), encoding="utf-8")
    with patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path):
        try:
            atlas_graph(mode="affected")
        except ValueError as e:
            assert "target" in str(e)
        else:
            raise AssertionError("Esperava ValueError")


def test_atlas_graph_explain_payload_includes_truncated_when_capped(tmp_path):
    hub = {
        "id": "file:pkg/hub.py",
        "kind": "file",
        "label": "hub.py",
        "file_path": "pkg/hub.py",
        "degree": 20,
    }
    neighbors = [
        {
            "id": f"sym:pkg/hub.py#fn{i}",
            "kind": "symbol",
            "label": f"fn{i}",
            "file_path": "pkg/hub.py",
            "lines": [i, i],
            "degree": 20 - i,
        }
        for i in range(15)
    ]
    graph = {
        "nodes": [hub, *neighbors],
        "edges": [{"source": hub["id"], "target": n["id"], "kind": "contains"} for n in neighbors],
        "metrics": {"top_hubs": []},
    }
    (tmp_path / "graph.json").write_text(json.dumps(graph), encoding="utf-8")
    with patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path):
        result = json.loads(atlas_graph(mode="explain", target="hub.py"))
    assert result["truncated"]["symbol"] == 3


def test_atlas_context_roundtrip_json(tmp_path):
    graph = {
        "nodes": [
            {
                "id": "file:pkg/a.py",
                "kind": "file",
                "label": "a.py",
                "file_path": "pkg/a.py",
                "degree": 0,
            }
        ],
        "edges": [],
        "metrics": {"top_hubs": []},
    }
    (tmp_path / "graph.json").write_text(json.dumps(graph), encoding="utf-8")
    manifest = MOCK_MANIFEST.model_copy(update={"files": {"pkg/a.py": "hash"}})
    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=manifest),
    ):
        raw = atlas_context(target="a.py", intent="understand")
    payload = json.loads(raw)
    assert payload["intent"] == "understand"
    assert payload["target"]["id"] == "file:pkg/a.py"
    assert set(payload["sections"]) == {"symbol", "layer", "neighbors", "brief_layer"}
    assert "budget" in payload


def test_atlas_status_includes_graph_availability_and_viewer_path(tmp_path):
    graph_path = tmp_path / "graph.json"
    graph_html = tmp_path / "graph.html"
    graph_path.write_text("{}", encoding="utf-8")
    graph_html.write_text("<html></html>", encoding="utf-8")

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch("codesteer_atlas.server.get_git_head_sha", return_value="sha_98765"),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
    ):
        result = json.loads(atlas_status())

    assert result["graph_available"] is True
    assert result["graph_viewer_path"] == str(graph_html.resolve())


# --- atlas_brief -----------------------------------------------------------


def _write_brief_fixture(index_dir: Path, git_head_sha="sha_12345"):
    """Grava um brief.json mínimo e válido no índice de teste."""
    index_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "brief_version": "1.0",
        "generated_at": "2026-08-04T16:17:48.499369+00:00",
        "index_version": "2.1.0",
        "git_head_sha": git_head_sha,
        "workspace_repo": "my-project",
        "source": {"graph_available": True, "import_edges": 0},
        "identity": {
            "repo": "my-project",
            "files": 3,
            "chunks": 10,
            "symbols": 4,
            "primary_language": "python",
            "doc_ratio": 0.33,
            "languages": [{"name": "python", "files": 2, "pct": 67}],
        },
        "layers": [
            {
                "path": "src/app",
                "role": "source",
                "files": 2,
                "languages": ["python"],
                "symbols": 4,
                "top": [{"p": "core.py", "sym": 4, "deg": 1}],
                "rank_basis": "symbols",
            }
        ],
        "layers_truncated": 0,
        "entrypoints": [
            {
                "file_path": "src/app/core.py",
                "symbol": "main",
                "kind": "console_script",
                "name": "demo",
                "confidence": "declared",
                "evidence": "pyproject.toml [project.scripts]",
            }
        ],
        "hubs": [{"id": "file:src/app/core.py", "label": "core.py", "kind": "file", "degree": 1}],
        "warnings": [],
    }
    (index_dir / "brief.json").write_text(json.dumps(payload), encoding="utf-8")


def test_atlas_brief_level_invalido_levanta_valueerror():
    """Apenas os níveis 0 e 1 existem na v1; qualquer outro é erro de parâmetro."""
    for level in (2, -1):
        try:
            atlas_brief(level=level)
        except ValueError as e:
            assert "level" in str(e)
        else:
            raise AssertionError(f"level={level} deveria levantar ValueError")


def test_atlas_brief_sem_indice_levanta_erro_acionavel(tmp_path):
    """Sem índice, o erro precisa dizer como criá-lo — é o único raise da tool."""
    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / ".code-index"),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=False),
    ):
        try:
            atlas_brief()
        except FileNotFoundError as e:
            assert "atlas_index" in str(e)
        else:
            raise AssertionError("deveria levantar FileNotFoundError")


def test_atlas_brief_le_brief_json_existente(tmp_path):
    """Com brief.json presente, a tool serve do arquivo sem recomputar."""
    index_dir = tmp_path / ".code-index"
    _write_brief_fixture(index_dir)

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.server.get_git_head_sha", return_value="sha_12345"),
    ):
        result = json.loads(atlas_brief(level=1))

    assert result["computed_at_query_time"] is False
    assert result["identity"]["repo"] == "my-project"
    assert result["entrypoints"][0]["confidence"] == "declared"
    assert result["is_stale"] is False


def test_atlas_brief_computa_sem_varrer_a_tabela(tmp_path):
    """
    O brief deriva de manifest + graph.json apenas. Uma varredura da tabela LanceDB
    tornaria o caminho de recomputação inviável em repositórios grandes.
    """
    index_dir = tmp_path / ".code-index"
    index_dir.mkdir(parents=True)

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch("codesteer_atlas.server.get_git_head_sha", return_value="sha_98765"),
        patch("codesteer_atlas.storage.StorageBackend.get_graph_projection") as mock_projection,
        patch("codesteer_atlas.storage.StorageBackend.get_symbols") as mock_symbols,
    ):
        result = json.loads(atlas_brief(level=1))

    assert not mock_projection.called
    assert not mock_symbols.called
    assert result["computed_at_query_time"] is True
    assert "brief_recomputed_at_query_time" in result["warnings"]


def test_atlas_brief_reporta_is_stale(tmp_path):
    """Staleness compara o SHA gravado no brief com o HEAD atual do workspace."""
    index_dir = tmp_path / ".code-index"
    _write_brief_fixture(index_dir, git_head_sha="sha_antigo")

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.server.get_git_head_sha", return_value="sha_novo"),
    ):
        result = json.loads(atlas_brief(level=1))

    assert result["is_stale"] is True
    assert result["stale_reason"] == "git_head_changed"
    assert "index_stale" in result["warnings"]


def test_atlas_brief_level0_e_subconjunto_de_level1(tmp_path):
    """Os dois níveis descrevem o mesmo projeto; o 0 apenas mostra menos campos."""
    index_dir = tmp_path / ".code-index"
    _write_brief_fixture(index_dir)

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.server.get_git_head_sha", return_value="sha_12345"),
    ):
        level0 = json.loads(atlas_brief(level=0))
        level1 = json.loads(atlas_brief(level=1))

    assert level0["identity"]["repo"] == level1["identity"]["repo"]
    assert level0["identity"]["files"] == level1["identity"]["files"]
    assert [layer["path"] for layer in level0["layers"]] == [
        layer["path"] for layer in level1["layers"]
    ]
    assert len(json.dumps(level0)) < len(json.dumps(level1))


def _search_with_outcome(outcome):
    """Roda `atlas_search` com um SearchOutcome fixo e devolve o payload decodificado."""
    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=outcome,
        ),
    ):
        return json.loads(atlas_search(query="how to run app", top_k=2))


_DEGRADED_RESULT = SearchResult(
    file_path="src/app.py",
    start_line=10,
    end_line=20,
    scope_type="function",
    scope_name="run",
    language="python",
    content="def run(): pass",
    score=0.15,
    repo="my-project",
)


def test_atlas_search_propagates_degradation_warnings():
    """Um braço quebrado precisa chegar ao agente como `warnings` no payload."""
    result = _search_with_outcome(
        SearchOutcome(results=[_DEGRADED_RESULT], warnings=["fts_unavailable"])
    )

    assert result["warnings"] == ["fts_unavailable"]
    # A degradação não some com os resultados que o braço saudável trouxe
    assert len(result["results"]) == 1


def test_atlas_search_deduplicates_and_sorts_warnings():
    """`warnings` é normalizado (sorted+set), mesmo padrão de `atlas_brief`."""
    result = _search_with_outcome(
        SearchOutcome(
            results=[],
            warnings=["fts_unavailable", "vector_search_unavailable", "fts_unavailable"],
        )
    )

    assert result["warnings"] == ["fts_unavailable", "vector_search_unavailable"]


def test_atlas_search_omits_warnings_when_healthy():
    """
    Ausência do campo é o sinal de busca híbrida completa — não pode virar
    `"warnings": []`, que o agente leria como ruído.
    """
    result = _search_with_outcome(SearchOutcome(results=[_DEGRADED_RESULT]))

    assert "warnings" not in result


def test_atlas_search_expoe_match_arms():
    """`match_arms` diz ao chamador se o acerto teve consenso entre braços ou veio de um só."""
    mock_results = [
        SearchResult(
            file_path="src/storage.py",
            start_line=1,
            end_line=20,
            scope_type="method",
            scope_name="StorageBackend.search_hybrid",
            language="python",
            content="def search_hybrid(self): pass",
            score=0.2,
            repo="my-project",
            match_arms=["vector", "fts"],
        )
    ]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result = json.loads(atlas_search(query="search_hyb", top_k=1))

    assert result["results"][0]["match_arms"] == ["vector", "fts"]


def test_atlas_search_repassa_structural_true_para_search_hybrid():
    """Opt-in por chamada: structural=True chega em search_hybrid."""
    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=[]),
        ) as mock_search,
    ):
        atlas_search(query="how to run app", top_k=2, structural=True)

    assert mock_search.call_args.kwargs["structural"] is True


def test_atlas_search_omite_structural_mantem_default_false():
    """Omitir o parâmetro não muda a superfície pública — default seguro."""
    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384
        ),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=[]),
        ) as mock_search,
    ):
        atlas_search(query="how to run app", top_k=2)

    assert mock_search.call_args.kwargs.get("structural") is False


def test_importar_server_nao_carrega_cross_encoder_nem_graph_json():
    """Princípio V: o import do servidor não dispara carga de CE nem leitura de graph.json."""
    script = (
        "import sys\n"
        "import codesteer_atlas.server  # noqa: F401\n"
        "assert 'codesteer_atlas.reranker' not in sys.modules\n"
        "assert 'fastembed.rerank.cross_encoder' not in sys.modules\n"
        "from codesteer_atlas.graph import _GRAPH_CACHE\n"
        "assert _GRAPH_CACHE.get('graph') is None\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout



# --- §3.3 / DECISÃO-005: resolution_coverage no atlas_status -------------------


def _patch_status(tmp_path):
    return (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch("codesteer_atlas.server.get_git_head_sha", return_value="sha_98765"),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
    )


def test_atlas_status_expoe_resolution_coverage_do_grafo(tmp_path):
    coverage = {
        "scip": [],
        "treesitter": ["go", "java"],
        "none": ["yaml"],
        "files_unresolved": 34,
    }
    (tmp_path / "graph.json").write_text(
        json.dumps({"nodes": [], "edges": [], "resolution_coverage": coverage}), encoding="utf-8"
    )

    patches = _patch_status(tmp_path)
    with patches[0], patches[1], patches[2], patches[3], patches[4]:
        result = json.loads(atlas_status())

    assert result["resolution_coverage"] == coverage


def test_atlas_status_reporta_unknown_em_indice_anterior_a_2_2_0(tmp_path):
    """
    Um grafo 2.1.0 não tem o bloco. Responder listas vazias se leria como
    "nada a resolver" — que é exatamente o índice antigo se apresentando como se
    tivesse resolução (Princípio VI).
    """
    (tmp_path / "graph.json").write_text(
        json.dumps({"nodes": [], "edges": [], "metrics": {}}), encoding="utf-8"
    )

    patches = _patch_status(tmp_path)
    with patches[0], patches[1], patches[2], patches[3], patches[4]:
        result = json.loads(atlas_status())

    assert result["resolution_coverage"] == {
        "status": "unknown",
        "reason": "index_version_below_2_2_0",
    }


def test_atlas_status_sem_graph_json_tambem_reporta_unknown(tmp_path):
    patches = _patch_status(tmp_path)
    with patches[0], patches[1], patches[2], patches[3], patches[4]:
        result = json.loads(atlas_status())

    assert result["resolution_coverage"]["status"] == "unknown"


def test_atlas_status_sem_indice_reporta_unknown_sem_listas_vazias(tmp_path):
    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=False),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
    ):
        result = json.loads(atlas_status())

    assert result["index_exists"] is False
    assert result["resolution_coverage"] == {
        "status": "unknown",
        "reason": "index_version_below_2_2_0",
    }


def test_atlas_status_com_graph_json_corrompido_degrada_para_unknown(tmp_path):
    (tmp_path / "graph.json").write_text("{ nao e json", encoding="utf-8")

    patches = _patch_status(tmp_path)
    with patches[0], patches[1], patches[2], patches[3], patches[4]:
        result = json.loads(atlas_status())

    assert result["resolution_coverage"]["status"] == "unknown"


# --- §3.1 / DECISÃO-004: watcher no startup e no status -----------------------


def test_atlas_status_expoe_estado_do_watcher(tmp_path, monkeypatch):
    """Princípio VI: o chamador sabe se o índice se mantém atualizado sozinho."""
    monkeypatch.setattr("codesteer_atlas.server.WATCH_STATE", "active")

    patches = _patch_status(tmp_path)
    with patches[0], patches[1], patches[2], patches[3], patches[4]:
        result = json.loads(atlas_status())

    assert result["watch"] == "active"


def test_atlas_status_sem_indice_tambem_expoe_watch(tmp_path, monkeypatch):
    monkeypatch.setattr("codesteer_atlas.server.WATCH_STATE", "unavailable")

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=False),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
    ):
        result = json.loads(atlas_status())

    assert result["watch"] == "unavailable"


def test_atlas_status_watch_default_e_disabled(tmp_path):
    """Importar o servidor não liga watcher nenhum: o default é `disabled`."""
    patches = _patch_status(tmp_path)
    with patches[0], patches[1], patches[2], patches[3], patches[4]:
        result = json.loads(atlas_status())

    assert result["watch"] == "disabled"


def test_atlas_status_docstring_documenta_os_quatro_estados_do_watch():
    doc = atlas_status.__doc__ or ""

    assert "`watch`" in doc
    for estado in ("active", "disabled", "unavailable", "failed"):
        assert f'"{estado}"' in doc


def test_importar_server_nao_carrega_watchdog_em_sys_modules():
    """Princípio V: `watchdog` é extra opcional e só entra na ativação do watcher."""
    script = (
        "import sys\n"
        "import codesteer_atlas.server  # noqa: F401\n"
        "assert 'watchdog' not in sys.modules, sorted(m for m in sys.modules if 'watch' in m)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_main_ativa_o_watcher_depois_do_reindex_de_startup(monkeypatch, tmp_path):
    monkeypatch.setattr("sys.argv", ["atlas-serve"])
    ordem = []

    with (
        patch(
            "codesteer_atlas.server._spawn_background_reindex",
            side_effect=lambda: ordem.append("reindex"),
        ),
        patch(
            "codesteer_atlas.server._start_watcher",
            side_effect=lambda: ordem.append("watcher"),
        ),
        patch("codesteer_atlas.server.app.run", side_effect=lambda: ordem.append("run")),
        patch("codesteer_atlas.server.resolve_index_dir", return_value=tmp_path / ".code-index"),
    ):
        main()

    assert ordem == ["reindex", "watcher", "run"]


def test_start_watcher_injeta_o_spawner_e_registra_o_estado(monkeypatch, tmp_path):
    """O callback injetado dispara o subprocesso — nunca `index_workspace`."""
    monkeypatch.setattr("codesteer_atlas.server.WATCH_STATE", "disabled")
    monkeypatch.setattr("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / ".code-index")
    capturado = {}

    def _fake_start(workspace_path, spawn, *args, **kwargs):
        capturado["workspace"] = workspace_path
        capturado["spawn"] = spawn
        return "active"

    with (
        patch("codesteer_atlas.server.start_watcher_if_enabled", side_effect=_fake_start),
        patch(
            "codesteer_atlas.server._spawn_index_subprocess",
            return_value={"status": "started", "pid": 42, "log_path": "x"},
        ) as mock_spawn,
        patch("codesteer_atlas.server.index_workspace") as mock_index,
    ):
        _start_watcher()
        capturado["spawn"]()

    from codesteer_atlas.server import WATCH_STATE

    assert WATCH_STATE == "active"
    assert capturado["workspace"] == tmp_path
    mock_spawn.assert_called_once_with(tmp_path, paths=None, full=False)
    mock_index.assert_not_called()


def test_start_watcher_sem_a_flag_mantem_disabled(monkeypatch, tmp_path):
    """Sem `ATLAS_WATCH`, o caminho de startup é o de hoje: nada é ativado, nada é logado."""
    monkeypatch.delenv("ATLAS_WATCH", raising=False)
    monkeypatch.setattr("codesteer_atlas.server.WATCH_STATE", "active")
    monkeypatch.setattr("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / ".code-index")

    _start_watcher()

    from codesteer_atlas.server import WATCH_STATE

    assert WATCH_STATE == "disabled"


def test_watch_spawn_reindex_loga_erro_sem_propagar(tmp_path, capsys):
    with patch(
        "codesteer_atlas.server._spawn_index_subprocess",
        return_value={"status": "error", "error": "Popen falhou", "log_path": "x"},
    ):
        _watch_spawn_reindex(tmp_path)

    err = capsys.readouterr().err
    assert "[atlas]" in err
    assert "Popen falhou" in err


# --- Fechamento do bloco S: a fase SCIP precisa aparecer na resposta ----------


def test_atlas_index_sync_expoe_scip_status_e_edges(tmp_path):
    """Princípio VI: `timeout`/`parse_failed`/`toolchain_missing` não podem ser silenciosos."""
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)

    mock_stats = IndexStats(
        files_processed=1,
        files_skipped_unchanged=0,
        files_removed=0,
        chunks_persisted=3,
        duration_s=0.1,
        git_head_sha="sha123",
        scip_status="timeout",
        scip_edges=0,
    )

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / ".code-index"),
        patch("codesteer_atlas.server.index_workspace", return_value=mock_stats),
    ):
        result = json.loads(
            atlas_index(workspace=str(workspace), paths=["src"], full=False, dry_run=False)
        )

    assert result["scip_status"] == "timeout"
    assert result["scip_edges"] == 0


def test_atlas_index_sync_expoe_scip_ok_com_arestas(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)

    mock_stats = IndexStats(
        files_processed=1,
        files_skipped_unchanged=0,
        files_removed=0,
        chunks_persisted=3,
        duration_s=0.1,
        git_head_sha="sha123",
        scip_status="ok",
        scip_edges=57,
    )

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / ".code-index"),
        patch("codesteer_atlas.server.index_workspace", return_value=mock_stats),
    ):
        result = json.loads(
            atlas_index(workspace=str(workspace), paths=["src"], full=False, dry_run=False)
        )

    assert result["scip_status"] == "ok"
    assert result["scip_edges"] == 57


def test_atlas_status_semantic_off_ausente_e_legado(tmp_path, monkeypatch):
    """Status distingue camada desligada/ausente de manifesto legado."""
    monkeypatch.delenv("ATLAS_SEMANTIC", raising=False)
    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.server._resolve_index_dir_via_roots"),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=False),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
    ):
        missing = json.loads(atlas_status())

    assert missing["semantic"] == {
        "enabled": False,
        "origin": None,
        "egress": None,
        "index": "absent",
        "index_reason": "index_missing",
        "last_generation": None,
    }

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.server._resolve_index_dir_via_roots"),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch("codesteer_atlas.server.get_git_head_sha", return_value="sha_98765"),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
    ):
        legacy = json.loads(atlas_status())

    assert legacy["semantic"]["enabled"] is False
    assert legacy["semantic"]["index"] == "legacy"
    assert legacy["semantic"]["index_reason"] == "index_version_below_2_3_0"


def test_atlas_status_semantic_ready_expoe_egress_sem_segredo(tmp_path, monkeypatch):
    """Status pronto informa egress descritivo sem expor a chave da API."""
    manifest = MOCK_MANIFEST.model_copy(update={"index_version": "2.3.0"})
    (tmp_path / "semantic.json").write_text(
        json.dumps(
            {
                "usable_purpose_count": 1,
                "last_generation": {"status": "ok", "semantic_generated": 1},
            }
        ),
        encoding="utf-8",
    )
    secret = "nao-vazar-esta-chave"
    monkeypatch.setenv("ATLAS_SEMANTIC", "1")
    monkeypatch.setenv("ATLAS_SEMANTIC_API_URL", "https://api.example.test/generate")
    monkeypatch.setenv("ATLAS_SEMANTIC_API_KEY", secret)

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.server._resolve_index_dir_via_roots"),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=manifest),
        patch("codesteer_atlas.server.get_git_head_sha", return_value="sha_98765"),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
    ):
        raw = atlas_status()
        result = json.loads(raw)

    assert result["semantic"]["enabled"] is True
    assert result["semantic"]["origin"] == "api"
    assert result["semantic"]["index"] == "ready"
    assert "endpoint de API" in result["semantic"]["egress"]
    assert secret not in raw


@pytest.mark.parametrize(
    ("sidecar_text", "expected_index", "expected_reason"),
    [
        (json.dumps({"usable_purpose_count": 0}), "absent", "no_prose"),
        ("{corrompido", "absent", "sidecar_unreadable"),
    ],
)
def test_atlas_status_semantic_23_sem_prosa_ou_sidecar_corrompido(
    tmp_path, monkeypatch, sidecar_text, expected_index, expected_reason
):
    manifest = MOCK_MANIFEST.model_copy(update={"index_version": "2.3.0"})
    (tmp_path / "semantic.json").write_text(sidecar_text, encoding="utf-8")
    monkeypatch.setenv("ATLAS_SEMANTIC", "1")
    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.server._resolve_index_dir_via_roots"),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=manifest),
        patch("codesteer_atlas.server.get_git_head_sha", return_value="sha_98765"),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
    ):
        result = json.loads(atlas_status())

    assert result["semantic"]["index"] == expected_index
    assert result["semantic"]["index_reason"] == expected_reason


def _server_stats():
    return SimpleNamespace(
        files_processed=1,
        files_failed=0,
        files_scanned=1,
        files_eligible=1,
        files_skipped_unchanged=0,
        files_removed=0,
        chunks_persisted=1,
        chunks_generated=1,
        duration_s=0.01,
        git_head_sha="sha",
        phase_durations_s={},
        graph_strategy="full",
        graph_nodes=1,
        graph_edges=0,
        graph_bytes=1,
        graph_html_bytes=1,
        scip_status="disabled",
        scip_edges=0,
        git_history_status="unavailable",
        git_history_commits=0,
        git_history_touches=0,
        brief_status="full",
        brief_bytes=1,
        brief_layers=1,
        brief_entrypoints=0,
        semantic_status="disabled",
        semantic_generated=0,
        semantic_reused=0,
        semantic_file_generated=0,
        semantic_file_reused=0,
        semantic_layer_generated=0,
        semantic_layer_reused=0,
        semantic_origin=None,
        semantic_egress=None,
        skipped_reason=None,
    )


def test_atlas_index_sync_propaga_ctx_e_async_nao_chama_nucleo(tmp_path):
    """Somente o caminho síncrono entrega ctx ao núcleo; full usa subprocesso."""
    ctx = object()
    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.server._resolve_index_dir_via_roots"),
        patch("codesteer_atlas.server.index_workspace", return_value=_server_stats()) as indexer,
    ):
        sync = json.loads(
            atlas_index(workspace=str(tmp_path), paths=["src"], full=False, ctx=ctx)
        )

    assert sync["files_processed"] == 1
    assert indexer.call_args.kwargs["ctx"] is ctx

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.server._resolve_index_dir_via_roots"),
        patch(
            "codesteer_atlas.server._spawn_index_subprocess",
            return_value={"status": "started", "pid": 42, "log_path": "run.log"},
        ) as spawn,
        patch("codesteer_atlas.server.index_workspace") as indexer,
    ):
        async_result = json.loads(
            atlas_index(workspace=str(tmp_path), paths=["src"], full=True, ctx=ctx)
        )

    assert async_result["status"] == "started"
    indexer.assert_not_called()
    spawn.assert_called_once_with(tmp_path.resolve(), ["src"], True)


def test_cli_e_watcher_delegam_sem_ctx_e_com_assinatura_exata(tmp_path):
    """Superfícies sem contexto não conseguem serializar ou encaminhar ``ctx``."""
    from click.testing import CliRunner

    from codesteer_atlas.indexer import cli

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    index_dir = tmp_path / "index"
    with patch(
        "codesteer_atlas.indexer.index_workspace", return_value=_server_stats()
    ) as cli_indexer:
        result = CliRunner().invoke(
            cli,
            [
                "--workspace",
                str(workspace),
                "--index-dir",
                str(index_dir),
                "--paths",
                "src",
                "--full",
                "--quiet",
            ],
        )

    assert result.exit_code == 0, result.output
    cli_indexer.assert_called_once_with(
        workspace.resolve(),
        index_dir.resolve(),
        paths=["src"],
        full=True,
        report_progress=False,
    )

    with (
        patch("codesteer_atlas.server._index_needs_full_conversion", return_value=False),
        patch(
            "codesteer_atlas.server._spawn_index_subprocess",
            return_value={"status": "started", "pid": 42, "log_path": "run.log"},
        ) as watcher_spawn,
    ):
        _watch_spawn_reindex(workspace)

    watcher_spawn.assert_called_once_with(workspace, paths=None, full=False)


def test_atlas_index_sync_exercita_ctx_sample_e_mantem_stdout_limpo(tmp_path, monkeypatch, capsys):
    """A superfície sync chama sampling; o caminho full continua subprocessado."""
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")

    class FakeContext:
        def __init__(self):
            self.calls = []

        def sample(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(text="propósito via sampling", result="auxiliar")

    ctx = FakeContext()
    monkeypatch.setenv("ATLAS_SEMANTIC", "1")
    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path / "index"),
        patch("codesteer_atlas.server._resolve_index_dir_via_roots"),
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode", side_effect=lambda texts, **_kwargs: [[0.1] * 384 for _ in texts]),
        patch("codesteer_atlas.indexer.get_git_head_sha", return_value="sha"),
    ):
        result = json.loads(
            atlas_index(workspace=str(workspace), paths=["src"], full=False, ctx=ctx)
        )

    assert ctx.calls
    assert result["semantic_status"] in {"ok", "partial"}
    assert result["semantic_origins"] == ["sampling"]
    assert capsys.readouterr().out == ""


def test_atlas_search_semantic_warning_nao_vaza_para_stdout(capsys):
    """Warning do braço semântico chega no JSON sem contaminar o stdout MCP."""
    result = _search_with_outcome(
        SearchOutcome(results=[_DEGRADED_RESULT], warnings=["semantic_arm_unavailable"])
    )
    captured = capsys.readouterr()

    assert result["warnings"] == ["semantic_arm_unavailable"]
    assert captured.out == ""


# ─────────────────────────────────────────────────────────────────────────────
# F5.1 — superfície MCP da camada histórica
# ─────────────────────────────────────────────────────────────────────────────


def _commit_result(sha="a" * 40):
    from codesteer_atlas.models import CommitRecord

    return SearchResult(
        file_path="",
        start_line=0,
        end_line=0,
        scope_type="",
        scope_name="",
        language="git",
        content="feat: ajusta run\n\nDetalhe da mudança.",
        score=0.02,
        repo="my-project",
        type="commit",
        match_arms=["vector", "fts"],
        commit=CommitRecord(
            id=sha,
            repo="my-project",
            subject="feat: ajusta run",
            body="Detalhe da mudança.",
            authored_at="2026-08-30T12:00:00+00:00",
            committed_at="2026-08-30T12:05:00+00:00",
            files_touched=["src/app.py"],
            is_revert=False,
            reverted_commit_id=None,
        ),
    )


def _search_server_patches(outcome):
    return (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384),
        patch("codesteer_atlas.storage.StorageBackend.search_hybrid", return_value=outcome),
    )


def test_atlas_search_serializa_commit_sem_linhas_de_codigo():
    """RF06: resultado histórico é tipado e não finge ser uma localização de símbolo."""
    outcome = SearchOutcome(results=[_commit_result()])
    exists, manifest, encode, search = _search_server_patches(outcome)

    with exists, manifest, encode, search:
        result = json.loads(atlas_search(query="ajusta run", include_content=True))

    item = result["results"][0]
    assert item["type"] == "commit"
    assert item["language"] == "git"
    assert item["commit"]["id"] == "a" * 40
    assert item["commit"]["files_touched"] == ["src/app.py"]
    assert "file_path" not in item and "lines" not in item and "symbol" not in item
    assert item["content"].startswith("feat: ajusta run")
    assert "graph" not in item["match_arms"]


def test_atlas_search_commit_sem_include_content_omite_a_mensagem():
    """`include_content` continua governando o conteúdo, inclusive o histórico."""
    outcome = SearchOutcome(results=[_commit_result()])
    exists, manifest, encode, search = _search_server_patches(outcome)

    with exists, manifest, encode, search:
        result = json.loads(atlas_search(query="ajusta run"))

    assert "content" not in result["results"][0]
    assert result["results"][0]["commit"]["subject"] == "feat: ajusta run"


def test_atlas_search_declara_git_history_unavailable():
    """Princípio VI: a degradação da camada histórica chega ao chamador."""
    outcome = SearchOutcome(results=[], warnings=["git_history_unavailable"])
    exists, manifest, encode, search = _search_server_patches(outcome)

    with exists, manifest, encode, search:
        result = json.loads(atlas_search(query="ajusta run"))

    assert result["warnings"] == ["git_history_unavailable"]


def test_atlas_context_debug_entrega_lookup_e_estado_historico(tmp_path):
    """O servidor só serializa: quem projeta `recent_history` é o context."""
    capturado = {}

    def _fake_build_context(graph, **kwargs):
        capturado.update(kwargs)
        return {"target": {"id": "sym:src/app.py#run"}, "intent": "debug", "sections": {}}

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch(
            "codesteer_atlas.storage.StorageBackend.get_history_state",
            return_value={"state": "ok", "commits": 3},
        ),
        patch("codesteer_atlas.server.load_graph", return_value={"nodes": [], "edges": []}),
        patch("codesteer_atlas.server.load_brief", return_value=None),
        patch("codesteer_atlas.server.load_semantic_sidecar", return_value=None),
        patch("codesteer_atlas.server.build_context", side_effect=_fake_build_context),
    ):
        json.loads(atlas_context(target="run", intent="debug"))

    assert capturado["history_state"] == {"state": "ok", "commits": 3}
    assert capturado["history_lookup"].__name__ == "lookup_commits"


# ---------------------------------------------------------------------------
# Observabilidade de tokens por consulta (plano observabilidade-tokens-consultas)
# V4-V10: teto search, budget nas quatro tools, eventos e status.
# ---------------------------------------------------------------------------


def _mock_result(content: str, symbol: str) -> SearchResult:
    return SearchResult(
        file_path=f"src/{symbol}.py",
        start_line=1,
        end_line=10,
        scope_type="function",
        scope_name=symbol,
        language="python",
        content=content,
        score=0.1,
        repo="my-project",
    )


def test_atlas_search_truncates_tail_when_over_response_budget():
    """V4: search com conteúdo grande corta resultados inteiros da cauda."""
    big_content = "x" * 3000
    mock_results = [_mock_result(big_content, f"fn{i}") for i in range(20)]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result_json = atlas_search(query="fn", top_k=20, include_content=True)

    result = json.loads(result_json)
    assert len(result["results"]) < 20
    assert result["truncated"]["results"] > 0
    assert "truncated_for_budget" in result["warnings"]
    assert "budget" in result
    assert len(result_json) <= 24000
    assert len(result_json.encode("utf-8")) <= 24000
    # Ordem e identidade dos sobreviventes preservadas (cauda cortada, não a cabeça)
    survivors = [r["symbol"] for r in result["results"]]
    assert survivors == [f"fn{i}" for i in range(len(survivors))]


def test_atlas_search_first_hit_too_big_returns_explicit_empty_not_no_match():
    """V5: quando nem o primeiro hit cabe, results=[] mas truncated.results > 0."""
    huge_content = "y" * 100000
    mock_results = [_mock_result(huge_content, "only")]

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result_json = atlas_search(query="only", top_k=5, include_content=True)

    result = json.loads(result_json)
    assert result["results"] == []
    assert result["truncated"]["results"] == 1
    assert "truncated_for_budget" in result["warnings"]


def test_atlas_search_no_hits_has_no_truncated_key():
    """Contraponto de V5: ausência real de hits não carrega `truncated`."""
    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=[]),
        ),
    ):
        result_json = atlas_search(query="nada aqui", top_k=5)

    result = json.loads(result_json)
    assert result["results"] == []
    assert "truncated" not in result


def test_atlas_graph_hubs_response_has_budget_block(tmp_path):
    graph = {
        "nodes": [{"id": "file:a.py", "kind": "file", "label": "a.py", "file_path": "a.py", "degree": 1}],
        "edges": [],
        "metrics": {"top_hubs": [{"id": "file:a.py", "degree": 1}]},
    }
    (tmp_path / "graph.json").write_text(json.dumps(graph), encoding="utf-8")
    with patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path):
        result = json.loads(atlas_graph(mode="hubs"))
    assert result["budget"]["mode"] in ("tokenizer_exact", "byte_bpe_upper_bound")
    assert result["budget"]["max_chars"] == GRAPH_RESPONSE_MAX_CHARS
    assert result["budget"]["used_chars"] == len(json.dumps(result, separators=(",", ":"), ensure_ascii=False))


def test_atlas_brief_response_has_budget_block(tmp_path):
    manifest = MOCK_MANIFEST.model_copy(update={"files": {"a.py": "hash"}})
    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=manifest),
        patch("codesteer_atlas.server.get_git_head_sha", return_value=None),
    ):
        result = json.loads(atlas_brief(level=0))
    assert "budget" in result
    assert result["budget"]["max_chars"] == BRIEF_LEVEL0_MAX_CHARS


def test_atlas_context_response_has_canonical_budget_block(tmp_path):
    graph = {
        "nodes": [{"id": "file:pkg/a.py", "kind": "file", "label": "a.py", "file_path": "pkg/a.py", "degree": 0}],
        "edges": [],
        "metrics": {"top_hubs": []},
    }
    (tmp_path / "graph.json").write_text(json.dumps(graph), encoding="utf-8")
    manifest = MOCK_MANIFEST.model_copy(update={"files": {"pkg/a.py": "hash"}})
    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=manifest),
    ):
        raw = atlas_context(target="a.py", intent="understand")
    payload = json.loads(raw)
    assert payload["budget"]["mode"] in ("tokenizer_exact", "byte_bpe_upper_bound")
    assert "max_bytes" in payload["budget"]


def test_atlas_status_omits_observability_block_when_disabled(monkeypatch):
    monkeypatch.delenv("ATLAS_OBSERVABILITY", raising=False)
    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=False),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
    ):
        result = json.loads(atlas_status())
    assert "observability" not in result


def test_atlas_status_includes_observability_block_when_enabled(monkeypatch):
    from codesteer_atlas import observability as obs

    monkeypatch.setenv("ATLAS_OBSERVABILITY", "1")
    obs.reset_observability_state_for_tests()
    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=False),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
    ):
        result = json.loads(atlas_status())
    assert result["observability"]["enabled"] is True
    assert "dropped_events" in result["observability"]
    assert "last_by_tool" in result["observability"]
    obs.reset_observability_state_for_tests()


def test_atlas_search_records_success_event_when_enabled(tmp_path, monkeypatch):
    from codesteer_atlas import observability as obs

    monkeypatch.setenv("ATLAS_OBSERVABILITY", "1")
    monkeypatch.delenv("ATLAS_TOKENIZER_PATH", raising=False)
    obs.reset_token_counter_for_tests()
    obs.reset_observability_state_for_tests()
    mock_results = [_mock_result("def run(): pass", "run")]

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        result_json = atlas_search(query="run", top_k=5)

    status = obs.get_observability_status()
    event = status["last_by_tool"]["atlas_search"]
    assert event["outcome"] == "success"
    assert event["response_chars"] == len(result_json)
    assert event["top_k"] == 5
    assert event["results_returned"] == 1
    assert event["response_tokens"] == obs.count_tokens(result_json).tokens
    assert event["estimated_tokens"] is None
    assert event["tokenizer_source"] == "bundled"
    assert event["tokenizer_name"] == obs.BUNDLED_TOKENIZER_NAME
    assert event["tokenizer_revision"] == obs.BUNDLED_TOKENIZER_REVISION
    assert event["tokenizer_sha256"] == obs.BUNDLED_TOKENIZER_SHA256
    persisted = json.loads((tmp_path / "observability" / "events.jsonl").read_text())
    assert persisted == event
    obs.reset_observability_state_for_tests()


def test_atlas_search_records_error_event_and_preserves_exception(tmp_path, monkeypatch):
    from codesteer_atlas import observability as obs

    monkeypatch.setenv("ATLAS_OBSERVABILITY", "1")
    obs.reset_observability_state_for_tests()

    with patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path), pytest.raises(ValueError):
        atlas_search(query="")  # query vazia: erro de validação, antes de tocar o índice

    status = obs.get_observability_status()
    event = status["last_by_tool"]["atlas_search"]
    assert event["outcome"] == "error"
    assert event["error_class"] == "ValueError"
    assert event["response_chars"] is None
    obs.reset_observability_state_for_tests()


def test_atlas_search_disabled_records_nothing(tmp_path, monkeypatch):
    from codesteer_atlas import observability as obs

    monkeypatch.delenv("ATLAS_OBSERVABILITY", raising=False)
    obs.reset_observability_state_for_tests()
    mock_results = [_mock_result("def run(): pass", "run")]

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=mock_results),
        ),
    ):
        atlas_search(query="run", top_k=5)

    assert not (tmp_path / "observability").exists()
    status = obs.get_observability_status()
    assert status["last_by_tool"] == {}


def _write_minimal_index_fixture(index_dir):
    """
    Índice mínimo (sem LanceDB real/embeddings) suficiente para `atlas_status`
    e `atlas_graph` responderem via stdio real (V10) — não exercita
    `atlas_search` (que exigiria o modelo ONNX carregado no subprocesso).
    """
    index_dir.mkdir(parents=True, exist_ok=True)
    (index_dir / "lancedb").mkdir(parents=True, exist_ok=True)
    manifest = {
        "total_chunks": 1,
        "repos_indexed": ["fixture"],
        "embedding_model": "sentence-transformers/all-MiniLM-L6-v2",
        "embedding_dim": 384,
        "embedding_backend": "fastembed",
        "storage_backend": "lancedb",
        "last_indexed_at": "2026-09-05T00:00:00+00:00",
        "git_head_sha": None,
        "languages_indexed": ["python"],
        "index_version": "2.3.0",
        "files": {"a.py": "hash"},
    }
    (index_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    graph = {
        "nodes": [{"id": "file:a.py", "kind": "file", "label": "a.py", "file_path": "a.py", "degree": 0}],
        "edges": [],
        "metrics": {"node_count": 1, "edge_count": 0, "top_hubs": []},
    }
    (index_dir / "graph.json").write_text(json.dumps(graph), encoding="utf-8")


def test_stdio_roundtrip_atlas_status_and_graph_with_observability(tmp_path):
    """
    V10: FastMCP Client + StdioTransport contra o servidor deste checkout,
    iniciado como subprocesso real. Prova que stdout carrega só JSON-RPC
    (senão o Client não conseguiria parsear a resposta) e que o conteúdo
    textual corresponde à medição registrada em `atlas_status.observability`.
    """
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    index_dir = tmp_path / ".code-index"
    _write_minimal_index_fixture(index_dir)

    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root / "src")
    env["ATLAS_OBSERVABILITY"] = "1"
    env.setdefault("RUST_LOG", "off")
    env.setdefault("LANCE_LOG", "off")

    transport = StdioTransport(
        command=sys.executable,
        args=["-m", "codesteer_atlas.server", "--index-dir", str(index_dir)],
        env=env,
        cwd=str(tmp_path),
    )

    async def _run():
        async with Client(transport) as client:
            status_result = await client.call_tool("atlas_status", {})
            status_text = status_result.content[0].text
            status = json.loads(status_text)
            assert status["index_exists"] is True

            graph_result = await client.call_tool("atlas_graph", {"mode": "hubs"})
            graph_text = graph_result.content[0].text
            graph_payload = json.loads(graph_text)
            assert graph_payload["mode"] == "hubs"
            assert "budget" in graph_payload

            # Round-trip: o evento registrado mede a MESMA string devolvida.
            status_after = json.loads((await client.call_tool("atlas_status", {})).content[0].text)
            last_event = status_after["observability"]["last_by_tool"]["atlas_graph"]
            assert last_event["response_chars"] == len(graph_text)
            assert last_event["outcome"] == "success"

    asyncio.run(asyncio.wait_for(_run(), timeout=60))


def _relevance_cost_lines(err: str):
    lines = []
    for line in err.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if payload.get("event") == "relevance_cost":
            lines.append(payload)
    return lines


def test_atlas_search_emite_uma_linha_de_custo_mesmo_com_query_invalida(capsys):
    with pytest.raises(ValueError):
        atlas_search(query="")
    lines = _relevance_cost_lines(capsys.readouterr().err)
    assert len(lines) == 1
    assert lines[0]["cost_status"] == "not_incurred"
    assert lines[0]["request_count"] == 0
    assert lines[0]["cost_usd"] == 0.0


def test_atlas_search_indice_ausente_emite_custo_zero(tmp_path, monkeypatch, capsys):
    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.server._resolve_index_dir_via_roots"),
        pytest.raises(FileNotFoundError),
    ):
        atlas_search(query="run")
    lines = _relevance_cost_lines(capsys.readouterr().err)
    assert len(lines) == 1
    assert lines[0]["cost_status"] == "not_incurred"


def test_atlas_search_stdout_limpo_com_linha_de_custo_no_stderr(capsys):
    result = _search_with_outcome(SearchOutcome(results=[_DEGRADED_RESULT]))
    captured = capsys.readouterr()
    assert captured.out == ""
    assert result["results"]
    lines = _relevance_cost_lines(captured.err)
    assert len(lines) == 1


def test_atlas_search_preserva_custo_em_erro_posterior(tmp_path, monkeypatch, capsys):
    def fake_search(*_args, **kwargs):
        usage = kwargs["relevance_usage"]
        usage.status = "success"
        usage.request_count = 1
        usage.cost_status = "reported"
        usage.cost_usd = 0.25
        return SearchOutcome(results=[_mock_result("def run(): pass", "run")], relevance_usage=usage)

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384),
        patch("codesteer_atlas.storage.StorageBackend.search_hybrid", side_effect=fake_search),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError),
    ):
        atlas_search(query="run")
    lines = _relevance_cost_lines(capsys.readouterr().err)
    assert len(lines) == 1
    assert lines[0]["cost_status"] == "reported"
    assert lines[0]["cost_usd"] == 0.25


def test_atlas_search_concorrente_nao_mistura_ledgers(capsys):
    import threading

    def fake_search(*_args, **kwargs):
        usage = kwargs["relevance_usage"]
        usage.search_id = usage.search_id
        return SearchOutcome(results=[_mock_result("x", "run")], relevance_usage=usage)

    with (
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384),
        patch("codesteer_atlas.storage.StorageBackend.search_hybrid", side_effect=fake_search),
    ):
        threads = [
            threading.Thread(target=lambda: atlas_search(query="run")),
            threading.Thread(target=lambda: atlas_search(query="run")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    ids = [line["search_id"] for line in _relevance_cost_lines(capsys.readouterr().err)]
    assert len(ids) == 2
    assert ids[0] != ids[1]


def test_atlas_status_relevance_sem_rede_nem_segredo(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_RELEVANCE", "1")
    monkeypatch.setenv("ATLAS_SEMANTIC_API_URL", "https://openrouter.ai/api/v1/chat/completions")
    monkeypatch.setenv("ATLAS_SEMANTIC_API_KEY", "sk-or-v1-secret")
    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.server._resolve_index_dir_via_roots"),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=False),
        patch("codesteer_atlas.server.is_reindex_locked", return_value=False),
    ):
        payload = json.loads(atlas_status())
    dumped = json.dumps(payload)
    assert "sk-or-v1-secret" not in dumped
    assert payload["relevance"]["enabled"] is True
    assert payload["relevance"]["configured"] is True
    assert payload["relevance"]["provider"] == "openrouter"


def test_observabilidade_on_nao_duplica_evento_de_custo(tmp_path, monkeypatch):
    from codesteer_atlas import observability as obs

    monkeypatch.setenv("ATLAS_OBSERVABILITY", "1")
    obs.reset_observability_state_for_tests()
    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", tmp_path),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.storage.StorageBackend.get_manifest", return_value=MOCK_MANIFEST),
        patch("codesteer_atlas.embeddings.EmbeddingEngine.encode_single", return_value=[0.0] * 384),
        patch(
            "codesteer_atlas.storage.StorageBackend.search_hybrid",
            return_value=SearchOutcome(results=[_mock_result("def run(): pass", "run")]),
        ),
    ):
        atlas_search(query="run", top_k=5)
    events_path = tmp_path / "observability" / "events.jsonl"
    lines = events_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["tool"] == "atlas_search"
    assert "relevance_usage" in event
    obs.reset_observability_state_for_tests()


def test_atlas_status_stale_reasons_pending_cap_and_sessions(tmp_path, monkeypatch):
    """`get_status_data` combina head_moved, watcher_pending e working_tree_dirty com cap de 20."""
    from codesteer_atlas import server

    index_dir = tmp_path / ".code-index"
    index_dir.mkdir()
    monkeypatch.setattr(server, "INDEX_DIR_PATH", index_dir)
    monkeypatch.setattr(server, "_index_workspace_root", lambda: tmp_path)
    monkeypatch.setattr(server, "get_git_head_sha", lambda _ws: "new-sha")
    monkeypatch.setattr(
        server,
        "get_active_pending_files",
        lambda _idx, limit=None: [f"src/w_{i:02d}.py" for i in range(15)],
    )
    monkeypatch.setattr(
        server,
        "get_dirty_indexed_files",
        lambda _ws, _files, limit=None: [f"src/d_{i:02d}.py" for i in range(10)],
    )
    monkeypatch.setattr(server, "count_active_sessions", lambda _idx: 2)
    monkeypatch.setattr(server.StorageBackend, "exists", lambda self: True)
    monkeypatch.setattr(server.StorageBackend, "get_manifest", lambda self: MOCK_MANIFEST)

    status = server.get_status_data()
    assert status["is_stale"] is True
    assert status["stale_reasons"] == ["head_moved", "watcher_pending", "working_tree_dirty"]
    assert status["pending_files_count"] == 25
    assert len(status["pending_files"]) == 20
    assert status["active_sessions"] == 2


def test_spawn_background_reindex_respects_cross_process_debounce(tmp_path, capsys):
    """`.reindex.last` recente impede disparo duplicado entre sessões."""
    from codesteer_atlas import server
    from codesteer_atlas.session_cache import record_background_reindex

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    index_dir = workspace / ".code-index"
    index_dir.mkdir()
    record_background_reindex(index_dir)

    with (
        patch("codesteer_atlas.server.INDEX_DIR_PATH", index_dir),
        patch("codesteer_atlas.storage.StorageBackend.exists", return_value=True),
        patch("codesteer_atlas.server._index_workspace_root", return_value=workspace),
        patch("codesteer_atlas.server._index_needs_full_conversion", return_value=False),
        patch("codesteer_atlas.server.subprocess.Popen") as mock_popen,
    ):
        server._spawn_background_reindex()

    mock_popen.assert_not_called()
    assert "outra sessão" in capsys.readouterr().err
