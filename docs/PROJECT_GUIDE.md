# Hermes Free Router — Guia do Projeto

> **Para a próxima sessão:** este arquivo é a referência estável do que o projeto é, como funciona, o que já funciona, o que é frágil e como operar sem quebrar o integração com o Hermes. O progresso e as próximas tarefas estão em [`ROADMAP.md`](./ROADMAP.md). Atualize o roadmap no fim de cada trabalho; este guia deve mudar apenas quando o comportamento relevante mudar.

- **Última atualização:** 2026-12-06
- **Nome do projeto:** `hermes-free-router` (identificadores atuais: pacote `hermes_router`, CLI `hermes-router`).
- **Status:** em evolução. Fase 0 (build/testes) e primeiras mudanças de Fase 1 foram aplicadas no disco; a suíte existente passa (13 testes), mas os testes novos dos comportamentos recentes ainda estão pendentes.
- **Serviço live:** o processo systemd pode estar rodando código antigo. Alterar o disco não reinicia o processo. Só reinicie depois de `pytest` verde e backup de config/DB (ver "Operação com segurança").

---

## 1. O que é este projeto

Um proxy local compatível com OpenAI (`/v1/chat/completions`, `/v1/models`) para o **Hermes Agent**. Ele recebe uma requisição do Hermes, escolhe um modelo gratuito entre provedores já conectados (OpenRouter, Google AI Studio/Gemini, Nous, e opcionalmente Groq/Ollama), aplica regras de "somente grátis", controla cotas locais e faz failover quando um modelo falha.

O objetivo é permitir usar modelos free no dia a dia sem pagar e sem perder a experiência do agente. O que o projeto **não** é:

- não é um modelo e não gera texto;
- não é um resolvedor de qualidade: ele escolhe entre respostas que chegaram como HTTP 200 (agora com um gate de completude em non-streaming);
- não é uma garantia jurídica de $0 em todos os cenários; é uma política de roteamento com validação de catálogo.

---

## 2. Como funciona o fluxo

```text
Hermes Agent
  │  POST /v1/chat/completions (Bearer local)
  ▼
FastAPI (server.py)
  │
  ▼
RouterEngine (proxy.py)
  ├─ classify_request (classifier.py)      -> simple | intermediate | complex
  ├─ FreeOnlyEnforcer (guardrails.py)       -> remove modelos não comprovados gratuitos
  ├─ rank_candidates (ranker.py)            -> aplica capacidade, cota, circuit breaker e score
  ├─ QuotaStateStore (storage.py)           -> SQLite WAL: uso, EWMA, circuitos, auditoria
  └─ adapter (adapters/)                    -> normaliza e envia ao provedor
        │
        ▼
  upstream (OpenRouter / Gemini / Nous / ...)
```

Pontos importantes:

- **Classificação:** analisa o último texto do usuário, palavras-chave, blocos de código, presença de tools/vision e o tamanho estimado do payload. Em sessões agenticas, o último turno costuma ser um "continue" ou um resultado de tool; por isso o código agora escalona também por **tokens totais** e **eventos de tool loop** (Fase 1).
- **Free-only:** fail-closed no caminho online. OpenRouter usa o catálogo/pricing; Gemini/Nous/Groq usam allowlists. Offline, OpenRouter confia no sufixo `:free` se o catálogo não sincronizou — isso é uma limitação conhecida.
- **Ranking:** afinidade por tier, qualidade priorizada, taxa de sucesso/tool success, latência EWMA, folga de cota e penalidade de circuito aberto. Não há sinal de qualidade da resposta além do gate/HTTP; por isso "adaptativo" aqui significa disponibilidade/latência, não acerto da tarefa.
- **Failover:** em non-streaming, tenta os próximos candidatos em caso de erro HTTP/JSON/resposta inválida. Em streaming, segura o primeiro frame SSE válido antes de liberar bytes; depois do primeiro token, não reverte (streaming parcial não pode ser desfeito).
- **Auditoria:** SQLite em `~/.local/share/hermes-router/router.db` (por padrão). Registra metadados: tier, modelo, tentativas, fallback, latência, tokens, status, erro. Prompts/respostas não são gravados por padrão.

### Mapa rápido de arquivos

| Arquivo | Responsabilidade |
|---|---|
| `src/hermes_router/proxy.py` | Orquestração, failover, gates de resposta, streaming |
| `classifier.py` | Classificação simple/intermediate/complex e sinais de contexto/tool loop |
| `ranker.py` | Filtro de capacidade/cota e pontuação/ordem |
| `guardrails.py` | Política free-only e allowlists |
| `storage.py` | SQLite: uso, estado de modelos, circuit breakers, auditoria |
| `config.py` | Configuração Pydantic, defaults, descoberta de modelos do Hermes |
| `secrets.py` | Resolução de chaves (env, keyring, `.env`, `auth.json`) |
| `server.py` | FastAPI: `/v1/*`, `/api/*`, `/ui`, lifespan |
| `cli.py` | Comandos: init, doctor, serve, status, models, history, classify, configure-hermes |
| `hermes_sync.py` | Inspeção/backup/restore da config do Hermes |
| `adapters/` | Adaptadores por provedor (normalização, catálogo, health) |
| `tests/` | Testes de unidade/falha/e2e |

### Onde ficam as coisas

- Config: `~/.config/hermes-router/config.yaml` (e `.env` com segredos/token local).
- Banco: `~/.local/share/hermes-router/router.db` (+ `-wal`, `-shm`).
- Backup do Hermes: `~/.hermes/config.yaml.bak.*` (o `restore-hermes` cuida do `config.yaml`; o `.env` tem limitações — ver "Limitações").
- Serviço: systemd user `hermes-router.service`, por padrão em `127.0.0.1:8787`.

---

## 3. O que já funciona bem

- **Build e testes:** o `proxy.py` estava com indentação quebrada (SyntaxError em `proxy.py:447`) e a suíte não coletava. Foi corrigido a indentação dos blocos de non-streaming; hoje `py_compile` passa e `pytest -q` passa **13 testes**.
- **Failover pré-stream:** o streaming não libera o primeiro frame se o upstream devolve erro HTTP ou SSE antes de um evento válido. Isso é testado.
- **Free-only:** modelo pago explícito é bloqueado; allowlists e catálogo existem; há teste e2e de bloqueio de pago e de UI/auth básica.
- **Integração Hermes sem fork:** lê `~/.hermes/config.yaml`, `.env` e `auth.json`; `configure-hermes` aponta o modelo default (e a compressão auxiliar) para o roteador, com backup; `restore-hermes` desfaz.
- **Operação:** CLI com `init`, `doctor`, `serve`, `status`, `models`, `history`, `classify`, `configure-hermes`, `restore-hermes`; service systemd user; dashboard `/ui`.
- **Observabilidade básica:** histórico com tier/modelo/tentativas/latência/tokens/fallback; `status` e `models`; métricas agregadas.
- **Experiência real registrada:** 39 requisições, 39 `ok`, $0, ~1.17M tokens de prompt e ~19k de completion, mediana ~3,4 s e máx ~115,6 s em uma janela de ~50 min. Isso mostra o projeto em uso, mas **não** é um benchmark: inclui possíveis chamadas internas/health e foi um período com cotas livres instáveis.

---

## 4. O que precisa melhorar (resumo; detalhe no ROADMAP)

### P0 — bloqueia uso/qualidade
- **Build/testes:** corrigido (compila; 13 testes). Ainda falta cobertura dos comportamentos novos.
- **Gate de resposta:** non-streaming agora rejeita vazio, `finish_reason` de truncamento/filtro e args de tool inválidos, e falha para o próximo candidato. **Streaming** só registra `degraded` no fim; não reverte o que já foi enviado.
- **Classificação:** agora escala por contexto total (≥32k → intermediário; ≥131k ou ≥32 eventos de tool → complexo) e mantém o piso de tool loop. Ainda é léxico; não entende intenção.
- **Tier complexo:** modelos sem capacidade `complex` perdem para os capazes via penalidade no ranking. Isso é uma alavanca, não uma restrição dura.
- **Testes dos novos comportamentos:** pendente — prioridade da próxima sessão.

### P1 — falhas comuns/qualidade/operação
- Failover limitado e pré-filtro de compatibilidade (data policy, tool-only, reasoning obrigatório) para evitar cascadas de 18 tentativas em modelos incompatíveis.
- TPM com estimativa conservadora (input + output), não só `usage` em sucesso.
- Auth em `/api/*` (especialmente `/api/sync`), backup/restore do `.env`, não sobrescrever `CUSTOM_API_KEY`, preservar comments do YAML do Hermes.
- Cache de resolução de chave (evitar `secret-tool` por request), sync de catálogo em background, `uvloop`/`httptools`.
- Prompt caching do prefixo estável (medir antes); Ollama para simple/auxiliary se o hardware permitir; modelo forte para compressão.

### P2 — maturidade
- Remover/configurar `sticky_tool_loop_turns` (agora deprecado), presets de política, "por que este modelo" na CLI/UI, feedback simples.
- CI, lint/type checking, testes de propriedade, benchmark TTFT/throughput.
- Reavaliar LiteLLM só se houver gatilho (muitos provedores, time, gateway). Não é a base hoje.

---

## 5. Operação com segurança

Comandos básicos:

```bash
cd /home/prange/Projetos/hermes-free-router
.venv/bin/python -m py_compile src/hermes_router/*.py src/hermes_router/adapters/*.py
.venv/bin/python -m pytest -q
uv run hermes-router doctor
uv run hermes-router status
uv run hermes-router history --limit 30
uv run hermes-router classify "prompt de teste"
```

Serviço e logs:

```bash
systemctl --user status hermes-router.service --no-pager
journalctl --user -u hermes-router.service -n 100 --no-pager
```

**Antes de qualquer restart do serviço live:**

1. Backup de `~/.hermes/config.yaml`, `~/.hermes/.env` e `~/.local/share/hermes-router/router.db*`.
2. Rodar `py_compile` e `pytest`.
3. Preferir validar em uma instância de teste com porta/DB temporários, não no live.
4. Só então `systemctl --user restart hermes-router.service`.

O serviço atual pode estar rodando o código antigo. Se o disco compila mas o processo não, isso é normal até um restart; se o disco não compila, o restart vai falhar (ou entrar em loop). Não confie em "active (running)" para dizer que o disco está válido.

---

## 6. Como ler os registros sem se enganar

- `status=ok` significa que o roteador aceitou a resposta; **não** significa que a resposta é boa, completa ou suficiente.
- Olhe `completion_tokens`, `attempts`, `fallback_chain`, `latency_ms` e, em stream, `status=degraded`/`error_summary`.
- `attempts > 1` com 429/404/400 no fallback costuma ser cota, data policy ou incompatibilidade de modelo — não necessariamente um erro final do Hermes.
- Amostras pequenas (dezenas de requisições) são sinal, não prova. Incluem chamadas internas/health e dependem do dia/cotas dos provedores.
- A ausência de prompts no log é intencional: não conclua o conteúdo da resposta; meça comportamento (tamanho, status, tentativas, modelo).

---

## 7. Limitações conhecidas

- **Streaming não reverte.** Um `finish_reason=length` ou resposta vazia no fim é registrado como `degraded`, mas o cliente já recebeu o que veio. Para recusar/truncar de forma transparente, seria preciso bufferizar ou validar em etapa separada.
- **TPM é fraco.** `usage_events` recebe tokens em sucesso; falhas inserem 0 e streams sem `usage` subestimam. O limite de TPM é mais uma heurística que uma contabilidade exata.
- **Free-only é política, não garantia.** Allowlists mudam, modelos viram pagos, offline confia em sufixo, e a key pode ter caminho de faturamento.
- **`/api/*` não exige token** (apenas `/v1/*`). Em `127.0.0.1` o risco é baixo, mas não é controle de acesso.
- **`configure-hermes`/`restore-hermes`** focam em `config.yaml`; não restauram o `.env` e podem perder comments ao reescrever o YAML. Não sobrescrever `CUSTOM_API_KEY` é uma limitação/riscos.
- **Qualidade não é medida por acerto.** O ranking usa sucesso HTTP/gate, latência e folga; não há feedback de tarefa nem penalidade de verbosidade. Um modelo pode ser "sucesso" e still divagar.
- **Classificador ainda é heurístico.** O escalonamento por contexto/tool loop reduz o erro de subavaliar agentes, mas não substitui uma política explícita por tipo de sessão.

---

## 8. Decisões já tomadas (resumo)

- **Não adotar LiteLLM agora.** Ele ajudaria em transporte/normalização de provedores, mas não resolve classificação, gate de resposta, tier complexo, TPM ou garantia free-only. Para um usuário com ~5 provedores, o layer fino é menor e mais controlável. Reavaliar com um spike in-process se houver muitos provedores/time/gateway. Ver ROADMAP.
- **Manter o núcleo customizado:** enforcer free-only, ranker, gate e integração Hermes são o valor; frameworks grandes não substituem a política.
- **Preferir passos pequenos, testáveis e reversíveis.** Não reescrever nem mexer no caminho live sem backup e testes.
- **Streaming prioriza latência; correção de completude é registrada, não reverte** (até decidir por buffer/gate separado).

---

## 9. Para a próxima sessão — checklist mínimo

1. Rode `py_compile` e `pytest`; atualize o status no `ROADMAP.md` com o resultado real.
2. Confirme se o serviço live está em código antigo (`systemctl --user status`, `ps -o lstart= -p <PID>`, mtimes). Não reinicie antes de backup/testes.
3. Adicione testes: gate non-streaming (vazio, `length`, tool inválida, failover para o próximo), stream `degraded`, classificador com contexto longo/tool loop, penalidade de complexidade no ranker.
4. Valide em porta/DB temporários antes de tocar no live.
5. Atualize `docs/ROADMAP.md` (status + log) e este guia se o comportamento mudou. Commit com mensagem clara.
6. Não logue prompts/segredos; não edite `~/.hermes` sem backup; não marque algo como DONE apenas porque foi implementado — precisa de teste/evidência.
