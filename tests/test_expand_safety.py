"""Testes de segurança de contexto e expansão adaptativa (expand_helpers + integração)."""

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import eval_search  # noqa: E402

from codesteer_atlas import context as ctxmod  # noqa: E402
from codesteer_atlas.config import (  # noqa: E402
    CONTEXT_POLYMORPHIC_LIMIT,
    EXPAND_SKELETON_ENV_FLAG,
    SECRET_REDACTION_MARKER,
)
from codesteer_atlas.context import build_context  # noqa: E402
from codesteer_atlas.context_optimization import decode_expand_ref  # noqa: E402
from codesteer_atlas.expand_helpers import (  # noqa: E402
    build_drift_notice,
    detect_polymorphic_boundaries,
    expand_skeleton_enabled,
    is_sensitive_config_path,
    redact_secrets,
    skeletonize_long_function,
    window_around_lines,
)
from codesteer_atlas.graph import _clear_graph_cache, load_graph  # noqa: E402
from codesteer_atlas.models import IndexManifest  # noqa: E402
from codesteer_atlas.response_budget import ResponseBudget  # noqa: E402


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("ATLAS_OBSERVABILITY", "0")
    return eval_search._import_server_and_restore_console()


def _fixture_source(tmp_path: Path, rel_path: str, content: str, *, scope_type: str = "function"):
    path = tmp_path / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8"))
    lines = content.splitlines()
    chunk = {
        "chunk_id": "b" * 16,
        "repo": "demo",
        "file_path": rel_path,
        "start_line": 1,
        "end_line": max(1, len(lines)),
        "scope_name": "long_op",
        "scope_type": scope_type,
        "content": "summary",
    }
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    storage = MagicMock()
    storage.get_chunk_by_id.return_value = chunk
    storage.get_manifest.return_value = SimpleNamespace(files={rel_path: digest})
    storage.get_chunks_in_range.return_value = []
    return storage, chunk, digest


def _make_manifest(files):
    return IndexManifest(
        total_chunks=len(files),
        repos_indexed=["demo"],
        embedding_model="sentence-transformers/all-MiniLM-L6-v2",
        embedding_dim=384,
        last_indexed_at="2026-12-29T00:00:00+00:00",
        git_head_sha="abc1234",
        languages_indexed=["python"],
        index_version="2.3.0",
        files={path: "hash" for path in files},
    )


def _load_graph_payload(tmp_path: Path, nodes: list[dict], edges: list[dict]) -> dict:
    _clear_graph_cache()
    payload = {
        "nodes": nodes,
        "edges": edges,
        "metrics": {"node_count": len(nodes), "edge_count": len(edges), "top_hubs": []},
    }
    (tmp_path / "graph.json").write_text(json.dumps(payload), encoding="utf-8")
    return load_graph(tmp_path)


# ─────────────────────────────────────────────────────────────────────────────
# expand_helpers — flags e sensibilidade de caminhos
# ─────────────────────────────────────────────────────────────────────────────


def test_expand_skeleton_enabled_defaults_and_overrides(capsys):
    assert expand_skeleton_enabled({}) is True
    assert expand_skeleton_enabled({EXPAND_SKELETON_ENV_FLAG: "1"}) is True
    assert expand_skeleton_enabled({EXPAND_SKELETON_ENV_FLAG: "true"}) is True
    assert expand_skeleton_enabled({EXPAND_SKELETON_ENV_FLAG: "0"}) is False
    assert expand_skeleton_enabled({EXPAND_SKELETON_ENV_FLAG: "FALSE"}) is False
    assert expand_skeleton_enabled({EXPAND_SKELETON_ENV_FLAG: "maybe"}) is True
    assert "AVISO" in capsys.readouterr().err


@pytest.mark.parametrize(
    "path,expected",
    [
        (".env", True),
        ("app/.env.local", True),
        (".env.production", True),
        (".env.example", False),
        (".env.sample", False),
        ("deploy/.env.template", False),
        ("secrets.yaml", True),
        ("secrets/app.yaml", True),
        ("credentials.json", True),
        ("credentials/prod.json", True),
        ("secrets/.env.example", False),
        ("certs/server.pem", True),
        ("certs\\private.key", True),
        ("bundle.p12", True),
        ("config.yaml", True),
        ("config_prod.toml", True),
        ("config.ini", True),
        ("config.yml", True),
        ("config.json", True),
        ("src/app.py", False),
        ("src/config.py", False),
        ("", False),
        ("dir/", False),
    ],
)
def test_is_sensitive_config_path(path, expected):
    assert is_sensitive_config_path(path) is expected


# ─────────────────────────────────────────────────────────────────────────────
# expand_helpers — redação de segredos
# ─────────────────────────────────────────────────────────────────────────────


def test_redact_secrets_high_confidence_tokens_even_in_code():
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA123456\n-----END RSA PRIVATE KEY-----"
    aws_key = "AKIA" + "0123456789ABCDEF"
    gh_token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    gh_pat = "github_pat_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    sk_token = "sk-" + "abcdefghijklmnopqrstuvwxyz1234"
    slack = "xoxb-" + "1234567890-abcdef"
    bearer = "Bearer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload"
    text = "\n".join([pem, aws_key, gh_token, gh_pat, sk_token, slack, bearer])

    redacted, count = redact_secrets(text, "src/client.py")
    assert count == 7
    assert "MIIEowIBAAKCAQEA" not in redacted
    assert aws_key not in redacted
    assert gh_token not in redacted
    assert gh_pat not in redacted
    assert sk_token not in redacted
    assert slack not in redacted
    assert f"Bearer {SECRET_REDACTION_MARKER}" in redacted

    # Idempotência: segunda passada não incrementa contagem.
    again, count_again = redact_secrets(redacted, "src/client.py")
    assert again == redacted
    assert count_again == 0


def test_redact_secrets_sensitive_config_assignments():
    env_text = "\n".join(
        [
            'PASSWORD="super-secret-password"',
            "API_KEY=real_live_key_987654",
            "client_secret = 'xyz987secretvalue'",
            'EMPTY_PASSWORD=""',
            "PASSWD=${DB_PASS}",
            "SECRET=<placeholder>",
            'ACCESS_TOKEN="your_api_key"',
            "AUTH_TOKEN=os.environ['AUTH_TOKEN']",
            "PRIVATE_KEY=none",
            "API_KEY_NAME=primary_key",
            "SAFE_FLAG=enabled",
        ]
    )
    redacted, count = redact_secrets(env_text, ".env.production")
    assert count == 3
    assert f'PASSWORD="{SECRET_REDACTION_MARKER}"' in redacted
    assert f"API_KEY={SECRET_REDACTION_MARKER}" in redacted
    assert f"client_secret = '{SECRET_REDACTION_MARKER}'" in redacted
    assert 'EMPTY_PASSWORD=""' in redacted
    assert "PASSWD=${DB_PASS}" in redacted
    assert "SECRET=<placeholder>" in redacted
    assert 'ACCESS_TOKEN="your_api_key"' in redacted
    assert "AUTH_TOKEN=os.environ['AUTH_TOKEN']" in redacted
    assert "PRIVATE_KEY=none" in redacted
    assert "API_KEY_NAME=primary_key" in redacted
    assert "SAFE_FLAG=enabled" in redacted


def test_redact_secrets_no_redos_and_preserves_multiline_count():
    import time

    adversarial = "-----BEGIN PRIVATE KEY-----" * 1000
    t0 = time.perf_counter()
    redacted, count = redact_secrets(adversarial, "src/key.py")
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 50
    assert count == 1
    assert "BEGIN PRIVATE KEY" not in redacted

    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nPRIVATE_BODY_PAYLOAD\n-----END RSA PRIVATE KEY-----"
    redacted_pem, count_pem = redact_secrets(pem, "src/key.py")
    assert count_pem == 1
    assert redacted_pem.count("\n") == pem.count("\n")
    assert "MIIEow" not in redacted_pem
    assert "PRIVATE_BODY_PAYLOAD" not in redacted_pem


def test_redact_secrets_escaped_quotes_and_prefixed_keys():
    cfg = "\n".join(
        [
            '{"secret": "foo\\"BAR_REAL_SECRET"}',
            "OPENAI_API_KEY=real_openai_val",
            "DB_PASSWORD=real_db_pass",
            'apiKey: "camel_secret_val"',
            'clientSecret: "camel_client_secret"',
            "OPENAI_API_KEY=${OPENAI_API_KEY}",
            'db_password: "your_password"',
            'API_KEY_NAME="primary"',
        ]
    )
    redacted, count = redact_secrets(cfg, "config.json")
    assert count == 5
    assert "BAR_REAL_SECRET" not in redacted
    assert "real_openai_val" not in redacted
    assert "real_db_pass" not in redacted
    assert "camel_secret_val" not in redacted
    assert "camel_client_secret" not in redacted
    assert "OPENAI_API_KEY=${OPENAI_API_KEY}" in redacted
    assert 'db_password: "your_password"' in redacted
    assert 'API_KEY_NAME="primary"' in redacted


def test_redact_secrets_avoids_false_positives_in_env_example_and_code():
    example = "\n".join(
        [
            "API_KEY=replace_with_real_value",
            "PASSWORD=supersecret_example",
            'SECRET="not_a_real_secret"',
        ]
    )
    redacted, count = redact_secrets(example, ".env.example")
    assert redacted == example
    assert count == 0

    code = 'password = os.environ["DB_PASSWORD"]\napi_key = "literal_in_py"\n'
    redacted_code, count_code = redact_secrets(code, "src/settings.py")
    assert redacted_code == code
    assert count_code == 0

    assert redact_secrets("", ".env") == ("", 0)


# ─────────────────────────────────────────────────────────────────────────────
# expand_helpers — janelamento e esqueletização
# ─────────────────────────────────────────────────────────────────────────────


def test_window_around_lines_merges_overlaps_and_inserts_markers():
    lines = [f"line_{i} = {i}\n" for i in range(1, 201)]
    content = "".join(lines)

    windowed, merged = window_around_lines(content, 1, [30, 35, 150], window=5)
    assert merged == [[25, 40], [145, 155]]
    assert "# ... [24 linhas omitidas: 1–24] ..." in windowed
    assert "line_30 = 30" in windowed
    assert "# ... [104 linhas omitidas: 41–144] ..." in windowed
    assert "line_150 = 150" in windowed
    assert "# ... [45 linhas omitidas: 156–200] ..." in windowed
    assert "line_100 = 100" not in windowed


def test_window_around_lines_edge_cases():
    assert window_around_lines("", 1, [1]) == ("", [])

    short = "a\nb\nc"
    out, merged = window_around_lines(short, 10, [11], window=5)
    assert out == short
    assert merged == [[10, 12]]

    out_outside, merged_outside = window_around_lines(short, 10, [999], window=2)
    assert out_outside == short
    assert merged_outside == [[10, 12]]

    # Linha final sem newline antes do marcador de omissão final.
    no_trailing = "\n".join(f"x{i}" for i in range(1, 21))
    out_tail, merged_tail = window_around_lines(no_trailing, 1, [2], window=1)
    assert merged_tail == [[1, 3]]
    assert "\n# ... [17 linhas omitidas: 4–20] ..." in out_tail


def test_skeletonize_long_function_preserves_signature_docstring_structure_and_tail():
    body = [
        "def process_batch(items):\n",
        '    """Processa lote inteiro.\n',
        "    Detalhes extras.\n",
        '    """\n',
        "    total = 0\n",
    ]
    for i in range(1, 130):
        if i == 40:
            body.append("    if total < 0:\n")
        elif i == 41:
            body.append("        raise ValueError('negativo')\n")
        else:
            body.append(f"    step_{i} = total + {i}\n")
    body.append("    return total\n")
    content = "".join(body)

    skeleton = skeletonize_long_function(content, 10, "function")
    assert len(skeleton) < len(content)
    assert "def process_batch(items):" in skeleton
    assert "Processa lote inteiro." in skeleton
    assert "if total < 0:" in skeleton
    assert "raise ValueError('negativo')" in skeleton
    assert "return total" in skeleton
    assert "linhas omitidas:" in skeleton
    assert "step_100 =" not in skeleton

    # Funções curtas e classes não são esqueletizadas.
    assert skeletonize_long_function(content, 10, "class") == content
    short = "def ok():\n    return 1\n"
    assert skeletonize_long_function(short, 1, "function") == short


def test_skeletonize_supports_block_comment_and_single_line_gaps():
    lines = [
        "function run(x) {\n",
        "/*\n",
        " * docstring js\n",
        " */\n",
    ]
    for i in range(1, 130):
        if i in {20, 22}:
            lines.append(f"  if (x === {i}) {{\n")
        else:
            lines.append(f"  const v{i} = {i};\n")
    lines.append("  return x;\n}")
    content = "".join(lines)

    skeleton = skeletonize_long_function(content, 1, "function")
    assert "docstring js" in skeleton
    # Gap de apenas 1 linha entre i=20 e i=22 é mantido sem marcador.
    assert "const v21 = 21;" in skeleton
    assert "linhas omitidas:" in skeleton


def test_build_drift_notice_modified_and_deleted():
    modified = build_drift_notice(
        indexed_hash="a" * 64,
        current_hash="b" * 64,
        file_exists=True,
    )
    assert modified == {
        "detected": True,
        "indexed_hash": "a" * 12,
        "current_hash": "b" * 12,
        "file_exists": True,
        "hint": "reindex_recommended",
    }

    deleted = build_drift_notice(
        indexed_hash=None,
        current_hash=None,
        file_exists=False,
    )
    assert deleted["detected"] is True
    assert deleted["indexed_hash"] is None
    assert deleted["current_hash"] is None
    assert deleted["file_exists"] is False
    assert deleted["hint"] == "reindex_recommended"


# ─────────────────────────────────────────────────────────────────────────────
# expand_helpers — fronteiras polimórficas
# ─────────────────────────────────────────────────────────────────────────────


def test_detect_polymorphic_boundaries_identifies_patterns_and_caps_limit():
    nodes = [
        {"id": "sym:a.py#service", "kind": "symbol", "label": "service", "file_path": "a.py"},
        {"id": "file:a.py", "kind": "file", "label": "a.py", "file_path": "a.py"},
        {"id": "sym:p.py#StorageProtocol", "kind": "symbol", "label": "StorageProtocol", "file_path": "p.py"},
        {"id": "sym:s1.py#LocalStorage", "kind": "symbol", "label": "LocalStorage", "file_path": "s1.py"},
        {"id": "sym:s2.py#CloudStorage", "kind": "symbol", "label": "CloudStorage", "file_path": "s2.py"},
        {"id": "sym:d.py#event_dispatcher", "kind": "symbol", "label": "event_dispatcher", "file_path": "d.py"},
        {"id": "sym:h1.py#execute", "kind": "symbol", "label": "execute", "file_path": "h1.py"},
        {"id": "sym:h2.py#execute", "kind": "symbol", "label": "execute", "file_path": "h2.py"},
    ]
    edges = [
        {"source": "sym:a.py#service", "target": "sym:p.py#StorageProtocol", "kind": "calls"},
        {"source": "sym:s1.py#LocalStorage", "target": "sym:p.py#StorageProtocol", "kind": "implements"},
        {"source": "sym:s2.py#CloudStorage", "target": "sym:p.py#StorageProtocol", "kind": "implements"},
        {"source": "sym:a.py#service", "target": "sym:d.py#event_dispatcher", "kind": "calls"},
        {"source": "sym:d.py#event_dispatcher", "target": "sym:h1.py#execute", "kind": "calls"},
        {"source": "sym:a.py#service", "target": "sym:h1.py#execute", "kind": "calls"},
    ]
    graph = {"nodes": nodes, "edges": edges}

    found = detect_polymorphic_boundaries(graph, nodes[0], limit=10)
    reasons = {(item["reason"], item["node_id"]) for item in found}
    assert ("multiple_implementations", "sym:p.py#StorageProtocol") in reasons
    assert ("interface_boundary", "sym:p.py#StorageProtocol") in reasons
    assert ("dynamic_dispatch", "sym:d.py#event_dispatcher") in reasons
    assert ("multiple_implementations", "sym:h1.py#execute") in reasons

    capped = detect_polymorphic_boundaries(graph, nodes[0], limit=2)
    assert len(capped) == 2
    assert detect_polymorphic_boundaries(graph, nodes[0], limit=0) == []


def test_detect_polymorphic_boundaries_ignores_trivial_homonyms():
    nodes = [
        {"id": "sym:a.py#service", "kind": "symbol", "label": "service", "file_path": "a.py"},
        {"id": "sym:b.py#__init__", "kind": "symbol", "label": "__init__", "file_path": "b.py"},
        {"id": "sym:c.py#__init__", "kind": "symbol", "label": "__init__", "file_path": "c.py"},
        {"id": "sym:b.py#run", "kind": "symbol", "label": "run", "file_path": "b.py"},
        {"id": "sym:c.py#run", "kind": "symbol", "label": "run", "file_path": "c.py"},
    ]
    edges = [
        {"source": "sym:a.py#service", "target": "sym:b.py#__init__", "kind": "calls"},
        {"source": "sym:a.py#service", "target": "sym:b.py#run", "kind": "calls"},
    ]
    found = detect_polymorphic_boundaries({"nodes": nodes, "edges": edges}, nodes[0])
    assert found == []


# ─────────────────────────────────────────────────────────────────────────────
# context_optimization — decode_expand_ref retrocompatível com :raw
# ─────────────────────────────────────────────────────────────────────────────


def test_decode_expand_ref_supports_optional_raw_suffix():
    chunk_id = "a" * 16
    digest = "f" * 64
    base = decode_expand_ref(f"{chunk_id}:{digest}:12")
    assert base == {"repo": None, "chunk_id": chunk_id, "file_hash": digest, "offset": 12}

    raw = decode_expand_ref(f"{chunk_id}:{digest}:0:raw")
    assert raw == {
        "repo": None,
        "chunk_id": chunk_id,
        "file_hash": digest,
        "offset": 0,
        "raw": True,
    }

    assert decode_expand_ref(f"{chunk_id}:{digest}:0:other") is None


# ─────────────────────────────────────────────────────────────────────────────
# Integração — prepare_expand_delivery
# ─────────────────────────────────────────────────────────────────────────────


def test_expand_file_changed_and_deleted_include_drift_notice(server, tmp_path):
    storage, chunk, digest = _fixture_source(tmp_path, "mod.py", "def long_op():\n    return 1\n")
    path = tmp_path / "mod.py"
    path.write_text("def long_op():\n    return 2\n", encoding="utf-8")
    new_digest = hashlib.sha256(path.read_bytes()).hexdigest()

    text, _ = server.prepare_expand_delivery(storage, tmp_path, [chunk["chunk_id"]])
    item = json.loads(text)["results"][0]
    assert item["status"] == "obsolete"
    assert item["reason"] == "file_changed"
    assert item["drift"] == {
        "detected": True,
        "indexed_hash": digest[:12],
        "current_hash": new_digest[:12],
        "file_exists": True,
        "hint": "reindex_recommended",
    }

    path.unlink()
    text_del, _ = server.prepare_expand_delivery(storage, tmp_path, [chunk["chunk_id"]])
    item_del = json.loads(text_del)["results"][0]
    assert item_del["status"] == "obsolete"
    assert item_del["reason"] == "file_changed"
    assert item_del["drift"]["file_exists"] is False
    assert item_del["drift"]["current_hash"] is None


def test_expand_redacts_secrets_before_pagination_offsets(server, tmp_path):
    secret = "sk-" + "secretvalue1234567890abcdef"
    source = f"TOKEN = '{secret}'\n" + ("x = 1\n" * 100)
    storage, chunk, _digest = _fixture_source(tmp_path, "svc.py", source)

    ref = chunk["chunk_id"]
    parts = []
    warnings_seen = set()
    for _ in range(30):
        text, _ = server.prepare_expand_delivery(
            storage,
            tmp_path,
            [ref],
            budget=ResponseBudget("search", 1200, 1200, 400),
        )
        payload = json.loads(text)
        warnings_seen.update(payload.get("warnings") or [])
        item = payload["results"][0]
        assert secret not in item["content"]
        assert item["content_range"][0] == sum(len(part) for part in parts)
        parts.append(item["content"])
        if item["content_complete"]:
            break
        ref = item["next_ref"]
    else:
        pytest.fail("A paginação não terminou")

    expected_redacted, count = redact_secrets(source, "svc.py")
    assert count == 1
    assert "".join(parts) == expected_redacted
    assert "secrets_redacted" in warnings_seen


def test_expand_redacts_secrets_in_rationale_refs(server, tmp_path):
    secret = "ghp_" + "R1a2T3i4O5n6A7l8E9s0E1c2"
    source = "def long_op():\n    return 1\n"
    storage, chunk, _digest = _fixture_source(tmp_path, "rat.py", source)
    chunk["references_json"] = json.dumps([f"why:usa token {secret}"])

    text, _ = server.prepare_expand_delivery(storage, tmp_path, [chunk["chunk_id"]])
    payload = json.loads(text)
    item = payload["results"][0]
    assert secret not in json.dumps(payload)
    assert item["secrets_redacted"] == 1
    assert "secrets_redacted" in payload["warnings"]
    assert SECRET_REDACTION_MARKER in item["rationale_refs"][0]["text"]


def test_expand_outline_redacts_private_key_crossing_header_boundary(server, tmp_path):
    lines = [
        "class Holder:\n",
        "    KEY = '''-----BEGIN RSA PRIVATE KEY-----\n",
        "    HEADER_SECRET_LINE_1\n",
        "    def method(self):\n",
        "        BODY_SECRET_LINE_2\n",
        "        -----END RSA PRIVATE KEY-----'''\n",
        "        return 1\n",
    ] + [f"        # padding line {i} {'x' * 70}\n" for i in range(90)]
    source = "".join(lines)
    storage, chunk, _digest = _fixture_source(tmp_path, "holder.py", source, scope_type="class")
    chunk["scope_name"] = "Holder"
    storage.get_chunks_in_range.return_value = [
        {
            "id": "c" * 16,
            "scope_name": "Holder.method",
            "scope_type": "method",
            "start_line": 4,
            "end_line": len(lines),
        }
    ]

    text, _ = server.prepare_expand_delivery(storage, tmp_path, [chunk["chunk_id"]])
    payload = json.loads(text)
    item = payload["results"][0]
    assert "outline" in item
    assert "HEADER_SECRET_LINE_1" not in item["content"]
    assert "BEGIN RSA PRIVATE KEY" not in item["content"]
    assert item["secrets_redacted"] == 1
    assert "secrets_redacted" in payload["warnings"]

    # Continuação a partir do next_ref do outline não vaza o fim da chave e alinha offsets.
    next_text, _ = server.prepare_expand_delivery(storage, tmp_path, [item["next_ref"]])
    next_item = json.loads(next_text)["results"][0]
    assert "BODY_SECRET_LINE_2" not in next_item["content"]
    assert "END RSA PRIVATE KEY" not in next_item["content"]
    assert next_item["content_range"][0] == item["content_range"][1]
    assert item["content"] + next_item["content"] == redact_secrets(source, "holder.py")[0]


def test_expand_skeleton_and_raw_roundtrip(server, tmp_path):
    lines = ["def long_op(value):\n", '    """Resumo."""\n']
    for i in range(1, 135):
        lines.append(f"    item_{i} = value + {i}\n")
    lines.append("    return item_134\n")
    source = "".join(lines)
    storage, chunk, _digest = _fixture_source(tmp_path, "long_mod.py", source)

    text, _ = server.prepare_expand_delivery(storage, tmp_path, [chunk["chunk_id"]])
    payload = json.loads(text)
    item = payload["results"][0]
    assert item["skeletonized"] is True
    assert item["total_lines"] == len(lines)
    assert item["content_complete"] is False
    assert item["next_ref"].endswith(":0:raw")
    assert "expand_skeletonized" in payload["warnings"]
    assert "item_100 =" not in item["content"]

    # Round-trip via :0:raw devolve o corpo completo paginado sem loop.
    raw_ref = item["next_ref"]
    parts = []
    for _ in range(30):
        raw_text, _ = server.prepare_expand_delivery(
            storage,
            tmp_path,
            [raw_ref],
            budget=ResponseBudget("search", 1500, 1500, 450),
        )
        raw_item = json.loads(raw_text)["results"][0]
        assert raw_item.get("skeletonized") is not True
        parts.append(raw_item["content"])
        if raw_item["content_complete"]:
            assert "next_ref" not in raw_item
            break
        raw_ref = raw_item["next_ref"]
    else:
        pytest.fail("A paginação raw não terminou")
    assert "".join(parts) == source


def test_expand_windowed_focus_lines_and_flag_disable(server, tmp_path, monkeypatch):
    lines = ["def long_op(value):\n"]
    for i in range(1, 145):
        lines.append(f"    step_{i} = value + {i}\n")
    lines.append("    return step_144\n")
    source = "".join(lines)
    storage, chunk, _digest = _fixture_source(tmp_path, "win_mod.py", source)

    text, _ = server.prepare_expand_delivery(
        storage, tmp_path, [chunk["chunk_id"]], focus_lines=[70]
    )
    payload = json.loads(text)
    item = payload["results"][0]
    assert item["windowed"] is True
    assert item["windows"] == [[42, 98]]
    assert item["next_ref"].endswith(":0:raw")
    assert "expand_windowed" in payload["warnings"]
    assert "step_69 =" in item["content"]
    assert "step_140 =" not in item["content"]

    # Com flag desligada, não esqueletiza nem janela.
    monkeypatch.setenv(EXPAND_SKELETON_ENV_FLAG, "0")
    full_text, _ = server.prepare_expand_delivery(
        storage, tmp_path, [chunk["chunk_id"]], focus_lines=[70]
    )
    full_item = json.loads(full_text)["results"][0]
    assert full_item.get("windowed") is None
    assert full_item.get("skeletonized") is None
    assert full_item["content"] == source
    assert full_item["content_complete"] is True


def test_expand_skeleton_cut_page_points_to_raw(server, tmp_path):
    lines = ["def long_op(value):\n"]
    for i in range(1, 160):
        if i % 3 == 0:
            lines.append(f"    if value == {i}:\n")
        else:
            lines.append(f"    computed_{i} = value + {i}\n")
    lines.append("    return value\n")
    source = "".join(lines)
    storage, chunk, _digest = _fixture_source(tmp_path, "cut_mod.py", source)

    text, _ = server.prepare_expand_delivery(
        storage,
        tmp_path,
        [chunk["chunk_id"]],
        budget=ResponseBudget("search", 900, 900, 300),
    )
    item = json.loads(text)["results"][0]
    assert item["skeletonized"] is True
    assert item["next_ref"].endswith(":0:raw")
    assert item["content_complete"] is False


# ─────────────────────────────────────────────────────────────────────────────
# Integração — build_context
# ─────────────────────────────────────────────────────────────────────────────


def test_build_context_polymorphic_boundaries_and_budget(tmp_path, monkeypatch):
    nodes = [
        {"id": "file:pkg/svc.py", "kind": "file", "label": "svc.py", "file_path": "pkg/svc.py", "degree": 2},
        {"id": "sym:pkg/svc.py#run", "kind": "symbol", "label": "run", "file_path": "pkg/svc.py", "lines": [1, 10], "degree": 2},
        {"id": "sym:pkg/proto.py#RepoProtocol", "kind": "symbol", "label": "RepoProtocol", "file_path": "pkg/proto.py", "lines": [1, 5], "degree": 3},
        {"id": "sym:pkg/impl1.py#SqlRepo", "kind": "symbol", "label": "SqlRepo", "file_path": "pkg/impl1.py", "lines": [1, 5], "degree": 1},
        {"id": "sym:pkg/impl2.py#MemRepo", "kind": "symbol", "label": "MemRepo", "file_path": "pkg/impl2.py", "lines": [1, 5], "degree": 1},
    ]
    edges = [
        {"source": "file:pkg/svc.py", "target": "sym:pkg/svc.py#run", "kind": "contains"},
        {"source": "sym:pkg/svc.py#run", "target": "sym:pkg/proto.py#RepoProtocol", "kind": "calls"},
        {"source": "sym:pkg/impl1.py#SqlRepo", "target": "sym:pkg/proto.py#RepoProtocol", "kind": "implements"},
        {"source": "sym:pkg/impl2.py#MemRepo", "target": "sym:pkg/proto.py#RepoProtocol", "kind": "implements"},
    ]
    graph = _load_graph_payload(tmp_path, nodes, edges)
    manifest = _make_manifest(["pkg/svc.py", "pkg/proto.py", "pkg/impl1.py", "pkg/impl2.py"])

    payload = build_context(graph, target="sym:pkg/svc.py#run", intent="edit", manifest=manifest)
    poly = payload["sections"]["polymorphic_boundaries"]
    assert 0 < len(poly) <= CONTEXT_POLYMORPHIC_LIMIT
    assert any(item["reason"] == "multiple_implementations" for item in poly)

    # Sob orçamento apertado, polymorphic_boundaries cede antes do símbolo principal.
    monkeypatch.setattr(ctxmod, "CONTEXT_RESPONSE_MAX_CHARS", 900)
    tight = build_context(graph, target="sym:pkg/svc.py#run", intent="edit", manifest=manifest)
    assert len(json.dumps(tight, separators=(",", ":"), ensure_ascii=False)) <= 900
    assert "truncated_for_budget" in tight["warnings"]


def test_build_context_redacts_secrets_and_warns(tmp_path):
    secret = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8"
    nodes = [
        {"id": "file:pkg/auth.py", "kind": "file", "label": "auth.py", "file_path": "pkg/auth.py", "degree": 1},
        {"id": "sym:pkg/auth.py#login", "kind": "symbol", "label": "login", "file_path": "pkg/auth.py", "lines": [1, 5], "degree": 1},
    ]
    edges = [{"source": "file:pkg/auth.py", "target": "sym:pkg/auth.py#login", "kind": "contains"}]
    graph = _load_graph_payload(tmp_path, nodes, edges)
    manifest = _make_manifest(["pkg/auth.py"])

    payload = build_context(
        graph,
        target="sym:pkg/auth.py#login",
        intent="understand",
        manifest=manifest,
        semantic_enabled=True,
        semantic_ready=True,
        semantic_sidecar={"file_summaries": {"pkg/auth.py": {"summary": f"Usa token {secret}"}}},
        purpose_lookup=lambda *_args: f"Envia {secret} para API",
    )
    serialized = json.dumps(payload, ensure_ascii=False)
    assert secret not in serialized
    assert SECRET_REDACTION_MARKER in serialized
    assert "secrets_redacted" in payload["warnings"]
    assert payload["target"]["id"] == "sym:pkg/auth.py#login"
