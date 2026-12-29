# Changelog

Todas as mudanças relevantes deste projeto são documentadas neste arquivo.

O formato segue [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/) e o
projeto adota [Versionamento Semântico](https://semver.org/lang/pt-BR/).

## [Unreleased]

## [4.0.0] - 2026-12-29

Análise estática ampliada (AST em +8 linguagens, aliases JS/TS, barrels,
monorepos e `FrameworkResolvers`), proteção `scip-guard`, diagnóstico de corpus
`atlas-census`, ranking por segmentos e PPR estrutural opt-in (medidos no
golden set), segurança de contexto (redação de segredos, `drift`, esqueletização
e fronteiras polimórficas) e coordenação leve multi-sessão com detecção de
working tree sujo. O kernel nativo Rust/PyO3 (item 2.4.8) permanece condicional
e fora do escopo da v4.0 (o Tree-sitter C nativo não é o gargalo atual).

### Added

- Legenda e traçado dedicados (`framework_heuristic`, traço-ponto) para arestas
  heurísticas de framework no visualizador offline `graph.html` (`viewer.py`).

- Coordenação multi-sessão, `pending_files` e detecção de working tree sujo:
  novo módulo `session_cache.py` (`MtimeJsonCache`, `is_pid_alive` multiplataforma
  com `OpenProcess` no Windows, registro `.sessions.json` com `filelock`, debounce
  cross-processo `.reindex.last` e `get_dirty_indexed_files` via
  `git status --porcelain --untracked-files=no -z`), rastreamento de
  `pending_files` em `watcher.py` (com registro ativo por `index_dir`) e novos
  campos em `atlas_status` (`stale_reasons`, `pending_files_count`,
  `pending_files` capado em 20 e `active_sessions`).
- **`scip-guard`** (`scip_guard.py`, `ATLAS_SCIP_GUARD="protect"|"strict"`,
  `ATLAS_ALLOW_SCIP_DOWNGRADE`, `--allow-scip-downgrade`): protege cobertura SCIP
  prévia (`calls` com `origin="scip"`) contra downgrade silencioso quando a
  indexação atual roda com `ATLAS_SCIP` desligada ou falha (`toolchain_missing`,
  `timeout`, `parse_failed`, `edges == 0`). Em `protect` preserva arestas cujos
  extremos ainda existem no grafo; em `strict` preserva e bloqueia com erro
  acionável (`ScipDowngradeError`, exit `1` no CLI). Exposto em `IndexStats` e
  `atlas_status.scip_guard` quando presente em `graph.json`.
- **CLI `atlas-census`** (`census.py`, registrado em `[project.scripts]`):
  classifica o corpus por linguagem e tier de resolução (`treesitter`, `none`,
  `scip_capable`), detecta ruído com heurísticas lineares O(N) (fixtures, código
  gerado, bundles minificados e arquivos grandes/oversized) e gera/atualiza
  `.atlasignore` de forma idempotente (`--json`, `--suggest-ignore`,
  `--write-atlasignore`, `--dry-run`).

- **Reordenação lexical por segmentos de identificador e `project_tokens`** (`ranking.py`,
  `ATLAS_RERANK_SEGMENTS`, default `"0"`): decompõe `camelCase`, `PascalCase`, `snake_case`,
  `kebab-case`, `dot.notation`, caminhos e acrônimos (`HTTPServer` → `["http", "server"]`),
  constrói vocabulário determinístico de segmentos (`build_name_segment_vocab`) e desvaloriza
  tokens do nome do repositório derivados de `manifest.repos_indexed` com cache por `mtime`/tamanho
  (`extract_project_name_tokens`, com fallback quando a query só contém tokens do projeto).
- **Random-Walk-with-Restart / Personalized PageRank no braço estrutural** (`structural.py`,
  `ATLAS_STRUCTURAL_MODE`, valores `"spreading"` | `"ppr"`, default `"spreading"`):
  `personalized_pagerank` respeita `is_noise_hub` (tratando hubs de ruído e nós dangling por
  teleporte às sementes) e `STRUCTURAL_MAX_NEIGHBORS_PER_NODE`, com parada por variação L1
  `< STRUCTURAL_PPR_TOLERANCE`. Defaults `"0"` e `"spreading"` mantidos pelo Princípio III da
  Constitution (medição em índice limpo de 2.583 chunks, `tests/eval/golden_queries.yaml`):
  - Baseline v3 (`segments=0`, `structural=off`): MRR `0.4165`, Recall@5 `0.6071`
    (`cross_file` `0.0400`/`0.2000`, `exact_symbol` `0.7000`/`1.0000`,
    `natural` `0.0764`/`0.1250`, `partial_identifier` `0.7438`/`1.0000`).
  - `ATLAS_RERANK_SEGMENTS=1` (`structural=off`): MRR `0.4197` (`+0.0032`), Recall@5 `0.5714`
    (`-0.0357`); regrediu `cross_file` Recall@5 (`0.2000` → `0.0000`).
  - `ATLAS_STRUCTURAL_MODE=spreading` (`--structural`): MRR `0.4405` (`+0.0240`), Recall@5 `0.6071`.
  - `ATLAS_STRUCTURAL_MODE=ppr` (`--structural`): MRR `0.4260` (`-0.0145` vs `spreading`),
    Recall@5 `0.6071`; melhorou `partial_identifier` (`+0.0104`), mas regrediu `natural`
    (`0.1375` → `0.0764`) e latência (`31.31` → `48.15 ms`).
  - Combinado (`segments=1`, `ppr`, `--structural`): MRR `0.4305` (`+0.0140` vs baseline),
    Recall@5 `0.6071`.
- Suporte AST por símbolo para mais 8 linguagens (`rust`, `php`, `ruby`, `c`,
  `cpp`, `kotlin`, `swift`, `scala`), com escopo hierárquico (`Parent.child`)
  e extração local de `#include "..."` em C/C++ (tier `treesitter`).
- Resolução avançada de imports JS/TS em `graph.py`: leitura de `tsconfig.json`
  e `jsconfig.json` (JSONC com comentários e trailing commas, `extends` local
  com proteção contra path traversal e ciclos), `baseUrl`/`paths` com wildcards,
  pacotes de monorepo (`package.json` `workspaces` e `pnpm-workspace.yaml`) e
  cadeias de barrels/re-exports limitadas à profundidade 3 sem ciclos.
- Sistema plugável `FrameworkResolvers` (`frameworks.py`) para Next.js/React App
  Router, NestJS, FastAPI, Django e Spring, emitindo arestas com
  `origin="framework_heuristic"`, métricas `metrics.frameworks_detected` e
  degradação isolada por resolver em `stderr`.
- Segurança de contexto e expansão adaptativa em `atlas_expand` e `atlas_context`:
  novo módulo puro `expand_helpers.py` com redação determinística de segredos
  (`[REDACTED_SECRET]`, warning `secrets_redacted`), sinalização estruturada de
  `drift` em `file_changed`, esqueletização adaptativa e janelamento por
  `focus_lines` para funções/métodos longos (`ATLAS_EXPAND_SKELETON`, continuação
  `:0:raw`), e seção opcional `polymorphic_boundaries` em `atlas_context`.

### Fixed

- O tokenizer embarcado preserva seus bytes no checkout Windows, evitando que
  a conversão de finais de linha invalide o checksum e degrade a contagem exata.
- O visualizador do grafo volta a reconhecer hubs de ruído pelo mesmo predicado
  do grafo, preservando marcações explícitas sem criar ciclo de imports.

## [3.0.0] - 2026-10-15

Contexto por tarefa, histórico Git local, camada semântica opcional e entrega
compacta com expansão seletiva. Inclui o avaliador Jev com rubrica v2 por padrão
quando habilitado, gates opcionais, corte de relevância e observabilidade.
O pacote é 3.0.0; o formato do índice é 2.3.0. Converter índices legados exige
reindexação completa sem recorte de paths. Recursos opcionais seguem desligados
por padrão; o processamento local permanece disponível.

### Added

- **`atlas_context`** — pacote da tarefa em uma chamada (`target` + `intent`
  ∈ `edit`/`debug`/`review`/`understand`), com teto `CONTEXT_RESPONSE_MAX_CHARS`.
  Substitui encadear `atlas_graph` + `atlas_brief` quando o símbolo já é conhecido.
- **`atlas_graph(mode="affected")`** — raio de impacto por BFS reversa. Um commit
  é história, não dependência: `affected` e `hubs` ignoram nós `commit` e arestas
  `touches` (não entram no grau).
- **Camada semântica opt-in** (`semantic.py`), ligada só com `ATLAS_SEMANTIC=1`.
  Cadeia de origem: sampling MCP síncrono → `ATLAS_SEMANTIC_LOCAL_URL` →
  `ATLAS_SEMANTIC_API_URL`. `ATLAS_SEMANTIC_API_KEY` vai só no header;
  `ATLAS_SEMANTIC_MODEL` troca o payload para `model` + `messages` (OpenAI-compatible /
  OpenRouter). Sem origem, o índice estrutural permanece completo.
  `atlas_status.semantic` declara `enabled`, `origin`, `egress`, `index` e
  `last_generation`. Warnings de busca: `semantic_layer_unavailable` e
  `semantic_arm_unavailable` (vector+FTS seguem disponíveis).
- **Arqueologia de Git** (local, sem env). A indexação lê a janela do repositório
  e publica `.code-index/history.json` + tabela `commits_*`. `atlas_search` pode
  devolver hits `type="commit"` / `language="git"`. `atlas_context(intent="debug")`
  projeta `sections.recent_history` (commits ligados por `touches`). Degradação
  declarada: `git_history_unavailable`, `git_history_partial`, `git_history_stale`,
  `git_history_empty`. `atlas_index` reporta `git_history_status`,
  `git_history_commits` e `git_history_touches`.

- Central de release notes com histórico por versão e filtros por tipo
  de mudança em `docs/release-notes.html`. Os detalhes da branch 3.0, migração
  do índice e configuração do Jev estão em `docs/release-notes-v3.html`.

- `ATLAS_RELEVANCE_GATE=identifier` dispensa o Jev para toda consulta que seja um
  identificador (`reason=identifier_query`). Opcional e desligado: no replay de
  24/09, cortou as chamadas de 28 para 13, mas baixou o MRR de 0,613 para 0,569 e
  subiu os tokens de metadados em 32%, porque essas consultas perdem o corte e a
  rubrica v2.

- `ATLAS_RELEVANCE_GATE` opt-in (default off) evita Jev para função, método ou
  classe de nome exato único no pool, mantendo promoção determinística do alvo.
  Configuração aparece no status e motivo de dispensa no ledger sem custo remoto.
- Orientação de expansão seletiva (um ou dois símbolos por necessidade) e harness
  pareado de gate/expansão em lotes de 5, 2 e 1. Uma avaliação remota por consulta;
  custos contrafactuais separados dos reais, com parada em custo desconhecido.
  [Avaliação pareada](tests/eval/context_policy_20260921.md): 7,63% menos tokens
  em metadados com gate e lote dois, com mais chamadas de expansão; métricas
  de qualidade iguais entre variantes, com lacunas explicitadas por classe.

- **Perfil compacto de contexto** (`ATLAS_CONTEXT_OPTIMIZATION`, default False):
  `atlas_search` e `atlas_context` aceitam `response_profile`
  (`default`|`compact`|`full`). No compacto: projeção enxuta com `ref` de
  expansão, deduplicação conservadora por cobertura de conteúdo, orçamento a
  70% do teto vigente e, com Jev ligado, corte padrão abaixo da metade da escala
  sem reposição; `ATLAS_RELEVANCE_CUT=0` usa seleção conservadora. Nova tool `atlas_expand` resolve até 5 refs
  por id no índice (sem embedding/Jev), valida hash do arquivo e path no
  workspace. Independente de `ATLAS_RELEVANCE`. Exemplo MCP default OFF.
- **Avaliador opcional de relevância Jev** (`ATLAS_RELEVANCE`, default False):
  quando ligado, `atlas_search` envia a consulta e os candidatos do pool
  pós-RRF à API System One do OpenRouter e reordena por evidência antes do
  `top_k` e do orçamento existentes. Lotes de até 192 KB (máx. 2 chamadas,
  timeout compartilhado de 3 s); baixa confiança isola o candidato sem
  invalidar o lote. Falha de contrato ou timeout volta ao reranker local
  para o lote afetado. Cada busca emite uma linha JSON de custo em stderr
  (conhecido, parcialmente conhecido, zero sem chamada, ou desconhecido);
  `atlas_status.relevance` declara configuração sem rede.
  `ATLAS_RERANK=0` continua desligando toda reordenação.
  Modelo via `ATLAS_RELEVANCE_MODEL` (default `~typesafe/jev-latest`; pin
  versionado `typesafe/jev-1.13` permanece aceito). `probabilities` de Score
  segue o contrato TypeSafe (chaves `"0"`..`"n-1"` + `legend`).
- Guia de primeiros passos em português, com configuração por editor, primeira
  busca e ajuda com erros comuns, acessível pelo README e pela documentação visual.
- **Observabilidade de tokens por consulta** (`ATLAS_OBSERVABILITY=1`, opt-in):
  mede a string JSON final devolvida por `atlas_search`, `atlas_context`,
  `atlas_brief` e `atlas_graph` — caracteres/bytes exatos e tokens (exatos via
  tokenizer local embarcado ou `ATLAS_TOKENIZER_PATH`, com estimativa
  `ceil(chars/4)` apenas se indisponível, identificada como tal). Evento v1 em memória (último
  por tool) e JSONL local com retenção limitada
  (`.code-index/observability/events.jsonl`, ≤3 MiB com rotação). Bloco
  `atlas_status.observability` só aparece quando o flag está ligado.
- **Teto global de resposta em `atlas_search`** (24.000 caracteres/bytes,
  6.000 tokens exatos com tokenizer configurado): corte determinístico de
  resultados inteiros pela cauda, preservando ordem/identidade dos
  sobreviventes; `truncated.results` declara quantos foram removidos.
  `atlas_context`/`atlas_brief`/`atlas_graph` reaproveitam seus tetos de
  caracteres existentes e ganham o mesmo bloco `budget` (`mode`, `max_chars`,
  `max_bytes`, `max_tokens`, `tokenizer_sha256`, `used_chars`) na resposta.
- `scripts/eval_search.py --delivery`: mede MRR/recall@5 da resposta
  REALMENTE ENTREGUE (pós-montagem e pós-orçamento) nos modos
  metadata/content, sobre os mesmos candidatos do ranking pré-budget — nunca
  altera a medição histórica. `--benchmark` mede o overhead de observabilidade
  (desligada / estimativa / tokenizer local) sobre payloads sintéticos fixos.
- Dependência direta `tokenizers>=0.22.2,<0.23` (já transitiva via fastembed).
- **Tokenizer padrão embarcado**: SmolLM2-135M (Apache-2.0, revisão e SHA-256
  fixos) incluído no pacote, carregado de forma preguiçosa, sem download em
  runtime. `ATLAS_OBSERVABILITY=1` basta para registrar contagem exata segundo
  essa referência; `ATLAS_TOKENIZER_PATH` substitui o padrão. Eventos identificam
  origem (`bundled`/`custom`), nome, revisão e hash, sem registrar paths.
  Os limites de tokens das respostas passam a valer por padrão mesmo com o
  registro desligado; falha no recurso/override degrada para estimativa e
  limite por bytes. A contagem não representa faturamento do modelo cliente.

### Changed

- `CURRENT_INDEX_VERSION` passa de `2.2.0` para **`2.3.0`** (campos `purpose` /
  `purpose_hash` / `purpose_vector` e sidecar `semantic.json`).
  **`MIN_INDEX_VERSION` continua `2.0.0`**: índices 2.0.x–2.2.x seguem buscáveis.
  Converter para 2.3.0 exige `atlas-index --full` sem `--paths` — recorte
  incremental não mistura schemas.

- Site do Atlas recriado com a identidade visual, tipografia e logos do CodeSteer,
  narrativa sobre contexto do repositório e navegação responsiva. A documentação
  técnica completa permanece disponível em `docs/documentacao.html`.
- Guia de primeiros passos e documentação técnica alinhados à mesma identidade
  do site, com navegação compartilhada, diagramas na nova paleta e leitura
  responsiva de exemplos e tabelas.

- Respostas compactas (`atlas_search` e `atlas_context` no perfil compacto, e
  `atlas_expand`) só trazem o bloco `budget` quando algo foi cortado para caber;
  o perfil `full`, `atlas_graph` e `atlas_brief` não mudam. No replay de 24/09
  (v2 + corte), os metadados de `top_k=5` caíram de 9.933 para 6.879 tokens
  (−31%) e os de `top_k=10` de 14.163 para 11.100 (−22%); os cenários com
  expansão, de 24.184 para 21.123 (−13%), com os mesmos 8 completos.
- Em `atlas_expand`, classe com mais de 6.000 caracteres e métodos indexados abre
  como cabeçalho + `outline` (métodos com `ref`, `symbol`, `type` e `lines`);
  `next_ref` segue o corpo inteiro e `ATLAS_EXPAND_OUTLINE=0` desliga.
  `StorageBackend` foi de 4.819 tokens na primeira página (19.065 inteira) para
  1.965, e `ASTChunker` de 4.528 (13.453) para 1.433.
- A rubrica default do Jev passa a ser a v2: 4 níveis concretos com `what` e
  `examples`, instruções que admitem consulta em português ou identificador, e
  `kind`/`language` no estado de cada candidato. `ATLAS_RELEVANCE_RUBRIC=v1`
  volta à rubrica anterior; `atlas_status.relevance.rubric` declara a versão.
  Os limiares viram frações do nível mais alto da escala. No replay de 24/09
  (`top_k=10`, com o corte), o MRR foi de 0,500 para 0,613, linguagem natural de
  0,073 para 0,312 e os cenários completos de 7 para 8. A v2 custa ~2,3× por
  chamada (~US$ 0,001 por busca com `top_k=10`). Validado fora da amostra, com o
  Jev de verdade em 38 consultas novas
  ([holdout](tests/eval/golden_queries_holdout.yaml)): MRR 0,697 contra 0,507 do
  ranking local e 0,558 da v1 em `top_k=10`, com 39% menos tokens e nenhum alvo
  perdido.
- Uma chamada ao Jev leva o pool inteiro: o teto por requisição passa de 24 KB
  para 192 KB, abaixo do limite do modelo. Com `top_k=10`, a v1 fazia 2 chamadas
  sequenciais.
- Com o Jev ligado, o perfil compacto faz do `top_k` um teto: entre os `top_k`
  primeiros na ordem Jev, sai quem tem score abaixo da metade da escala (1,5 na
  v2, 1,0 na v1), sem repor a vaga nem cedê-la a commits. Exatos e candidatos
  sem avaliação ficam; `omitted.relevance` conta os cortes e
  `atlas_status.relevance.cut` declara a política. É o default;
  `ATLAS_RELEVANCE_CUT=0` volta à seleção conservadora. Com as notas Jev de
  24/09 reaplicadas no caminho de produção (v2), os metadados de `top_k=10`
  caíram 38% e os cenários com expansão 32%, sem perder alvo
  ([estudo](tests/eval/jev_curation_study_20260924.md)).
- `AGENTS.md` é a única fonte das instruções de agente e da arquitetura;
  `CLAUDE.md` apenas importa esse arquivo.

### Fixed

- Selos de categoria das release notes deixam de herdar o estilo dos cards
  de funcionalidades, evitando blocos verticais que pareciam barras de gráfico.

- Release notes consolidam as novidades já implementadas na branch v3.0,
  incluindo Jev com rubrica v2, contexto compacto e expansão seletiva, sem
  apresentá-las como funcionalidades futuras em uma versão separada.

- Explicação do Jev no site sincronizada com a rubrica v2, lotes de 192 KB,
  corte padrão do perfil compacto sem reposição e gates opcionais. O guia
  passa a mostrar a ativação com a fronteira de dados e o custo de API explícitos.

- Com o Jev ligado, o pool chega ao Jev já na ordem do rerank lexical, e o
  candidato que ele não avalia com confiança fica nessa ordem, não mais na
  posição RRF crua. O cross-encoder continua só no fallback. No replay de 24/09,
  identificadores parciais voltam de MRR 0,400 para 0,781, e o total em
  `top_k=10` vai de 0,375 para 0,496 (0,500 com o corte), acima dos 0,431 sem
  Jev. Sem Jev, o ranking não muda.
- Orientação de expansão começa com uma ou duas refs e exige lacuna de evidência
  para abrir mais; continuações deixam de recomendar leitura integral automática.

- `atlas_expand` recupera o intervalo original do símbolo, inclusive conteúdo
  truncado no índice, validando hash e caminho. Respostas grandes oferecem
  `next_ref` sem cache, vinculado ao hash, e offsets de conteúdo; continuações
  após alteração do arquivo são rejeitadas. O harness segue as páginas e só
  contabiliza evidência completa após receber a cadeia inteira.
- [Avaliação pareada de expansão](tests/eval/expansion_delivery_20260921.md):
  6/12 cenários completos contra 2/12 com conteúdo indexado; comparação inclui
  busca e expansões, sem chamadas Jev.

- Orientação de ferramentas e agentes esclarece que `response_profile=full`
  sobrescreve a flag de compactação; chamadas normais devem omitir o parâmetro.

- Perfil compacto usa `chunk_id` curto e mantém expansão de referências Base64
  antigas, validando manifesto, hash atual e isolamento do workspace. A seleção
  considera o pool antes do `top_k`, preserva incertos e exatos e usa fallback
  local quando tudo é rejeitado. Defaults e limiares Jev permanecem iguais.
- Servidor e harness compartilham montagem e finalização; contadores de omissão
  entram antes do corte definitivo. Telemetria mede o texto retornado e distingue
  sucesso de processamento de mudança de ranking. Benchmark separa projeção,
  deduplicação e seleção e contabiliza expansões e evidências incompletas.
- [Medição em 28 consultas](tests/eval/context_delivery_20260921.md): perfil
  compacto final reduziu 31,66% dos tokens de metadados e 12,21% com conteúdo,
  mantendo MRR/recall por classe sobre os mesmos candidatos (Jev desligado).

- Corrigidos os 13 erros de tipagem reportados pelo mypy nos contratos de
  links Markdown, grafo, histórico e status. O fallback de sampling fora de
  workers AnyIO agora aceita objetos awaitable além de corrotinas nativas.
- Wikilinks Obsidian com caminho de vault (`[[meta/glossary#termo]]`) passam a
  resolver a partir dos arquivos indexados (sufixo a partir da raiz da vault),
  em vez de concatenar no diretório da nota de origem. `#heading` vira aresta
  `links_to` no nó `section` correspondente e preenche `resolved_section`; se o
  heading não existir, a aresta cai no `doc`. Alvo inexistente continua sem nó
  fantasma; `[[nota]]` / `[[nota|alias]]` e `./`/`../` não mudam.
- `budget.used_chars` agora representa o comprimento real do JSON final
  devolvido (antes era calculado antes de o próprio valor ser gravado,
  ficando sempre uma medição defasada). Em produção o campo é montado pelo
  finalizador compartilhado (`response_budget.finalize_response`), que
  substitui o bloco parcial que `context.py` monta para seus chamadores
  diretos (ex.: testes).
- `background_reindex.log` passa a ter teto de 256 KiB: o spawn recorta o
  final do arquivo antes de appendar o run novo, para o log de reindex em
  background não crescer sem limite.

## [2.2.0] - 2026-08-30

Fase 3 do roadmap — "o índice reflete a realidade". Watcher, grafo de chamadas via
SCIP e imports multi-linguagem. As duas capacidades novas entram **desligadas por
padrão**: sem as flags, o comportamento é idêntico ao de 2.1.x. Esta versão também
publica os estágios opt-in da Fase 2 (recuperação medida), já mesclados na branch
antes do corte.

### Added

- **Watcher de workspace** (`watcher.py`), ativado por `ATLAS_WATCH=1`. Observa o
  workspace numa thread daemon do `watchdog`, coalesce a rajada de eventos em uma
  janela de `WATCH_DEBOUNCE_S` (2 s) e delega a reindexação incremental ao mesmo
  subprocesso já usado no startup — nunca indexa dentro do processo do servidor.
  Eventos filtrados por `should_ignore` + `.atlasignore`, o que inclui `.code-index/`
  e impede o loop de auto-reindexação. `watchdog` é um **extra opcional**
  (`pip install "codesteer-atlas[watch]"`); ausente, o servidor sobe igual e
  `atlas_status` reporta `watch: "unavailable"`.
- **Ingestão SCIP** (`scip_ingest.py`), ativada por `ATLAS_SCIP=1`. Detecta o
  indexador da linguagem (`scip-python`, `scip-typescript`, `scip-go`,
  `rust-analyzer`), invoca-o em subprocesso com timeout e lê o `index.scip` com um
  leitor próprio do wire format do protobuf — **sem dependência nova**. Produz as
  primeiras arestas `kind: "calls"` do grafo, com `origin: "scip"`.
- **Imports multi-linguagem** no grafo: Go, Java, C#, Kotlin, Scala, Rust, PHP,
  Ruby e Swift passam a produzir arestas `imports` (antes só Python/JS/TS). As
  famílias de namespace (Java, C#, Kotlin, Scala) resolvem por
  `manifest.files_declares`; as de convenção de path resolvem pela raiz do pacote
  inferida do manifesto de build (`go.mod`, `pom.xml`, `*.csproj`, `Cargo.toml`).
- **`origin` por aresta** (`"scip"` | `"treesitter"`), presente apenas em `calls` e
  `imports` — os kinds em que a qualidade da resolução varia. `explain` e `affected`
  reportam `origin: "unknown"` quando o campo não existe.
- **`resolution_coverage`** no `graph.json` e em `atlas_status`: quais linguagens do
  índice resolvem por `scip`, quais por `treesitter`, quais **não resolvem** (`none`)
  e quantos arquivos ficaram sem resolução (Princípio VI — degradação explícita).
- **`watch`** reportado por `atlas_status` (∈ `active|disabled|unavailable|failed`)
  e **`scip_status`/`scip_edges`** reportados por `atlas_index` (`scip_status` ∈
  `ok|disabled|toolchain_missing|timeout|parse_failed`).
- `graph.html` distingue a origem da aresta pelo traço (`scip` sólida, `treesitter`
  tracejada, sem origem pontilhada) e traz na legenda os tiers de cobertura,
  incluindo as linguagens que o índice **não** resolve. Segue autocontido e offline.
- Extra opcional `watch = ["watchdog>=4.0,<7"]` em `[project.optional-dependencies]`.
  `[project].dependencies` permanece inalterado — nenhuma dependência obrigatória nova.
- **(Fase 2)** Cross-encoder ONNX opt-in na reordenação pós-RRF, via `ATLAS_RERANK_MODEL`
  (`reranker.CrossEncoderReranker`, fastembed já presente). Ausente, o rerank
  lexical de `ranking.py` permanece inalterado. Falha de carga emite
  `cross_encoder_unavailable` e cai no lexical. Ver `dec-008`.
- **(Fase 2)** Braço estrutural opt-in na fusão RRF, via `atlas_search(..., structural=True)`
  (default `False`). Spreading activation sobre `graph.json`; grafo ausente emite
  `structural_arm_unavailable`. Ver `dec-009`.
- **(Fase 2)** Harness `scripts/eval_search.py --structural` e registro do reranker ativo no
  relatório. Baseline recapturada em `tests/eval/baseline.json` (1644 chunks,
  MRR 0.4289, defaults de produção).

### Changed

- `CURRENT_INDEX_VERSION` passa de `2.1.0` para **`2.2.0`** (novo campo
  `files_declares` no manifest). **`MIN_INDEX_VERSION` continua `2.0.0`**: índices
  2.0.x e 2.1.0 seguem buscáveis, **sem reindexação forçada**. Um grafo anterior a
  2.2.0 simplesmente não tem `origin` nem `resolution_coverage`, e `atlas_status`
  responde `{"status": "unknown", "reason": "index_version_below_2_2_0"}` em vez de
  listas vazias.

## [2.1.1] - 2026-08-26

### Fixed

- **`uvx --from git+... atlas-serve` morria no import** com
  `ImportError: cannot import name 'McpError' from 'mcp.shared.exceptions'`.
  Causa: `uvx` ignora o `uv.lock` e, com `mcp>=1.24.0,<3` no pyproject, resolve
  `mcp` 2.x (SDK 2, `McpError` → `MCPError`) e recua `fastmcp==2.14.1` (ainda
  importa `McpError`). Correção: restaurar o teto `mcp>=1.24.0,<2`. Smoke
  `tests/test_mcp_pin.py` impede o teto `<3` de voltar sem teste falhar.

## [1.4.2] - 2026-07-03

### Added

- Script `doc_agent.py` para automatizar a criação de notas da knowledge base a partir de
  metadados de PR.

### Fixed

- Backend de armazenamento LanceDB corrigido para busca híbrida e escrita atômica de manifest.

### Changed

- Migração da documentação para o modelo de knowledge base e busca com retorno somente de
  metadados por padrão.
- Instruções de busca de código (`CLAUDE.md`) revisadas.

## [1.4.1] - 2026-06-13

### Added

- Resolução do diretório de índice via **MCP roots** (`roots/list`) como fallback quando o
  servidor é registrado globalmente (sem `CLAUDE_PROJECT_DIR`/`WORKSPACE_FOLDER_PATHS`),
  evitando que o índice caia em `HOME`.
- Cabeçalhos com timestamp no log de reindex em background.

## [1.4.0] - 2026-06-13

### Added

- Resolução do diretório de índice a partir de variáveis de ambiente de projeto do editor
  (`CLAUDE_PROJECT_DIR`, `WORKSPACE_FOLDER_PATHS`).
- Resolução de wikilinks do Obsidian em referências markdown retornadas por `atlas_search`.

### Changed

- `CLAUDE.md`/`README.md` atualizados com boas práticas de uso do MCP `codesteer-atlas`.
- Instruções de instalação do plugin/Power e configuração de variáveis de ambiente no README.

## [1.3.0] - 2026-06-13

### Added

- Resultados de `atlas_search` em Markdown enriquecidos com referências cruzadas entre
  documentos (`markdown_references`).
- `CONTRIBUTING.md` com instruções de setup de desenvolvimento.

## [1.2.2] - 2026-06-12

### Changed

- Docstring de `atlas_status` refinada para deixar claro que é apenas diagnóstico, não
  pré-requisito para `atlas_search`.
- Docstring de `atlas_search` refinada quanto a uso e tratamento de erros.

## [1.2.0] - 2026-06-12

### Added

- Documentação visual do MCP (`docs/index.html` + `docs/styles.css`).

### Changed

- Docstrings de `atlas_search`/`atlas_map` reforçadas para uso proativo das ferramentas.

## [1.1.0] - 2026-06-12

### Changed

- Tratamento de erros e logging mais robustos em operações Git e no mecanismo de lock
  (`get_git_head_sha`, `is_reindex_locked` toleram falhas de SO sem quebrar o fluxo).

## [1.0.0] - 2026-06-10

Release inicial do CodeSteer Atlas.

### Added

- Indexação por AST via Tree-sitter (`ASTChunker`), chunking em granularidade de
  classe/função/método, com fallback para chunk de módulo inteiro.
- Embeddings locais (`fastembed`, `all-MiniLM-L6-v2`, 384 dimensões) com lazy loading e
  carregamento thread-safe.
- Armazenamento em LanceDB embutido (`StorageBackend`), com escrita atômica de
  `manifest.json`.
- Busca híbrida (vetorial + BM25) fundida via Reciprocal Rank Fusion (RRF).
- Servidor MCP (FastMCP) expondo `atlas_search`, `atlas_map`, `atlas_status`, `atlas_index`.
- Indexação incremental por hash sha256, com fast path por `mtime`/tamanho para pular
  releitura de arquivos inalterados.
- Suporte a `.atlasignore` para exclusão declarativa de arquivos.
- Lock entre processos (`reindex_lock`) para coordenar reindexações concorrentes.
- Reindex automático em background no startup do servidor, rodando em subprocesso
  separado (evita contenção de GIL e corrupção do protocolo stdio JSON-RPC).
- Suporte multi-linguagem: Python, JavaScript, TypeScript/TSX, Go, Java, C#, Dart, Pascal,
  VB6, Razor, XML, Markdown, SQL, entre outros.
- Script de deploy (`deploy_mcp.py`) para registrar o servidor em Cursor, Claude Desktop,
  Cline e Claude Code CLI.

[Unreleased]: https://github.com/LuisCarlosLopes/codesteer-atlas/compare/v3.0.0...HEAD
[3.0.0]: https://github.com/LuisCarlosLopes/codesteer-atlas/compare/v2.2.0...v3.0.0
[2.2.0]: https://github.com/LuisCarlosLopes/codesteer-atlas/compare/v2.1.1...v2.2.0
[2.1.1]: https://github.com/LuisCarlosLopes/codesteer-atlas/compare/v2.1...HEAD
[1.4.2]: https://github.com/LuisCarlosLopes/codesteer-atlas/compare/v1.4.0...34ef305
[1.4.1]: https://github.com/LuisCarlosLopes/codesteer-atlas/compare/v1.4.0...dbd5c9a
[1.4.0]: https://github.com/LuisCarlosLopes/codesteer-atlas/releases/tag/v1.4.0
[1.3.0]: https://github.com/LuisCarlosLopes/codesteer-atlas/compare/v1.0.0...eb37b4b
[1.2.2]: https://github.com/LuisCarlosLopes/codesteer-atlas/compare/v1.0.0...dc39cb1
[1.2.0]: https://github.com/LuisCarlosLopes/codesteer-atlas/compare/v1.0.0...497df8c
[1.1.0]: https://github.com/LuisCarlosLopes/codesteer-atlas/compare/v1.0.0...807c888
[1.0.0]: https://github.com/LuisCarlosLopes/codesteer-atlas/releases/tag/v0.1
