"""
Testes das funções puras de preparo de query e reordenação (`ranking.py`).

São puras de propósito: cobrem o comportamento de ranking sem construir índice,
sem LanceDB e sem carregar o modelo de embedding.
"""

from types import SimpleNamespace

import pytest

from codesteer_atlas.ranking import (
    PHRASE_BOOST_CAP,
    TITLE_WEIGHT_CODE,
    TITLE_WEIGHT_PROSE,
    build_name_segment_vocab,
    extract_project_name_tokens,
    fold,
    min_span,
    phrase_boost,
    proximity_boost,
    query_terms,
    rerank,
    rerank_segments_enabled,
    segment_boost,
    split_identifier_segments,
    title_boost,
)


def _result(scope_name="fn", scope_type="function", language="python", content="", score=0.5):
    """Dublê leve de `SearchResult` — `rerank` só depende dos atributos."""
    return SimpleNamespace(
        scope_name=scope_name,
        scope_type=scope_type,
        language=language,
        content=content,
        score=score,
    )


# ── fold ─────────────────────────────────────────────────────────────────────


def test_fold_remove_acento_e_preserva_comprimento():
    original = "Índice de Ação não Resolvido"
    folded = fold(original)

    assert folded == "indice de acao nao resolvido"
    # Comprimento preservado é pré-condição do cálculo de proximidade: NFKD
    # decomporia "í" em 2 code points e desalinharia todos os offsets.
    assert len(folded) == len(original)


# ── query_terms ──────────────────────────────────────────────────────────────


def test_query_terms_normaliza_e_poda():
    assert query_terms("Como o Índice é resolvido") == ["indice", "resolvido"]


def test_query_terms_fallback_quando_tudo_e_stopword():
    assert query_terms("como o que") == ["como", "que"]


# ── min_span ─────────────────────────────────────────────────────────────────


def test_min_span_encontra_janela_mais_apertada():
    # termo A em 0 e 100, termo B em 105 -> menor janela é 100..105
    assert min_span([[0, 100], [105]]) == 5


def test_min_span_none_quando_termo_ausente():
    """Termo ausente é ausência de sinal, não proximidade máxima."""
    assert min_span([[1, 2], []]) is None


def test_min_span_lista_vazia():
    assert min_span([]) is None


# ── title_boost ──────────────────────────────────────────────────────────────


def test_title_boost_codigo_pesa_mais_que_prosa():
    terms = ["search", "hybrid"]
    codigo = title_boost("StorageBackend.search_hybrid", terms, is_code=True)
    prosa = title_boost("StorageBackend.search_hybrid", terms, is_code=False)

    assert codigo == pytest.approx(TITLE_WEIGHT_CODE)
    assert prosa == pytest.approx(TITLE_WEIGHT_PROSE)
    assert codigo > prosa


def test_title_boost_proporcional_aos_termos_casados():
    boost = title_boost("search_hybrid", ["search", "ausente"], is_code=True)
    assert boost == pytest.approx(TITLE_WEIGHT_CODE * 0.5)


def test_title_boost_zero_sem_casamento():
    assert title_boost("outro_nome", ["search"], is_code=True) == 0.0


def test_title_boost_ignora_acento():
    assert title_boost("resolve_índice", ["indice"], is_code=True) > 0.0


# ── proximity_boost ──────────────────────────────────────────────────────────


def test_proximity_boost_premia_termos_proximos():
    perto = proximity_boost("alpha beta " + "x" * 200, ["alpha", "beta"])
    longe = proximity_boost("alpha " + "x" * 200 + " beta", ["alpha", "beta"])

    assert perto > longe


def test_proximity_boost_zero_com_termo_unico():
    assert proximity_boost("alpha beta", ["alpha"]) == 0.0


def test_proximity_boost_zero_quando_termo_ausente():
    assert proximity_boost("alpha", ["alpha", "beta"]) == 0.0


# ── phrase_boost ─────────────────────────────────────────────────────────────


def test_phrase_boost_satura_no_teto():
    muitos = "alpha beta " * 50
    assert phrase_boost(muitos, ["alpha", "beta"]) == pytest.approx(PHRASE_BOOST_CAP)


def test_phrase_boost_zero_sem_adjacencia():
    disperso = "alpha " + "x" * 200 + " beta"
    assert phrase_boost(disperso, ["alpha", "beta"]) == 0.0


# ── rerank ───────────────────────────────────────────────────────────────────


def test_rerank_promove_casamento_no_nome_do_simbolo():
    irrelevante = _result(scope_name="outra_coisa", content="nada aqui", score=0.9)
    alvo = _result(scope_name="search_hybrid", content="def search_hybrid(...)", score=0.1)

    ordenado = rerank([irrelevante, alvo], "search_hybrid")

    assert ordenado[0] is alvo


def test_rerank_estavel_sem_boost():
    """Sem nenhum boost, a saída é exatamente a ordem de entrada do RRF."""
    a = _result(scope_name="aa", content="aa", score=0.9)
    b = _result(scope_name="bb", content="bb", score=0.8)
    c = _result(scope_name="cc", content="cc", score=0.7)

    assert rerank([a, b, c], "termo_inexistente_zzz") == [a, b, c]


def test_rerank_desempata_pelo_score_rrf():
    baixo = _result(scope_name="search_hybrid", content="x", score=0.1)
    alto = _result(scope_name="search_hybrid", content="x", score=0.9)

    assert rerank([baixo, alto], "search_hybrid")[0] is alto


def test_rerank_lida_com_content_none():
    """`content` é Optional em `SearchResult`; o boost não pode explodir por isso."""
    alvo = _result(scope_name="search_hybrid", content=None, score=0.5)

    assert rerank([alvo], "search_hybrid") == [alvo]


def test_rerank_devolve_entrada_quando_query_sem_termos_uteis():
    a = _result(scope_name="aa", score=0.9)
    b = _result(scope_name="bb", score=0.8)

    assert rerank([a, b], "   ") == [a, b]


def test_rerank_lista_vazia():
    assert rerank([], "qualquer") == []


# ── split_identifier_segments / vocab / project tokens (2.4.4) ───────────────


def test_split_identifier_segments_decomposicao_completa():
    assert split_identifier_segments("HTTPServer") == ["http", "server"]
    assert split_identifier_segments("getUserById") == ["get", "user", "by", "id"]
    assert split_identifier_segments("scip_ingest") == ["scip", "ingest"]
    assert split_identifier_segments("codesteer-atlas.search/v2") == [
        "codesteer",
        "atlas",
        "search",
        "v2",
    ]
    assert split_identifier_segments("resolveÍndice") == ["resolve", "indice"]
    assert split_identifier_segments("") == []


def test_build_name_segment_vocab_deterministico_e_filtra_curtos():
    vocab = build_name_segment_vocab(["getUserById", "HTTPServer", "a_b_fn"])
    assert vocab == {"get", "user", "by", "id", "http", "server", "fn"}


def test_extract_project_name_tokens():
    assert extract_project_name_tokens("codesteer-atlas") == frozenset({"codesteer", "atlas"})
    assert extract_project_name_tokens("MyHTTPService") == frozenset({"my", "http", "service"})
    assert extract_project_name_tokens("") == frozenset()


def test_rerank_segments_enabled_default_desligado_e_valores_verdadeiros(capsys):
    assert rerank_segments_enabled({}) is False
    assert rerank_segments_enabled({"ATLAS_RERANK_SEGMENTS": ""}) is False
    assert rerank_segments_enabled({"ATLAS_RERANK_SEGMENTS": "0"}) is False
    assert rerank_segments_enabled({"ATLAS_RERANK_SEGMENTS": "false"}) is False
    for val in ("1", "true", "TRUE"):
        assert rerank_segments_enabled({"ATLAS_RERANK_SEGMENTS": val}) is True
    assert rerank_segments_enabled({"ATLAS_RERANK_SEGMENTS": "invalido"}) is False
    assert "inválido" in capsys.readouterr().err


def test_query_terms_remove_project_tokens_com_fallback():
    tokens = frozenset({"codesteer", "atlas"})
    assert query_terms("codesteer atlas search_hybrid", project_tokens=tokens) == ["search_hybrid"]
    # Fallback quando a query contém apenas tokens do projeto: não zera termos
    assert query_terms("codesteer atlas", project_tokens=tokens) == ["codesteer", "atlas"]


def test_segment_boost_casa_convencoes_diferentes_e_respeita_vocab():
    boost = segment_boost("getUserById", ["user_id"], is_code=True)
    assert boost > 0.0
    assert segment_boost("HTTPServer", ["http_server"], is_code=True) == pytest.approx(0.25)
    assert segment_boost("HTTPServer", ["http_server"], is_code=False) == pytest.approx(0.125)
    assert segment_boost("HTTPServer", ["http_server"], is_code=True, name_vocab={"other"}) == 0.0
    assert segment_boost("other_fn", ["http_server"], is_code=True) == 0.0


def test_title_boost_com_e_sem_segmentos():
    sem = title_boost("getUserById", ["user_id"], is_code=True, use_segments=False)
    com = title_boost("getUserById", ["user_id"], is_code=True, use_segments=True)
    assert sem == 0.0
    assert com > 0.0


def test_rerank_com_segmentos_promove_identificador_em_outra_convencao(monkeypatch):
    ruido = _result(scope_name="other_handler", content="nada", score=0.9)
    alvo = _result(scope_name="getUserById", content="def fn(): pass", score=0.2)

    monkeypatch.setenv("ATLAS_RERANK_SEGMENTS", "0")
    assert rerank([ruido, alvo], "user_id")[0] is ruido

    monkeypatch.setenv("ATLAS_RERANK_SEGMENTS", "1")
    assert rerank([ruido, alvo], "user_id")[0] is alvo


def test_rerank_com_project_tokens_ignora_ruido_do_nome_do_repo():
    ruido = _result(scope_name="codesteer_banner", content="banner", score=0.9)
    alvo = _result(scope_name="search_hybrid", content="def search_hybrid(): pass", score=0.2)
    project_tokens = extract_project_name_tokens("codesteer-atlas")

    assert (
        rerank([ruido, alvo], "codesteer_search_hybrid", use_segments=True, project_tokens=project_tokens)[0]
        is alvo
    )


def test_rerank_preserva_caixa_da_query_camel_pascal_e_acronimos():
    ruido = _result(scope_name="other_handler", content="nada", score=0.9)

    alvo_user = _result(scope_name="get_user_by_id", content="def fn(): pass", score=0.2)
    assert rerank([ruido, alvo_user], "userId", use_segments=False)[0] is ruido
    assert rerank([ruido, alvo_user], "userId", use_segments=True)[0] is alvo_user

    alvo_http = _result(scope_name="http_server", content="def fn(): pass", score=0.2)
    assert rerank([ruido, alvo_http], "HTTPServer", use_segments=False)[0] is ruido
    assert rerank([ruido, alvo_http], "HTTPServer", use_segments=True)[0] is alvo_http

    alvo_http_class = _result(scope_name="HTTPServer", content="class HTTPServer: pass", score=0.2)
    assert rerank([ruido, alvo_http_class], "HTTPServer", use_segments=True)[0] is alvo_http_class

    ruido_repo = _result(scope_name="codesteer_banner", content="banner", score=0.9)
    alvo_search = _result(scope_name="search_hybrid", content="def fn(): pass", score=0.2)
    tokens = frozenset({"codesteer", "atlas"})
    assert (
        rerank(
            [ruido_repo, alvo_search],
            "codesteerSearchHybrid",
            use_segments=True,
            project_tokens=tokens,
        )[0]
        is alvo_search
    )
