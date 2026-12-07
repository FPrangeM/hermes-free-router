# ROADMAP de evolução — Hermes Free Router

> **Documento vivo.** É a fonte de verdade do progresso. Atualize este arquivo no fim de cada sessão/trabalho: mude o status com evidência, mova a próxima tarefa para o topo e adicione uma linha no log. **Não marque algo como `DONE` só porque foi implementado** — precisa de teste/validação.

- **Última atualização:** 2026-12-06
- **Nome do projeto:** `hermes-free-router` (identificadores atuais: pacote `hermes_router`, CLI `hermes-router`).
- **Regra de ouro:** simplicidade de operação, velocidade e eficiência concretos. Medir antes de mudar; passos pequenos; nunca quebrar o caminho live do Hermes sem backup e testes.
- **Guia estável:** [`PROJECT_GUIDE.md`](./PROJECT_GUIDE.md).
- **Sem LiteLLM por padrão.** Revisão só com gatilho claro (ver Fase 2).

---

## 1. Objetivo e critérios de sucesso

**Objetivo:** usar modelos free em provedores já conectados no Hermes com menos lerdão/respostas ruins, menos tentativas inúteis em cascata e menos latência, mantendo o free-only como política e o Hermes funcionando sem fork.

**Critérios de sucesso (medíveis, eventualmente):**
- Menos respostas vazias/truncadas aceitas como `ok` (gate + telemetria).
- Menos tentativas por request fora do que o necessário; cascatas com 429/404/400 em raro.
- Prompt longo/agente com contexto grande vai para modelo capaz (não para o mais rápido que só não entende o contexto).
- Latência p50/p95 e TTFT não pioram; em caminho simples, melhoram.
- Um teste/fluxo novo que falha antes e passa depois para cada mudança de comportamento.
- Configuração com menos knobs ambíguos; operação documentada.

**Não confundir:** "39/39 ok" não é sucesso de qualidade; significa que o roteador aceitou as respostas. Um modelo pode gerar prosa longa/irrelevante e ainda ser `ok`.

---

## 2. Status atual (2026-12-06)

| Item | Status | Evidência / observação |
|---|---|---|
| Build (`py_compile`) | OK | Módulos compile, incluindo `proxy.py` |
| Suíte existente | 33 passed (13 + 16 novos + 1 endpoints + 3 sessões) | `pytest -q` inclui `tests/test_new_behaviors.py` e `tests/test_metrics_endpoints.py` |
| Painel de sessões | DONE e testado | `/api/sessions` + `/api/sessions/{chave}`; `session_id` no SQLite; UI expansível |
| Docs de guia | Criação | `PROJECT_GUIDE.md` criado nesta sessão |
| Roadmap | Criação | Este arquivo |
| Git/CI | PARCIAL | 1 commit inicial; `.gitignore` + commit das mudanças desta sessão; sem remote/CI |
| Serviço live | Verificar | Não reiniciado nesta sessão; pode estar em código antigo. Só reiniciar após testes/backup |
| Backup antes de mudança | Atenção | Fazer backup de `~/.hermes/config.yaml`, `.env` e `router.db*` |

### Mudanças aplicadas no disco nesta sessão (com endpoints API)

1. **`proxy.py` — build e lógica**
   - Correção de indentação que causava `SyntaxError` em `proxy.py:447` (bloco de falha fora do `try`).
   - Gate de resposta **non-streaming** (`_completion_gate`): rejeita resposta vazia, `finish_reason` de `length`/`content_filter`/`max_tokens` e argumentos de tool inválidos; falha para o próximo candidato com `422`/`fallback_chain`, sem contar RPM.
   - **Streaming:** acumula `content_parts` e `finish_reason`; ao final, se vazio/truncado, registra `status=degraded` e `error_summary` (não reverte o que já foi enviado). Preveio `_stream_gate` como uso interno; vale testar.
   - Timeout de leitura non-streaming de 60s para 300s (contextos grandes); por operação, não total.
2. **`classifier.py` + `config.py`**
   - Escalonamento por contexto total e tool loop: ≥32k tokens → intermediário; ≥131k tokens ou ≥32 eventos de tool → complexo; piso de tool loop mantido.
   - `sticky_tool_loop_turns` continua presente, marcado deprecado; novos campos com defaults.
   - Limiares são **chutes iniciais**; calibrar com o histórico real.
3. **`ranker.py`**
   - Em tarefa complexa, modelo sem `complex` perde para os capazes (penalidade/base limitada) se houver candidato capaz. Não é restrição dura; depende de haver fallback.
4. **Docs**
   - `PROJECT_GUIDE.md` (estável) e este ROADMAP (vivo).

**Importante:** o serviço pode estar rodando o código anterior. Alterações no disco só entram em vigor com restart; não reinicie antes de `pytest`/backup/validação em teste.

---

## 3. Fase 0 — Base confiável (prioridade)

Objetivo: garantir que qualquer mudança possa ser testada, revertida e aplicada com segurança.

| # | Tarefa | Status | Evidência/Próximo |
|---|---|---|---|
| 0.1 | Corrigir `proxy.py` (indentação) e compilar | DONE | `py_compile` OK |
| 0.2 | Suíte verde | DONE (33 passando) | 13 base + 16 novos + 1 endpoints + 3 sessões/migração |
| 0.3 | Testes dos gates/classificador/ranker | DONE (16 casos) | `tests/test_new_behaviors.py`; 33 passed |
| 0.4 | Backup de config/DB antes de qualquer restart | PENDENTE | Rotina em 5 |
| 0.5 | Validar em porta/DB temporários | PENDENTE | Não mexer no live até validar |
| 0.6 | Git (se não houver) + `.gitignore` + primeiro commit | PARCIAL | Repo com 1 commit; `.gitignore` e commit desta sessão feitos, sem remote/CI |
| 0.7 | CI com `pytest` (se houver repo/remote) | PENDENTE | PR/push → pytest |
| 0.8 | Atualizar `docs/ROADMAP.md` após cada item | EM ANDAMENTO | Este arquivo |

**Critério de aceite da Fase 0:** `py_compile` OK; suíte verde (incluindo novos testes); serviço validado em teste; docs e log atualizados; primeiro commit/backup existente.

---

## 4. Fase 1 — Simplicidade, velocidade, eficiência

Organizada por objetivo. Status: DONE = implementado (não necessariamente testado), TESTE PENDENTE, PENDENTE, PARCIAL.

### 4.1 Correção/qualidade

| # | Tarefa | Status | Notas/Evidência |
|---|---|---|---|
| 1.1 | Gate non-streaming de completude (vazio/`length`/filtro/tool inválida) + failover | DONE e testado (7 casos + failover) | `_completion_gate`; 422 e continua; teste integração com failover |
| 1.2 | Telemetria `degraded` em stream | DONE e testado (2 casos: `length`/vazio) | `status=degraded`, `error_summary`; sem reverter; conteúdo parcial entregue |
| 1.3 | Classificador: contexto total + tool loop → escalona | DONE e testado (33k/133k tokens, 1/32 eventos) | `classify_request`; limiares iniciais |
| 1.4 | Ranker: penalidade para modelo não capaz em complexo | DONE e testado (affinity cap 0.25) | Só afeta ordenação; não é restrição dura |
| 1.5 | Failover limitado (cap de tentativas/tempo) e erro claro | PENDENTE | Evitar storm de 18 tentativas |
| 1.6 | Pré-filtro de compatibilidade (data policy, tool-only, reasoning, modelo de treinamento) | PENDENTE | Evitar 404/data policy e failures desnecessárias |
| 1.7 | TPM com estimativa conservadora (input+output) | PENDENTE | Atualizar storage/UI se possível |
| 1.8 | Auth em `/api/*` (especialmente `/api/sync`) | PENDENTE | Avaliar impacto no UI/sessão |
| 1.9 | Backup/restore do `.env`; não sobrescrever `CUSTOM_API_KEY`; preservar comments do YAML | PENDENTE | Revisar `hermes_sync.py` |
| 1.10 | Metadados `finish_reason`/degraded no CLI/UI e em `history` | PENDENTE | Lembrete: já há `degraded` no log; expor |

### 4.2 Velocidade

| # | Tarefa | Status | Notas/Evidência |
|---|---|---|---|
| 1.11 | Timeout non-streaming 300s | DONE (código) | por operação; medir se escolhido |
| 1.12 | Cache de resolução de chave (evitar `secret-tool` por request) | PENDENTE | Medir latência antes |
| 1.13 | Sync de catálogo em background / serve antes do sync | PENDENTE | Reduzir startup/first-request |
| 1.14 | `uvloop`/`httptools` (se viável no deploy) | PENDENTE | Benchmark |
| 1.15 | Prompt caching do prefixo estável | PENDENTE | Medir tokens/latência; cuidado com variáveis |
| 1.16 | Ollama para simple/auxiliary se hardware permitir | PENDENTE | Configuração por faixa |
| 1.17 | Modelo forte para compression (`auxiliary.compression`) | PENDENTE | Reduzir comprimir com mini |

### 4.3 Eficiência

| # | Tarefa | Status | Notas/Evidência |
|---|---|---|---|
| 1.18 | Evitar storms: cap de tentativas, backoff, escada de modelos | PENDENTE | Relaciona 1.5/1.6 |
| 1.19 | Retenção/prune do SQLite | PENDENTE | `router.db` cresce com histórico |
| 1.20 | Métrica de "completude" na agregação (p50/p95 de completion, % vazio/short) | PENDENTE | Força de 1.1/1.2 |
| 1.21 | Feedback simples (thumbs/registro) — só se o volume justificar | PENDENTE | Qualidade acumulada |

### 4.4 Operação/simplicidade

| # | Tarefa | Status | Notas/Evidência |
|---|---|---|---|
| 1.22 | Presets de política (simples/equilibrado/forte) em vez de muitos knobs | PENDENTE | Depois de 1.1-1.6 |
| 1.23 | "Por que este modelo?" na CLI/UI | PENDENTE | Ajuda a depurar escolha |
| 1.24 | `sticky_tool_loop_turns` deprecado: remover ou documentar | PARCIAL | Mantido por compat; sugestão de remoção em versão com release notes |
| 1.25 | Teste/verificação do fluxo de downgrade de tier (complex → intermediário) | PENDENTE | Importante para não exagerar |
| 1.26 | Painel por sessão do Hermes (uma linha por conversa + detalhe por interação) | DONE e testado | `session_id` via `session_affinity_header`; `/api/sessions`, `/api/sessions/{chave}`; UI expansível; 3 testes + e2e |
| 1.27 | Tabela de modelos com 10 linhas fixas + expansão, filtros e ordenação, com destaque visual por nível | DONE e testado | UI validada no navegador (porta/DB temporários); asserções dos controles no e2e |

**Critério de aceite da Fase 1 (resumido):** gate de resposta testado (non-stream e stream), classificador/ranker testados com cenários reais de contexto/tool loop, cascatas reduzidas, operação (auth/backup/cache) validada em teste, docs/log atualizados, live reiniciado só após validação.

---

## 5. Fase 2 — Só se necessário (spikes, não entrega)

| # | Ideia | Critério para começar |
|---|---|---|
| 2.1 | **Spike de LiteLLM como library in-process** (não o Proxy global) | Vários provedores/time/gateway ou need de features que o layer fino não cobre; medir redução real de código/erros |
| 2.2 | Gateway separado/multi-tenant | Múltiplos usuários/keys/budgets/limites, não uso pessoal |
| 2.3 | Roteamento aprendido/feedback | Volume suficiente e métricas de qualidade confiáveis (não só HTTP 200) |
| 2.4 | Observabilidade distribuída/OTel/Langfuse | Necessidade de depurar across-provedor; não para 1 usuário |
| 2.5 | Prompt caching avançado/forwarding, modelos locais maiores | Medir ganho e integridade (prompt prefix, versions) |

**Regra:** o gate, o enforcer free-only e a política não saem do projeto por adotar uma biblioteca. LiteLLM não é a solução para "a resposta pode estar vazia/truncada".

---

## 6. Métricas para acompanhar

- **Completude/qualidade operacional:** `% ok`, `% degraded`, `% vazio/short`, `finish_reason` (length/filtro), mediana/p95 de `completion_tokens`; separar por tier e provider.
- **Robustez/failover:** `attempts` p50/p95; mix de erros (429/404 data policy/400/5xx/timeout); % com `attempts > 1`; tempo até erro; % de requests que chegaram a 0 candidatos.
- **Latência:** TTFT e total p50/p95 por modelo/tier; tokens/s; não olhar só a média (caudas).
- **Uso/cota:** tokens de entrada/saída estimados vs cotas; headroom; TPM; requests/horizonte; modelos em circuito.
- **Mix:** tier vs provider/model; quanto de longo contexto/tool loop vai para modelo complexo; sucesso por modelo com margem (não 1.0).
- **Coleta:** `hermes-router history`, `/api/history`, SQLite; o próximo passo é expor `degraded`/métricas agregadas. Amostras pequenas: usar tendência, não conclusão.

---

## 7. Decisões e perguntas abertas

- **Não LiteLLM agora.** Revisar com spike in-process e critério de ganho. O gate/enforcer/política permanecem.
- **Sucesso = gate, não só HTTP 200.** Streaming registra degradado; reverter só se houver decisão explícita de buffer (custo de latência).
- **Tier complexo:** escalar por contexto/tool loop e penalizar não capaz; restrição dura quando houver fallback claro.
- **Limiares** (32k/131k/32 eventos) são iniciais; calibrar com dados. Pergunta: qual piso é aceitável para o usuário?
- **Streaming:** vale bufferar para gate? Preferimos latência; se a taxa de truncado/degradado for alta, rever.
- **Auth `/api/*`:** quebra o dashboard/sessão? Validar antes.
- **LiteLLM:** reavaliar em quantos provedores/time/features; não por desconforto com o código atual.

---

## 8. Log de avanço (append-only)

| Data | Sessão/alteração | Evidência | Próximo passo |
|---|---|---|---|
| 2026-12-06 | Correção de indentação do `proxy.py` (SyntaxError) | `py_compile` OK; `pytest` 13 passados | Rodar/testar novos gate/classificador |
| 2026-12-06 | Gate non-streaming, telemetria `degraded` em stream, classifier escalation, ranker penalty, timeout 300s | Código compilado; suíte existente passa (13) | Adicionar testes dos novos comportamentos |
| 2026-12-06 | Docs: `PROJECT_GUIDE.md` + `ROADMAP.md` | Arquivos criados; README link | Próxima sessão: testes + validação segura |
| 2026-12-06 | Renomeação de apresentação para **Hermes Free Router** (`hermes-free-router`) | README e docs atualizados; identificadores técnicos preservados | Se quiser renomeação completa (pacote/CLI/UI), planejar passo separado |
| 2026-12-06 | Testes dos comportamentos novos (`tests/test_new_behaviors.py`, 16 casos) | `py_compile` OK; `pytest -q` 29 passed (13 base + 16). Endpoints `/api/metrics` e `/api/sessions` adicionados. Validação em porta/DB temporários; com confirmação, backup + restart live |
| 2026-12-06 | Painel de sessões por conversa: `session_id` no SQLite (com migração), `/api/sessions` agregado e `/api/sessions/{chave}`, UI expansível, `session_affinity_header` no `configure-hermes` | `py_compile` OK; `pytest -q` **33 passed**. Testes: agrupamento/detalhe, repasse do cabeçalho, migração do schema e e2e. `.gitignore` + commit; live ainda não reiniciado | Rodar `configure-hermes --dry-run` + backup; reiniciar serviço/Hermes e validar |
| 2026-12-07 | UI: tabela "Modelos Gratuitos Verificados" com 10 linhas + expandir, filtros (texto/provedor/nível), ordenação (provedor/modelo/níveis) e cores por tier | `pytest -q` **33 passed** (asserções de UI no e2e); validação manual em `127.0.0.1:8790` com DB copiado, console sem erros | Revisar visual no `/ui` do serviço live após o próximo restart |

> Ao registrar, escreva o comando/resultado concreto. Se não testou, escreva "não testado". Se o live está em código antigo, diga isso.

---

## 9. Como atualizar este documento (instruções para o próximo modelo/sessão)

1. **Ao terminar um trabalho:** rode `py_compile` e `pytest`; atualize o status da tarefa (DONE/TESTE PENDENTE/PENDENTE/BLOQUEADO) e a evidência (comando + saída resumida).
2. **Adicione/ajuste a linha no log de avanço** com data, o que mudou, evidência e o próximo passo. Não apague histórico.
3. **Atualize a fila:** mova o item concluído e coloque o próximo mais importante no topo de "Próximos 3 passos".
4. **Se mudou comportamento relevante:** atualize `PROJECT_GUIDE.md` (fluxo/limitações/operação) e, se necessário, o README.
5. **Se mudou config/padrões:** atualize `config/config.example.yaml` e os comentários; não deixe exemplo defasado.
6. **Se mexeu no live:** registre se o serviço foi reiniciado, em que versão/código e se há risco. Prefira validar em porta/DB temporários.
7. **Se algo foi implementado mas não testado:** marque `TESTE PENDENTE`, não `DONE`. Isso evita otimismo acumulado.

### Próximos 3 passos (atualizar a cada sessão)

1. **Ativar o agrupamento no live:** backup de `~/.hermes/config.yaml`, `~/.hermes/.env` e `router.db*`; `configure-hermes --dry-run`, aplicar, reiniciar `hermes-router.service` e as sessões do Hermes; verificar `/ui` e `/api/sessions`.
2. **Failover limitado e pré-filtro de compatibilidade** (1.5/1.6): cap de tentativas/tempo e filtro de data policy/tool-only/reasoning para reduzir cascatas.
3. **Retenção e CI:** prune do SQLite, lint/type checking e, se houver remote, CI com `pytest`. Depois: cache de chave e sync de catálogo em background.

### Comandos úteis

```bash
cd /home/prange/Projetos/hermes-free-router
.venv/bin/python -m py_compile src/hermes_router/*.py src/hermes_router/adapters/*.py
.venv/bin/python -m pytest -q
systemctl --user status hermes-router.service --no-pager
journalctl --user -u hermes-router.service -n 100 --no-pager
```

Backups antes de mudança (ajuste se o caminho/BAC diferente):

```bash
cp ~/.hermes/config.yaml ~/.hermes/config.yaml.bak.$(date +%Y%m%d-%H%M%S)
cp ~/.local/share/hermes-router/router.db* ~/.local/share/hermes-router/router.db*.bak.$(date +%Y%m%d-%H%M%S)
```

> Não incluir valores de `.env`, `auth.json` ou chaves em logs/documentos. Referências por nome de variável/padrão; valores com `[REDACTED]`.

---

## 10. Registro de riscos/observações

- **Otimismo do "ok":** 39/39 ok com respostas curtas em 4 casos é um sinal de que sucesso HTTP/gate não é qualidade. O gate reduz (vazio/truncado), mas não mede acerto.
- **Over-fallback:** modelo lento/limite pode bastar; cap de tentativas e error clear são melhores que storm.
- **Classificador:** escalonar por contexto pode sobrepensar prompts curtos com histórico enorme; há trade-off com latência/custo (free, mas tempo).
- **Limites dos provedores:** `free-models-per-day`, data policy e 404 mudam; o projeto precisa se atualizar, não confiar em promessa permanente.
- **Sem git:** sem repo/commit, dificulta reversão/avaliação. Ação de baixo custo.
- **Docs:** este roadmap pode ficar obsoleto se não for atualizado. A regra do fim de sessão é parte do processo.
