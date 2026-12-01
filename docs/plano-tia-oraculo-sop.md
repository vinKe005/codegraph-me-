# Plano: TIA endurecido + Oráculo Semântico + SOP (STANDBY)

Repo: C:\Users\toliveira\Desktop\GRAPHRAG\codegraph-me- (branch feat/hybrid-lineage)
Status: PLANEJADO, NÃO EXECUTAR até: gate da rodada atual verde + commit feito + dono dizer "pode executar".
Origem: architect (desenho) + planner (fatias). Decisões D1-D7 ainda NÃO tomadas pelo dono (padrão = recomendação).

## Arquitetura (resumo do architect)
- Fase 1 (TIA) JÁ EXISTE: find_tests (query.py:190), GraphTestRunner (test_runner.py:28, timeout 45s, truncamento por bytes 1600), graph_test_node (server.py:313), graph_test_area (:318), mutação rename/delete/commit/rollback (só com --enable-mutations).
- FALTA: morte da árvore de processos no Windows (test_runner.py:47-48 mata só o cargo; await gather(output) :52 e await output :41 podem travar), prazo global/limite/lock, commit devolver arquivos+nós (mutation.py:187), commit/rollback síncronos (server.py:334-338), qwen-graphrag-mcp/, AGENT_ORCHESTRATION.md. `graph_preview_mutation` NÃO existe (preview = o próprio rename/delete que devolve tx_id+diff).
- Oráculo = processo FastMCP separado, sem import do proxy; lê só .codegraph/codegraph.db (sqlite mode=ro). Tabela `nodes` tem docstring, start_line, end_line, language, kind, file_path, signature (src/db/schema.sql:20-41).
- Saída do oráculo: 1ª linha `RISCO: Baixo|Médio|Crítico|Indisponível`, justificativa <=1500 chars, `fontes: path:linha` (gerada pelo oráculo, não pelo modelo), nunca código. Falha graciosa sem isError.
- Segurança: read-only real, cerca aleatória no prompt, regex na saída, filtro anti-vazamento, proposed_change <=8KB, file_path relativo com is_relative_to, não indexar .env/SENSITIVE_PATHS.

## Decisões do dono (recomendação do architect/planner)
- D1 chamadas diretas chromadb + HTTP Ollama (sem LangChain)
- D2 commit devolve `arquivos:` e `nós:` (aditivo)
- D3 oráculo indisponível não bloqueia; usa safe_blast_radius
- D4 veredito é conselho; só "Crítico" pede confirmação humana
- D5 manter truncamento por bytes
- D6 prazo global 180s, máx 30 testes, asyncio.Lock
- D7 SOP cita rename/delete como preview, sem alias
- Extra: store do Chroma em <repo>/.codegraph-oracle/ (no .gitignore); embeddings = nomic-embed-text (qwen2.5-coder:3b NÃO é modelo de embedding)

## Fatias (ordem: 0 -> 1 -> 2 -> 3 -> 5 -> 6; fatia 4 em paralelo desde o início)
0. Congelar rodada atual: suíte verde + commit. Aceite: unittest + vitest verdes, git status limpo.
1. (mais arriscada) Windows: CREATE_NEW_PROCESS_GROUP + `taskkill /PID <pid> /T /F` (10s) + fallback kill; wait_for ~5s em wait e gather; limite de leitura após o pai sair (neto segurando o pipe). Arquivos: test_runner.py:32-53, tests/test_hybrid.py. Teste 1º: script que cria neto dormindo; run_command(timeout=1) levanta TimeoutError <8s e o PID do neto não existe mais; 2º caso: pai sai e neto segura o pipe, volta <8s. Executor: tdd-guide + security-reviewer. Dep: D5.
2. Prazo/limites/lock: GraphTestRunner(root, timeout=45, deadline=180, max_tests=30, clock injetável); asyncio.Lock; excedentes "NÃO EXECUTADO (limite) <label>"; cabeçalho ganha "| N não executados" (aditivo). Teste 1º: relógio fake (5 testes -> 2 executam, 3 não); 40 nós -> 30+10; duas run() concorrentes sem sobreposição. Executor: tdd-guide. Dep: D6.
3. Commit/rollback devolvem `arquivos:` e `nós:` (ids após sync, máx 50 + "… e N outros"), 1ª linha byte a byte igual; commit/rollback viram async com asyncio.to_thread. Arquivos: mutation.py:131-187, server.py:404-416. Teste 1º: sync fake; não bloqueia o loop (sync fake dorme 0,5s, asyncio.sleep(0.05) completa antes). Executor: tdd-guide + code-reviewer. Dep: D2.
4. (paralelo) Ingest neutro: pasta qwen-graphrag-mcp/ (venv e requirements próprios: fastmcp, chromadb, httpx; sem import de extensions/). ingest_vectors.py --root R --store R/.codegraph-oracle/chroma; lê codegraph.db mode=ro; docs_collection = signature+docstring; logic_collection = linhas start..end em blocos ~6000 chars; metadados node_id/path/language/kind/linhas/sha1/generation; incremental por sha1; filtros is_relative_to, .env*, SENSITIVE_PATHS (copiada). Interfaces Embedder/VectorStore (padrão Ollama nomic-embed-text + chromadb PersistentClient). Teste 1º SEM Ollama: db fake (Rust/Python/COBOL), FakeEmbedder (hash dim 8), FakeStore; .env não indexado; 2ª execução 0 upserts; sha1 do codegraph.db inalterado; chromadb real só com skipUnless. Executor: tdd-guide + security-reviewer. Dep: D1.
5. Oráculo: mcp_oracle.py FastMCP("Semantic Oracle"), analyze_semantic_risk(file_path, proposed_change)->str; validação de entrada; top3 docs + top3 logic (filtra path, cai p/ global); cerca aleatória secrets.token_hex; Ollama /api/generate com Semaphore(1) e timeout 60s; regex da 1ª linha senão "Indisponível — resposta fora do formato"; filtro anti-código (cercas ```, linhas >=40 chars coincidentes viram "[trecho omitido]"); falha graciosa; store só leitura. Teste 1º: FakeLLM (válido, fora do formato, código vazado, injection); timeout; store vazio; path ../x; change de 9KB; hash do store igual antes/depois de 5 chamadas. Aceite extra: 1 chamada real com Ollama; medir 5 casos (se >4 de 5 = "Médio", revisar prompt/modelo). Executor: tdd-guide + security-reviewer. Dep: D1, D3, D4.
6. AGENT_ORCHESTRATION.md (raiz) por capacidade: (1) oráculo antes da mutação (Indisponível -> safe_blast_radius); (2) preview via graph_rename_symbol/graph_delete_code, depois graph_commit_transaction(tx_id, approved=true); (3) após commit, graph_test_node em cada id da linha `nós:` (ou graph_test_area); (4) falhou -> graph_rollback, novo ciclo, máx 2; (5) "não suportado"/"sem executor": registrar e seguir manual; (6) "Nenhum teste mapeado" não autoriza nem bloqueia; "Crítico" exige confirmação humana; (7) reindexar oráculo após commit (incremental). Verificação final: as duas suítes unittest + vitest; sessão real no Windows (rename Rust, commit, TIA com 1 teste lento, rollback); grep de que todo nome de tool citado existe em server.py ou mcp_oracle.py. Executor: tdd-guide + code-reviewer. Dep: D3, D4, D7.

## NÃO fazer agora
LangChain; alias graph_preview_mutation; proxy chamando oráculo (ou vice-versa); reindexação automática no commit; truncamento por tokens; backends de rename para outras linguagens; Job Object via ctypes (só se o teste da fatia 1 falhar -> volta ao architect).

## Ambiente
Proxy: venv em extensions/hybrid (requirements.txt: fastmcp>=3.4,<4); pytest e cargo no PATH para o TIA real. Oráculo: Python >=3.11, venv próprio, Ollama em localhost:11434, `ollama pull qwen2.5-coder:3b` e `ollama pull nomic-embed-text`. Testes sem Ollama via fakes injetados por construtor.

## Riscos
- taskkill não alcança neto desanexado (breakaway): o teste da fatia 1 mostra; se falhar, Job Object -> architect.
- Índice velho após commit: gravar generation (mtime do codegraph.db) e o oráculo avisar "índice desatualizado" -> levar ao architect.
- Qwen 3B tende a "Médio".
- `nós:` após rename em arquivo grande: limitar ao intervalo editado + 50 ids.
- chromadb no Windows (onnxruntime/hnswlib): spike da fatia 4 cedo.
