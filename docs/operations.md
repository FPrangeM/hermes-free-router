# Operação, Manutenção e Recuperação de Erros

Projeto: **Hermes Free Router** (`hermes-free-router`).

## Instalação e Comandos do Dia a Dia

### Verificar saúde e chaves importadas do Hermes
```bash
uv run hermes-router doctor
```

### Inspecionar cotas e estado atual dos modelos
```bash
uv run hermes-router status
uv run hermes-router models
uv run hermes-router history --limit 30
```

### Testar classificação sem consumir cota externa
```bash
uv run hermes-router classify "Depurar race condition em Python asyncio" --tools
```

### Painel Web
Com o servidor ativo (`serve` ou `systemd`), acesse:
- `http://127.0.0.1:8787/ui`

### Painel de sessões por conversa
A tabela **Sessões do Hermes** mostra uma linha por conversa (interações, modelos, tiers, sucesso, latência média e tokens). Clique na linha para expandir e ver cada interação (horário, modelo, status, tentativas, latência, TTFT, tokens e motivos).

Para o agrupamento funcionar, o Hermes precisa enviar o cabeçalho `x-hermes-router-session`. O `configure-hermes` atual declara isso automaticamente:

```bash
uv run hermes-router configure-hermes --dry-run   # confira o preview
uv run hermes-router configure-hermes             # aplica com backup
```

Depois, reinicie as sessões do Hermes para que o novo cabeçalho passe a ser enviado. Requisições antigas (sem `session_id`) continuam visíveis como sessões isoladas — o log não é reescrito.

## Gerenciamento via `systemd --user` (Fedora)

```bash
uv run hermes-router install-systemd
systemctl --user status hermes-router.service
journalctl --user -u hermes-router.service -f
```

## Adicionando Novos Provedores (Groq, Ollama)

Edite `~/.config/hermes-router/config.yaml`:

- **Groq:** defina `providers.groq.enabled: true` e salve `GROQ_API_KEY` em `~/.config/hermes-router/.env` (ou via `secret-tool`).
- **Ollama local:** defina `providers.ollama.enabled: true` com o Ollama rodando em `http://127.0.0.1:11434`. Os modelos instalados localmente serão descobertos automaticamente via `/v1/models`.

## Recuperação de Erros Comuns

1. **Erro `401 Invalid router token` no Hermes:**
   - Rode `uv run hermes-router configure-hermes` para ressincronizar `CUSTOM_API_KEY` em `~/.hermes/.env`.
2. **Todos os provedores retornando `429` ou em cooldown (`circuit_open`):**
   - Aguarde o término da janela de cooldown (exibida em `/ui` e `status`), ou verifique seus limites diários em `status` (OpenRouter reseta às `00:00 UTC`; Google AI Studio à meia-noite `America/Los_Angeles`).
3. **Um modelo recém-lançado foi bloqueado pelo `FreeOnlyEnforcer`:**
   - Isso é intencional (política *fail-closed*). Verifique no catálogo (`uv run hermes-router models`) ou atualize o catálogo via `POST /api/sync` (botão *Sincronizar Catálogo* na UI).
4. **Desfazer integração com o Hermes:**
   ```bash
   uv run hermes-router restore-hermes
   ```
   Isso restaura imediatamente o arquivo `~/.hermes/config.yaml.bak.*` mais recente.
5. **Painel mostra cada request como uma sessão separada:**
   - O Hermes ainda não está enviando `x-hermes-router-session`. Rode `configure-hermes` (idealmente `--dry-run` primeiro) e reinicie as sessões do Hermes. As sessões já encerradas permanecem com o histórico antigo.
6. **`/api/sessions/...` retorna 404:**
   - A chave pode ter sido agregada a outra sessão ou o log foi podado; confira a lista em `/api/sessions` e use a chave exibida na tabela.
