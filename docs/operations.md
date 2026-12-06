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
