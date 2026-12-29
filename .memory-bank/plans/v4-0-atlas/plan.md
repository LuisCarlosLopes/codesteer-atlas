# Plano de Implementação — CodeSteer Atlas v4.0

> Base: `origin/main` (`eda4d6f`, tag `v3.0`, versão `3.0.0`)
> Branch concentradora: `v4.0`
> Documento de referência: `spannercg_vs_codesteer_atlas.md` — **Seção 2.4** ("Aprendizados e Ideias Aproveitáveis para o `codesteer-atlas`")

## 1. Objetivo

Evoluir o `codesteer-atlas` para a versão **4.0.0**, incorporando as melhorias recomendadas no item 2.4 da análise comparativa com o `spannercg`, **preservando integralmente** os princípios da Constitution v2.2.0:

- **Princípio I — Local-First / Offline-First**: nenhum egress implícito; operação 100% local por padrão.
- **Princípio II — Estrutura antes de heurística**: toda aresta heurística carrega `origin` explícito (ex.: `framework_heuristic`).
- **Princípio III — Eficiência de contexto e medição**: mudanças em ranking/busca entram atrás de flag de ambiente e são medidas por classe no golden set (`scripts/eval_search.py --baseline tests/eval/baseline.json`).
- **Princípio IV — Isolamento de `stdout`**: logs/avisos estritamente em `stderr`.
- **Princípio V — Multiplataforma e inicialização instantânea**: macOS/Linux/Windows, imports preguiçosos em `server.py`.
- **Princípio VI — Degradação explícita**: avisos, bloqueios e fallbacks visíveis em `IndexStats`, `atlas_status` e payloads de erro/aviso.

## 2. Mapeamento dos Itens 2.4 para Branches Menores

| Onda | Branch | Itens do Doc 2.4 | Responsável |
| --- | --- | --- | --- |
| Onda 0 | `v4.0` | Bootstrap da branch concentradora + plano e tracker em `.memory-bank/plans/v4-0-atlas/` | Coordenador |
| Onda 1 | `feat/v4-ast-imports-frameworks` | **2.4.1** — AST em +7 grupos (`rust`, `php`, `ruby`, `c`, `cpp`, `kotlin`, `swift`, `scala`), aliases `tsconfig`/`jsconfig`, barrels/re-exports, monorepo workspaces e `FrameworkResolvers` plugáveis (`origin="framework_heuristic"`) | `ast-graph-engineer` |
| Onda 1 | `feat/v4-ranking-ppr` | **2.4.4** (`name_segment_vocab` + `projectNameTokens` no rerank lexical) + **2.4.6** (Personalized PageRank / RWR no braço `structural`), atrás de flags e medidos por classe | `search-ranking-engineer` |
| Onda 1 | `feat/v4-expand-context-safety` | **2.4.5** — Esqueletização adaptativa, janelamento ao redor de *call sites*, sinalização estruturada de *drift* / *polymorphic boundaries* e redação de segredos em `atlas_expand`/`atlas_context` | `context-runtime-engineer` |
| Onda 2 | `feat/v4-scip-guard-census` | **2.4.2** (`scip-guard` local contra downgrade silencioso de `calls` SCIP) + **2.4.3** (CLI `atlas-census` para classificação de corpus e sugestão/geração de `.atlasignore`) | `ast-graph-engineer` |
| Onda 2 | `feat/v4-multisession-watcher` | **2.4.7** — `pending_files` no `watcher.py`, detecção de working tree sujo em `is_stale` e coordenação leve multi-sessão por `.code-index/` | `context-runtime-engineer` |
| Onda 3 | `chore/v4-release-integration` | Consolidação `4.0.0` (`pyproject.toml`, `__init__.py`, `CHANGELOG.md`, `README.md`, `CLAUDE.md`) e ADR/nota para **2.4.8** | Coordenador |

## 3. Time de Subagentes (Máximo: 5)

1. **`ast-graph-engineer`** (`codesteer.implementer`, workspace `share`): Onda 1 (`feat/v4-ast-imports-frameworks`) e Onda 2 (`feat/v4-scip-guard-census`).
2. **`search-ranking-engineer`** (`codesteer.implementer`, workspace `share`): Onda 1 (`feat/v4-ranking-ppr` + `eval_search.py`).
3. **`context-runtime-engineer`** (`codesteer.implementer`, workspace `share`): Onda 1 (`feat/v4-expand-context-safety`) e Onda 2 (`feat/v4-multisession-watcher`).
4. **`consistency-validator`** (`codesteer.verifier`, workspace `inherit`): gate de consistência e validação após cada branch e no fechamento da `v4.0`.
5. **`code-reviewer`** (`codesteer.code-reviewer`, workspace `inherit`): code review independente após a validação de cada branch e no diff consolidado `origin/main..v4.0`.

## 4. Gates de Qualidade por Branch

Cada branch menor só é integrada em `v4.0` via `git merge --no-ff` após:

1. **Consistência e Validação (`consistency-validator`)**:
   - Aderência à Constitution v2.2.0 (Princípios I–VI).
   - `uv run pytest -v --cov=src/codesteer_atlas --cov-fail-under=85`
   - `uv run --with ruff==0.16.1 ruff check`
   - `uv run --with mypy==2.3.0 mypy src/codesteer_atlas`
   - `uv run python deploy_mcp.py --check`
   - `tests/test_resolution_coverage.py` e lazy imports em `server.py`.
   - `scripts/eval_search.py --baseline tests/eval/baseline.json` (obrigatório em mudanças de ranking/busca/estrutural).
   - `CHANGELOG.md` atualizado sob `[Unreleased]`.
2. **Code Review (`code-reviewer`)**:
   - Parecer `APPROVED` sem bloqueadores de segurança, regressão, quebra de contrato MCP ou código especulativo.

## 5. Decisão sobre o Item 2.4.8 (Kernel Nativo Rust/PyO3 — Condicional)

- **Status na v4.0**: fora do escopo de código (condicional/adiado).
- **Racional**: o `codesteer-atlas` já utiliza bindings C nativos do `tree-sitter` via Python (não WASM como o `spannercg`). O gargalo dominante de indexação está na geração de embeddings (`fastembed`) e na recriação do índice FTS no LanceDB (`lance#7313`), não no parsing AST. Um kernel Rust/PyO3 só será reavaliado se benchmarks futuros em mega-repos mostrarem parsing/resolução dominando o tempo total.

## 6. Matriz de Riscos

| Risco | Mitigação |
| --- | --- |
| Divergência de node kinds em gramáticas `tree_sitter_language_pack` | Sondar cada uma das 8 gramáticas no Python do `.venv` antes de implementar `_walk_tree`. |
| Descompasso entre `_IMPORT_RESOLVERS` e `IMPORT_RESOLUTION_TIERS` | Atualizar `config.py` e validar `tests/test_resolution_coverage.py`. |
| Regressão oculta em uma classe do golden set | Flags de ambiente obrigatórias (`ATLAS_RERANK_SEGMENTS`, `ATLAS_STRUCTURAL_MODE`) e avaliação por classe via `scripts/eval_search.py`. |
| Queda de cobertura abaixo de 85% | Cobrir cada módulo novo (`frameworks.py`, `expand_helpers.py`, `scip_guard.py`, `census.py`, `session_cache.py`) com testes unitários abrangentes (>90%). |
| Contaminação de `stdout` ou startup lento no MCP | Imports preguiçosos em `server.py`; avisos e logs exclusivamente em `stderr`. |
| Quebra de compatibilidade Windows/POSIX | Evitar `fcntl` direto (usar `filelock`), usar `Path`/`PurePosixPath`, tratar checagem de PID por plataforma. |
| Conflitos entre branches paralelas em `config.py` e `CHANGELOG.md` | Adicionar blocos novos ao final de `config.py` e resolver merges com `--no-ff` preservando todas as adições. |

## 7. Critérios de Aceite da v4.0

- [ ] Todas as 5 branches de feature + `chore/v4-release-integration` aprovadas por `consistency-validator` e `code-reviewer`.
- [ ] Merge `--no-ff` de cada branch na concentradora `v4.0`, preservando histórico legível por entrega.
- [ ] `pytest --cov=src/codesteer_atlas --cov-fail-under=85`, `ruff==0.16.1`, `mypy==2.3.0` e `deploy_mcp.py --check` verdes na `v4.0`.
- [ ] `eval_search.py --baseline tests/eval/baseline.json` sem regressão por classe no estado default da v4.0.
- [ ] `atlas-census --workspace . --json` validado como smoke test CLI.
- [ ] Diretórios untracked pré-existentes (`.playwright-mcp/` e `sites/`) intocados; nenhum `git push` realizado sem solicitação.
