# Arquitetura do Hermes Free Router

## Visão Geral

O `hermes-free-router` (comando `hermes-router`) atua como um proxy local compatível com a API OpenAI (`/v1/chat/completions` e `/v1/models`) escutando apenas em `127.0.0.1:8787`. O Hermes Agent conecta-se a ele através do provedor nativo `custom` (`transport: chat_completions`), mantendo intactos memória, ferramentas (`tools`), compressão auxiliar (`auxiliary`) e histórico de sessões.

```text
Hermes Agent (~/.hermes/config.yaml: provider=custom)
   │  POST /v1/chat/completions (Authorization: Bearer <CUSTOM_API_KEY>)
   ▼
hermes-free-router (FastAPI @ 127.0.0.1:8787)
   ├── TaskClassifier (simple | intermediate | complex + sticky tool-loop)
   ├── FreeOnlyEnforcer (fail-closed: $0.00 obrigatório)
   ├── QuotaStateStore (SQLite WAL: RPM/TPM/RPD por fuso + circuit breaker)
   ├── ModelRanker (afinidade de nível + qualidade observada + EWMA latência + folga)
   └── UpstreamExecutor (normalização por provedor + failover pré-stream)
         ├── OpenRouterAdapter (:free e openrouter/free)
         ├── GeminiOpenAIAdapter (Google AI Studio /v1beta/openai)
         ├── NousAdapter (inference-api.nousresearch.com/v1)
         └── Futuros: GroqAdapter, OllamaAdapter
```

## Fluxo de Decisão por Requisição

1. **Autenticação local:** valida o token Bearer gerado localmente em `~/.config/hermes-router/.env` (ou `~/.hermes/.env`).
2. **Classificação (`classifier.py`):** analisa o último turno do usuário, palavras-chave de complexidade, blocos de código, uso de ferramentas (`tools`), anexos de imagem (`vision`) e estimativa de tokens. Em loops ativos de `tool_calls`, mantém um piso mínimo de complexidade para evitar degradação no meio de tarefas agênticas.
3. **Filtro Free-Only (`guardrails.py`):** remove qualquer candidato não comprovadamente gratuito.
4. **Filtragem por Capacidade e Cota (`ranker.py`):** exclui candidatos sem `tools`/`vision`, com janela de contexto insuficiente, com circuito `open` em cooldown, ou no limite local de RPM/TPM/RPD.
5. **Ranqueamento Adaptativo:** calcula score ponderado por afinidade ao nível, qualidade (prior + taxa histórica de sucesso e validade JSON de `tool_calls`), latência EWMA e folga de cota restante.
6. **Execução com Failover Pré-Stream (`proxy.py`):** para `stream: true`, aguarda o HTTP 200 e o primeiro evento SSE válido (sem objeto `"error"`) antes de liberar bytes para o Hermes. Erros de rede, `402`, `429` ou `5xx` disparam failover imediato para o próximo candidato ranqueado.
7. **Auditoria e sessões (`storage.py` / `server.py`):** cada request grava metadados em `request_logs`. Se o Hermes enviar o cabeçalho de afinidade `x-hermes-router-session` (habilitado por `session_affinity_header` no provedor local), o valor opaco é salvo em `session_id`. `/api/sessions` agrega por conversa e `/api/sessions/{chave}` devolve as interações em ordem cronológica; sem o cabeçalho, o `request_id` funciona como chave isolada.

## Observabilidade do Painel

| Endpoint | Conteúdo |
|---|---|
| `/api/overview` | Resumo, provedores e cotas |
| `/api/models` | Catálogo local, tiers, circuit breaker e EWMA |
| `/api/metrics?days=N` | Agregação por modelo e por dia (UTC) |
| `/api/sessions?limit=N` | Uma linha por conversa: interações, modelos, tiers, sucesso, latência média, tokens |
| `/api/sessions/{chave}` | Cada interação da conversa: horário, tier, modelo, status, tentativas, latência, TTFT, tokens e motivos |
| `/api/history?limit=N` | Log bruto por requisição (compatibilidade/CLI) |
| `/api/sync` | Força sincronização de catálogo |

A UI usa `/api/sessions` para a tabela expansível "Sessões do Hermes". O detalhe é carregado sob demanda, então o painel não faz uma consulta por sessão a cada refresh.

## Segurança e Privacidade

- **Sem gravação de prompts por padrão:** o SQLite registra apenas metadados operacionais (`tier`, provedor/modelo escolhido, tentativas, latência, contagem de tokens e código HTTP). O identificador de sessão é o cabeçalho opaco de afinidade do Hermes, não o texto da conversa.
- **Segredos isolados:** chaves de API permanecem em `~/.hermes/.env`, `~/.config/hermes-router/.env` (`0600`) ou no Keyring do Fedora (`secret-tool`). Nunca são gravadas em `config.yaml` ou SQLite.
- **Aviso sobre Free Tiers externos:** no nível gratuito do Google AI Studio, prompts podem ser utilizados pelo Google para melhoria de produtos; no OpenRouter, o roteador envia `provider.data_collection: "deny"` por padrão. Para dados altamente confidenciais, habilite um provedor local como o `ollama` no futuro.
