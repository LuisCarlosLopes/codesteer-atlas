"""
Preparo de query e reordenação pós-RRF — funções puras, sem LanceDB.

O RRF ordena por consenso entre os braços de busca, mas é cego a dois sinais
fortes e baratos: se os termos da query aparecem no **nome do símbolo**, e o
quão **próximos** eles estão dentro do chunk. Este módulo calcula esses sinais
e reordena o pool de candidatos antes do corte final.

Reranking por proximidade de termo e por casamento em campo de título é arte
prévia consolidada em recuperação de informação; a implementação aqui é original.

Mantido puro de propósito — sem I/O e sem dependência de storage — para que o
comportamento de ranking seja testável sem construir um índice, no mesmo padrão
de `rationale.py` e `markdown_links.py`.
"""

import os
import re
import sys
from collections import defaultdict
from typing import AbstractSet, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set

from codesteer_atlas.config import (
    QUERY_STOPWORDS,
    RERANK_SEGMENT_WEIGHT,
    RERANK_SEGMENTS_ENV_FLAG,
)

# Peso do casamento no nome do símbolo. Código pesa mais que prosa: `scope_name`
# de código é o identificador em si (sinal altíssimo), enquanto em markdown é um
# heading, onde o corpo carrega mais informação que o título.
TITLE_WEIGHT_CODE = 0.6
TITLE_WEIGHT_PROSE = 0.3

# Teto e ponto de saturação do bônus de frase. O teto fica abaixo do máximo do
# bônus de proximidade (~1.0) e na faixa do bônus de título, para que frequência
# de par adjacente nunca domine sozinha a ordenação.
PHRASE_BOOST_CAP = 0.5
PHRASE_BOOST_SATURATION = 4

# Distância máxima (em caracteres) entre o início de dois termos para contarem
# como par adjacente.
ADJACENCY_SLACK = 2

# Termos menores que isso são ruído para proximidade/título.
MIN_TERM_LEN = 2



# Linguagens tratadas como prosa no peso do bônus de título.
PROSE_LANGUAGES = frozenset({"markdown", "text"})

_WHITESPACE = re.compile(r"\s+")
_NON_ALNUM = re.compile(r"[^0-9A-Za-zÀ-ÖØ-öø-ÿ]+")
_ACRONYM_BOUNDARY = re.compile(r"([A-ZÀ-ÖØ-Þ]+)([A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ])")
_CAMEL_BOUNDARY = re.compile(r"([a-zà-öø-ÿ0-9])([A-ZÀ-ÖØ-Þ])")
_TRUE_VALUES = frozenset({"1", "true"})
_VALID_BOOL_VALUES = frozenset({"", "0", "1", "true", "false"})

# Pontuação aparada das bordas de cada token antes da comparação com a stoplist.
_TOKEN_TRIM = "_-.,:;()[]{}\"'`"

# Dobra de acento 1-para-1 (nunca muda o comprimento da string, para não
# deslocar as posições usadas no cálculo de proximidade). NFKD não serve aqui:
# decompõe "í" em dois code points e desalinharia todos os offsets.
_ACCENT_SRC = "áàâãäåéèêëíìîïóòôõöúùûüçñýÿ"
_ACCENT_DST = "aaaaaaeeeeiiiiooooouuuucnyy"
_FOLD_TABLE = str.maketrans(_ACCENT_SRC, _ACCENT_DST)


def fold(text: str) -> str:
    """Normaliza para minúsculo sem acento, preservando o comprimento original."""
    return text.lower().translate(_FOLD_TABLE)


def _normalize_token(token: str) -> str:
    return fold(token).strip(_TOKEN_TRIM)


def split_identifier_segments(text: str) -> List[str]:
    """
    Decompõe identificadores e caminhos em segmentos normalizados.

    Trata camelCase, PascalCase, snake_case, kebab-case, dot.notation e
    acrônimos antes de aplicar `fold()` para preservar transições de caixa.
    """
    if not text:
        return []

    segments: List[str] = []
    for chunk in _NON_ALNUM.split(text):
        if not chunk:
            continue
        separated = _ACRONYM_BOUNDARY.sub(r"\1 \2", chunk)
        separated = _CAMEL_BOUNDARY.sub(r"\1 \2", separated)
        for part in separated.split():
            folded = fold(part)
            if folded:
                segments.append(folded)
    return segments


def build_name_segment_vocab(scope_names: Iterable[str]) -> Set[str]:
    """Constrói o vocabulário determinístico de segmentos dos nomes de símbolos."""
    vocab: Set[str] = set()
    for name in scope_names:
        for segment in split_identifier_segments(name):
            if len(segment) >= MIN_TERM_LEN:
                vocab.add(segment)
    return vocab


def extract_project_name_tokens(repo_name: str) -> FrozenSet[str]:
    """Extrai tokens do nome do repositório (ex.: `codesteer-atlas` -> `{codesteer, atlas}`)."""
    if not repo_name:
        return frozenset()
    return frozenset(
        seg for seg in split_identifier_segments(repo_name) if len(seg) >= MIN_TERM_LEN
    )


def rerank_segments_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Lê `ATLAS_RERANK_SEGMENTS` (desligado por padrão até validação sem regressão)."""
    env = environ if environ is not None else os.environ
    raw = str(env.get(RERANK_SEGMENTS_ENV_FLAG, "") or "").strip().lower()
    if raw not in _VALID_BOOL_VALUES:
        print(
            f"[atlas] {RERANK_SEGMENTS_ENV_FLAG}={raw!r} inválido; usando '0'.",
            file=sys.stderr,
        )
        return False
    return raw in _TRUE_VALUES


def _query_segments(
    terms: Sequence[str],
    project_tokens: Optional[AbstractSet[str]] = None,
) -> List[str]:
    """Expande termos em segmentos únicos, podando stopwords e tokens do projeto com fallback."""
    raw: List[str] = []
    for term in terms:
        for segment in split_identifier_segments(term):
            if len(segment) >= MIN_TERM_LEN:
                raw.append(segment)
    raw = list(dict.fromkeys(raw))
    if not raw:
        return []

    without_stops = [seg for seg in raw if seg not in QUERY_STOPWORDS]
    base = without_stops or raw
    if not project_tokens:
        return base
    without_project = [seg for seg in base if seg not in project_tokens]
    return without_project or base


def query_terms(
    query: str,
    project_tokens: Optional[AbstractSet[str]] = None,
) -> List[str]:
    """
    Termos normalizados usados pelos boosts de reordenação.

    Se a poda zerar a lista, devolve os termos originais — sem esse fallback o rerank
    viraria no-op silencioso em queries feitas só de termos genéricos ou do nome do repo.
    """
    raw = [_normalize_token(t) for t in _WHITESPACE.split(query.strip()) if t]
    raw = [t for t in raw if len(t) >= MIN_TERM_LEN]
    if not raw:
        return []

    meaningful = [t for t in raw if t not in QUERY_STOPWORDS]
    base = meaningful or raw
    if not project_tokens:
        return base
    without_project = [t for t in base if t not in project_tokens]
    return without_project or base


def _all_positions(haystack: str, needle: str) -> List[int]:
    """Todos os offsets de `needle` em `haystack`, incluindo ocorrências sobrepostas."""
    positions = []
    start = haystack.find(needle)
    while start != -1:
        positions.append(start)
        start = haystack.find(needle, start + 1)
    return positions


def min_span(position_lists: Sequence[Sequence[int]]) -> Optional[int]:
    """
    Menor janela (em caracteres) que contém pelo menos uma ocorrência de cada termo.

    Retorna `None` quando algum termo não ocorre — o chamador trata isso como
    ausência de sinal de proximidade, não como proximidade máxima.
    """
    if not position_lists or any(len(p) == 0 for p in position_lists):
        return None

    events = sorted(
        (pos, term_index)
        for term_index, positions in enumerate(position_lists)
        for pos in positions
    )

    needed = len(position_lists)
    counts: Dict[int, int] = defaultdict(int)
    distinct = 0
    best: Optional[int] = None
    left = 0

    for right in range(len(events)):
        counts[events[right][1]] += 1
        if counts[events[right][1]] == 1:
            distinct += 1

        while distinct == needed:
            span = events[right][0] - events[left][0]
            if best is None or span < best:
                best = span
            counts[events[left][1]] -= 1
            if counts[events[left][1]] == 0:
                distinct -= 1
            left += 1

    return best


def segment_boost(
    scope_name: str,
    terms: Sequence[str],
    is_code: bool,
    *,
    project_tokens: Optional[AbstractSet[str]] = None,
    name_vocab: Optional[AbstractSet[str]] = None,
    query_segments: Optional[Sequence[str]] = None,
    weight: float = RERANK_SEGMENT_WEIGHT,
) -> float:
    """Fração de segmentos da query que casam exatamente segmentos de `scope_name`."""
    if not scope_name:
        return 0.0

    q_segments = (
        list(query_segments)
        if query_segments is not None
        else _query_segments(terms, project_tokens=project_tokens)
    )
    if not q_segments:
        return 0.0

    if name_vocab is not None and not any(seg in name_vocab for seg in q_segments):
        return 0.0

    scope_segments = set(split_identifier_segments(scope_name))
    hits = sum(1 for seg in q_segments if seg in scope_segments)
    if hits == 0:
        return 0.0

    effective_weight = weight if is_code else weight * (TITLE_WEIGHT_PROSE / TITLE_WEIGHT_CODE)
    return effective_weight * (hits / len(q_segments))


def title_boost(
    scope_name: str,
    terms: Sequence[str],
    is_code: bool,
    *,
    use_segments: bool = False,
    project_tokens: Optional[AbstractSet[str]] = None,
    name_vocab: Optional[AbstractSet[str]] = None,
    query_segments: Optional[Sequence[str]] = None,
) -> float:
    """Fração dos termos da query presentes no nome do símbolo, ponderada por tipo."""
    if not terms or not scope_name:
        return 0.0

    folded = fold(scope_name)
    hits = sum(1 for t in terms if t in folded)
    weight = TITLE_WEIGHT_CODE if is_code else TITLE_WEIGHT_PROSE
    boost = weight * (hits / len(terms)) if hits > 0 else 0.0
    if use_segments:
        boost += segment_boost(
            scope_name,
            terms,
            is_code,
            project_tokens=project_tokens,
            name_vocab=name_vocab,
            query_segments=query_segments,
        )
    return boost


def proximity_boost(content: str, terms: Sequence[str]) -> float:
    """
    Recompensa a menor janela que contém todos os termos, normalizada pelo tamanho
    do chunk.

    Só faz sentido com 2+ termos. Usa a janela mais apertada e ignora frequência:
    um chunk longo com uma ocorrência bem agrupada vence um chunk curto com os
    termos espalhados — repetição é premiada por `phrase_boost`, não aqui.
    """
    if len(terms) < 2 or not content:
        return 0.0

    folded = fold(content)
    span = min_span([_all_positions(folded, t) for t in terms])
    if span is None:
        return 0.0

    return 1.0 / (1.0 + span / max(len(folded), 1))


def phrase_boost(content: str, terms: Sequence[str]) -> float:
    """
    Bônus saturante por termos distintos aparecendo lado a lado.

    Satura em `PHRASE_BOOST_SATURATION` ocorrências para que um chunk que repete o
    par dezenas de vezes não domine a ordenação por volume.
    """
    if len(terms) < 2 or not content:
        return 0.0

    folded = fold(content)
    events = sorted(
        (pos, term_index)
        for term_index, term in enumerate(terms)
        for pos in _all_positions(folded, term)
    )

    adjacent = 0
    for i in range(len(events) - 1):
        pos_a, term_a = events[i]
        pos_b, term_b = events[i + 1]
        if term_a == term_b:
            continue
        if pos_b - pos_a <= len(terms[term_a]) + ADJACENCY_SLACK:
            adjacent += 1

    if adjacent == 0:
        return 0.0

    return PHRASE_BOOST_CAP * min(1.0, adjacent / PHRASE_BOOST_SATURATION)


def score_result(
    scope_name: str,
    scope_type: str,
    language: str,
    content: Optional[str],
    terms: Sequence[str],
    *,
    use_segments: bool = False,
    project_tokens: Optional[AbstractSet[str]] = None,
    name_vocab: Optional[AbstractSet[str]] = None,
    query_segments: Optional[Sequence[str]] = None,
) -> float:
    """Boost total de reordenação de um candidato. Zero quando não há termos úteis."""
    if not terms:
        return 0.0

    is_code = language not in PROSE_LANGUAGES and scope_type != "module"
    body = content or ""

    return (
        title_boost(
            scope_name,
            terms,
            is_code,
            use_segments=use_segments,
            project_tokens=project_tokens,
            name_vocab=name_vocab,
            query_segments=query_segments,
        )
        + proximity_boost(body, terms)
        + phrase_boost(body, terms)
    )


def rerank(
    results: List,
    query: str,
    *,
    use_segments: Optional[bool] = None,
    project_tokens: Optional[AbstractSet[str]] = None,
) -> List:
    """
    Reordena candidatos já fundidos pelo RRF, do maior boost para o menor, usando o
    score RRF como desempate.

    Deixar o boost dominar é deliberado e foi medido contra as alternativas: ponderar
    o RRF pelo boost (`rrf * (1 + boost)`) e desligar o rerank em prosa ficaram
    ambos ATRÁS desta versão em todas as quatro classes do golden set
    (MRR total 0.565 e 0.550 contra 0.605). O casamento literal em nome de símbolo
    carrega mais sinal do que a intuição sugere, inclusive em linguagem natural.

    Quando `ATLAS_RERANK_SEGMENTS=1` (ou `use_segments=True`), soma o bônus por
    segmentos de identificador (preservando caixa original da query para dividir
    `camelCase`/`PascalCase`/acrônimos) e desvaloriza `project_tokens` (com fallback).
    Recebe e devolve `SearchResult`, mas depende apenas dos atributos —
    deliberadamente não importa `models`, para manter o módulo livre de
    dependência de esquema.
    """
    segments_on = rerank_segments_enabled() if use_segments is None else use_segments
    effective_project_tokens = project_tokens if segments_on else None
    terms = query_terms(query, project_tokens=effective_project_tokens)
    if not terms or not results:
        return results

    raw_tokens = (
        [t.strip(_TOKEN_TRIM) for t in _WHITESPACE.split(query.strip()) if t]
        if segments_on
        else []
    )
    query_segments = (
        _query_segments(raw_tokens, project_tokens=effective_project_tokens)
        if segments_on
        else None
    )
    name_vocab = (
        build_name_segment_vocab(r.scope_name for r in results) if segments_on else None
    )

    scored = [
        (
            score_result(
                r.scope_name,
                r.scope_type,
                r.language,
                r.content,
                terms,
                use_segments=segments_on,
                project_tokens=effective_project_tokens,
                name_vocab=name_vocab,
                query_segments=query_segments,
            ),
            r.score,
            index,
            r,
        )
        for index, r in enumerate(results)
    ]

    # `index` como último desempate mantém a ordenação estável: com boosts e scores
    # iguais, a saída é exatamente a ordem de entrada do RRF.
    scored.sort(key=lambda row: (-row[0], -row[1], row[2]))
    return [row[3] for row in scored]
