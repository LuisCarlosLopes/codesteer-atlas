# Acompanhamento de Tarefas — CodeSteer Atlas v4.0

Legenda: `[ ]` pendente · `[/]` em andamento · `[x]` concluído · `[!]` bloqueado

## Onda 0 — Bootstrap

- [x] Criar branch concentradora `v4.0` a partir de `origin/main` (`eda4d6f`)
- [x] Executar suíte baseline (`uv run pytest -q`) na `v4.0` — 760 passed, 1 skipped (21.24s)
- [x] Criar plano em `.memory-bank/plans/v4-0-atlas/plan.md`
- [x] Criar tracker em `.memory-bank/plans/v4-0-atlas/task.md`
- [x] Commit inicial dos artefatos de planejamento na `v4.0`

## Onda 1 — Entregas Paralelas

| Branch | Itens Doc 2.4 | Subagente | Implementação | Consistência/Validação | Code Review | Merge `v4.0` | Evidências / SHA |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `feat/v4-ast-imports-frameworks` | 2.4.1 (AST +8 langs, aliases/barrels/workspaces, `FrameworkResolvers`) | `ast-graph-engineer` | `[x]` | `[x]` (`PASS`, `785 passed`, 88.69%) | `[x]` (`APPROVED`) | `[x]` | `f339859` → merge `ed6e836` |
| `feat/v4-ranking-ppr` | 2.4.4 (`name_segment_vocab` + `projectNameTokens`) + 2.4.6 (PPR/RWR) | `search-ranking-engineer` | `[x]` | `[x]` (`PASS`, `780 passed`, 88.39%) | `[x]` (`CHANGES_REQUESTED`→corrigido em `31a451b`) | `[x]` | `31a451b` → merge `b345f36` |
| `feat/v4-expand-context-safety` | 2.4.5 (esqueletização, janelamento *call sites*, *drift*, *polymorphic boundaries*, segredos) | `context-runtime-engineer` | `[x]` | `[x]` (`PASS`, `806 passed`, 88.59%) | `[x]` (`APPROVED` em `97ab158`) | `[x]` | `97ab158` → merge `0c5111f` |

## Onda 2 — Entregas Paralelas (pós-merge da Onda 1)

| Branch | Itens Doc 2.4 | Subagente | Implementação | Consistência/Validação | Code Review | Merge `v4.0` | Evidências / SHA |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `feat/v4-scip-guard-census` | 2.4.2 (`scip-guard`) + 2.4.3 (`atlas-census`) | `ast-graph-engineer` | `[x]` | `[x]` (`PASS`, `866 passed`, 89.43%) | `[x]` (`APPROVED`) | `[x]` | `fdd8f6b` → merge `5f01f5e` |
| `feat/v4-multisession-watcher` | 2.4.7 (`pending_files`, `working_tree_dirty`, coordenação multi-sessão) | `context-runtime-engineer` | `[x]` | `[x]` (`PASS`, `867 passed`, 89.30%) | `[x]` (`APPROVED`) | `[x]` | `dd0c5ce` → merge `81a3109` |

## Onda 3 — Consolidação e Release `4.0.0`

- [x] Criar branch `chore/v4-release-integration` a partir de `v4.0`
- [x] Atualizar versão para `4.0.0` (`pyproject.toml`, `plugin.json`, `.claude-plugin/plugin.json`)
- [x] Adicionar `framework_heuristic` em `viewer.py` e hardenings `MEDIUM` de `session_cache.py` / `census.py`
- [x] Consolidar `CHANGELOG.md` em `[4.0.0]`
- [x] Atualizar `README.md` com as novidades e flags da v4.0
- [x] Registrar decisão formal sobre item 2.4.8 (Kernel Rust/PyO3 condicional)
- [x] Validação final (`consistency-validator`) em `origin/main..chore/v4-release-integration` — `PASS` (`883 passed`, **89.57%**, `ruff`, `mypy`, `deploy_mcp.py --check`, `atlas-census`, `eval_search.py`)
- [x] Code review final (`code-reviewer`) em `origin/main..chore/v4-release-integration` — `APPROVED` (zero `CRITICAL`/`HIGH`/`MEDIUM`)
- [x] Merge `--no-ff` de `chore/v4-release-integration` em `v4.0`
- [x] Verificação final de `git status` e `git log --graph --oneline origin/main..v4.0` (sem `git push`)

## Registro de Métricas de Ranking (`scripts/eval_search.py`)

| Branch / Config | Flags | Status vs `baseline.json` | Observações |
| --- | --- | --- | --- |
| `v4.0` baseline | padrão | `PASS` (ref) | `MRR 0.4165 / Recall@5 0.6071` (`2606` chunks) |
| `feat/v4-ranking-ppr` | `ATLAS_RERANK_SEGMENTS=1` | opt-in (`"0"`) | `MRR 0.4197 / Recall@5 0.5714` (`cross_file` Recall@5 `0.2000→0.0000`) |
| `feat/v4-ranking-ppr` | `ATLAS_STRUCTURAL_MODE=ppr` | opt-in (`"spreading"`) | `MRR 0.4260 / Recall@5 0.6071` (`natural` `0.1375→0.0764` vs `spreading` `0.4405`) |
| `v4.0` final | padrão | `PASS` (zero regressão) | `MRR 0.4165 / Recall@5 0.6071` (`2846` chunks, `36.75 ms`, idêntico ao default v3) |
