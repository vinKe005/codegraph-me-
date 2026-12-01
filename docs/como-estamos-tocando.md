# Como estamos tocando o projeto (registro para retomar em casa)

Data do registro: 2026-12-01. Fork: vinKe005/codegraph-me- (de colbymchenry/codegraph). Branch: feat/hybrid-lineage.
Plano da próxima feature (em standby): `docs/plano-tia-oraculo-sop.md`.

## Objetivo do dono
Interagir com o código pelo grafo de forma GENERALIZADA: o grafo não deve privilegiar uma linguagem.

## Método de trabalho (skill planejar-e-executar-tarefa)
1. Haiku (`explorador-haiku`) faz levantamento barato e roda build/testes/gate; devolve só STATUS PASS/FAIL + linhas de erro.
2. `planner` fatia o trabalho (só lê); `architect` decide arquitetura (só lê). A sessão principal faz a ponte entre eles.
3. `tdd-guide` (Sonnet) executa UMA fatia por vez, teste primeiro (vermelho -> verde), mudança mínima, sem refatorar o que está ao lado.
4. `code-reviewer` e `security-reviewer` revisam o diff (grafo + grep; dizem o que foi lido x buscado x não visto). Achado alto/médio aberto = não commita; corrige e revisa só o delta.
5. Gate completo roda UMA vez no fim (`tsc`, `npm test`, `npm run gate`, suíte Python).
6. Disjuntor: 2 falhas no mesmo ponto = para e reporta.
7. Quem edita código usa Sonnet; Opus só para quem não edita; Haiku só triagem.

## O que foi feito nesta rodada
### Levantamento (haiku, verificado pela sessão principal)
- Genérico para todas as linguagens indexadas: símbolos, imports, calls, callers, impact.
- Não genérico: teste/rename/delete/lineage vivem só em `extensions/hybrid` (Rust/Python); `tree-sitter.ts` tem ~137 ramos `this.language ==`; listas de linguagens duplicadas em ~6 arquivos; várias noções de "teste".
### Correções feitas (NADA disso mexeu nos 137 ramos nem unificou as listas)
- Proxy (`extensions/hybrid/mcp_proxy/`):
  - `languages.py` (novo): registro `LanguageAdapter` por linguagem (rust, python, r, go, typescript, javascript), `Unsupported`, `LspBackend`, `adapter_for`. Chave = `node["language"]`.
  - `query.py`/`test_runner.py`: `find_tests` honesto (testes sem executor aparecem como "detectado, sem executor para <lang>", uma linha por arquivo, máx 50 + "… e N outros"); argv de pytest e cargo idênticos aos de antes.
  - `server.py`: rename/delete em linguagem sem backend respondem em TEXTO "não suportado (capacidades: …)", sem isError; valida `backend.language_id == "rust"`; `test_patterns` da config validado (lista de strings com alfanumérico; inválido => aviso em stderr e padrão).
  - Segurança: stem de teste Rust iniciado em "-" é rejeitado; Go só detecta `Test*/Benchmark*/Example*` em `*_test.go`.
- TS: `src/mcp/tools.ts` troca a regex local de teste por `isSeedTestPath = isTestPath || fixtures/` (comportamento antigo preservado, examples/integration continuam semente); `src/graph/test-code.ts` ganha mapa `SOURCE_TEST_READINGS` (Rust única entrada, `Object.hasOwn`); teste novo `__tests__/test-code-source-readers.test.ts`.
- Windows: testes ajustados (conexões sqlite fechadas, resolve() de temp curto, skip de nomes com `\n`, `rust_analyzer_usable()`); nenhum bug de produção achado nos 11 erros.

## Estado da verificação (números reais)
- `tsc --noEmit`: PASS.
- Suíte Python do proxy (`extensions/hybrid`): Ran 31, OK, skipped=7.
- `npm run gate` (172 projetos, 20,6 min): sem regressão de ranking/GRAPH; único FAIL é de SETUP: tag `v1.6.5` ausente neste clone (`git fetch --tags` resolve).
- `npm test` completo: NÃO terminou (interrompido após ~25 min). 18 falhas registradas nos arquivos que terminaram: worktree-detection (8), ui-server-api (2), windows-powershell-module-path (2), 1 cada em installer-targets, function-ref, mcp-daemon, query-pool, ui-trails, large-file-indexing. A comparação com baseline limpo foi ABORTADA a pedido do dono antes de terminar. Dado parcial (só o baseline, HEAD ec5b56b9, 9 arquivos): 13 falhas (ui-server-api 1; function-ref, mcp-daemon, query-pool e large-file-indexing passaram). Os mesmos arquivos NÃO foram rodados com as mudanças em seguida, então é INCONCLUSIVO se as 18 falhas do run completo são pré-existentes. Para fechar: rode esses 9 arquivos no HEAD limpo (git worktree) e no working tree atual e compare.
- Revisão: code-reviewer aprovou (re-review do delta sem achados altos/médios); security-reviewer sem achados altos/médios.

## O que NÃO está provado
- Rename/delete Rust ponta a ponta no Windows: o componente `rust-analyzer` não está instalado (`rustup component add rust-analyzer` + compilar o CLI + `HYBRID_CODEGRAPH_BIN`). Os 2 testes de rename Rust seguem pulados; os decoradores deles ainda usam `shutil.which("rust-analyzer")` (trocar por `rust_analyzer_usable()`).
- Teste dedicado do filtro de sementes do explore foi apagado (não dava poder de prova); só o gate cobre.
- Linux/CI: nada rodado em Linux.

## Como retomar em casa
1. `git clone`/`git pull` da branch feat/hybrid-lineage; `npm ci`; `git fetch --tags` (para o gate achar a v1.6.5).
2. Python do proxy: venv + `extensions/hybrid/requirements.txt` (fastmcp>=3.4,<4); rodar `python -m unittest discover -s tests` em `extensions/hybrid` (`python -I` não funciona).
3. Ler `docs/plano-tia-oraculo-sop.md`. A feature está em STANDBY. Ordem: fatia 0 (congelar) -> 1 (matar árvore de processos no Windows, a mais arriscada) -> 2 -> 3 -> 5 -> 6, e a fatia 4 (ingest neutro do Oráculo) em paralelo.
4. Decisões D1-D7 e extras (store do Chroma, embedding nomic-embed-text, Ollama instalado) ainda precisam da sua resposta; padrão = recomendações do plano.

## Itens fora do escopo desta rodada (decisão do dono pendente)
Unificar as listas de linguagens; reduzir os 137 ramos `this.language ==`; levar rename/delete/teste/lineage para as tools nativas (`src/mcp/tools.ts`, muda contrato do produto); novos executores (go test, vitest/jest) e backends LSP (pyright, tsserver).

## Passo em andamento quando a sessão foi abortada (retomar daqui)
Tarefa: provar se as 18 falhas do `npm test` já existiam sem as nossas mudanças. Estado: ABORTADA no meio; nada a desfazer (worktree e junction temporários foram removidos, `node_modules` intacto).
Dado parcial: baseline (HEAD ec5b56b9) rodando os 9 arquivos deu 13 falhas (ui-server-api 1; function-ref, mcp-daemon, query-pool e large-file-indexing passaram). Esperado no run completo: 18 (worktree-detection 8, ui-server-api 2, windows-powershell-module-path 2, 1 cada em installer-targets, function-ref, mcp-daemon, query-pool, ui-trails, large-file-indexing). Os mesmos arquivos NÃO foram rodados no commit 67ed9c0b.
Como terminar (nada de git stash; use worktree):
1. `git worktree add ../baseline ec5b56b9` e ligar `node_modules` (junction no Windows; remova a junction com `rmdir` ANTES de `git worktree remove`, sem `/s`) ou rode `npm ci` lá.
2. Nos dois lugares (baseline e este commit): `npx vitest run __tests__/installer-targets.test.ts __tests__/function-ref.test.ts __tests__/ui-server-api.test.ts __tests__/mcp-daemon.test.ts __tests__/query-pool.test.ts __tests__/ui-trails.test.ts __tests__/worktree-detection.test.ts __tests__/windows-powershell-module-path.test.ts __tests__/large-file-indexing.test.ts` e comparar falhas por arquivo. Qualquer arquivo que falhe SÓ no commit novo é regressão nossa.
3. `npm test` completo leva mais de 25 min; rode em background e por último (a suíte do gate `npm run gate` leva ~20 min).

## Próximos passos, em ordem
1. Fechar a comparação acima (sem ela, não declare o `npm test` limpo).
2. `rustup component add rust-analyzer`, compilar o CLI, definir `HYBRID_CODEGRAPH_BIN` e provar o rename Rust com rollback; trocar os decoradores dos 2 testes de rename para `rust_analyzer_usable()`.
3. Responder as decisões D1-D7 do `docs/plano-tia-oraculo-sop.md` (padrão = recomendações), o local do store do Chroma, o modelo de embedding (nomic-embed-text) e se o Ollama está instalado (qwen2.5-coder:3b + nomic-embed-text).
4. Executar o plano na ordem: fatia 0 já cumprida por este commit; depois 1 (matar árvore de processos no Windows) -> 2 -> 3 -> 5 -> 6, e a 4 (ingest neutro) em paralelo.
5. Opcional: CHANGELOG `[Unreleased]` (mudança visível: sementes do explore passam a ignorar testes por `isTestPath`, que é mais amplo que a regex antiga) — não fizemos.

## Equipe de agentes (nomes para retomar)
explorador-haiku (triagem/gate), planner e architect (só leem), tdd-guide (executa, Sonnet), code-reviewer e security-reviewer (só leem), build-error-resolver. Skill usada: planejar-e-executar-tarefa. Regra do dono: gate completo UMA vez no fim; achado alto/médio aberto = não commita.
