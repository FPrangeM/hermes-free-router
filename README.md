# Hermes Free Router (`hermes-free-router`)

Roteador inteligente de LLMs para o **Hermes Agent**, projetado para selecionar automaticamente o melhor modelo gratuito para cada tarefa, controlar cotas locais (RPM/TPM/RPD), alternar entre provedores quando ocorrem falhas ou limites e **bloquear qualquer cobrança** em modo *fail-closed*.

**Nome do projeto:** `hermes-free-router`. O código/CLI atuais continuam `hermes_router`/`hermes-router`, e o metadado de instalação ainda é `hermes-auto-model`, por compatibilidade; os caminhos abaixo já refletem o novo nome (ajuste se ainda estiver no diretório antigo).

## Principais Recursos

- **Classificação em 3 níveis (`simple`, `intermediate`, `complex`)** com piso em loops de ferramentas e escalonamento por contexto total/eventos de tool-loop (o `sticky_tool_loop_turns` está deprecado).
- **Guardião Zero-Cobrança (`FreeOnlyEnforcer`)**:
  - OpenRouter: verifica `pricing.prompt == "0"`, `pricing.completion == "0"` e sufixo `:free` (ou `openrouter/free`).
  - Google AI Studio: allowlist explícita de modelos gratuitos (Flash, Flash-Lite, Pro elegíveis), bloqueando famílias pagas (`veo`, `imagen`, `ultra`, `tts`).
  - Nous Portal: allowlist estrita gratuita.
- **Integração direta com o Hermes Agent**: lê suas chaves e modelos já cadastrados em `~/.hermes/.env`, `~/.hermes/config.yaml` e `~/.hermes/auth.json` sem modificar o código-fonte do Hermes.
- **Controle local de cotas e Circuit Breaker (SQLite WAL)**: rastreia RPM, TPM e RPD respeitando o fuso de reset de cada provedor (`UTC` no OpenRouter, `America/Los_Angeles` no Google AI Studio) sem presumir endpoints externos de consulta de saldo.
- **Failover invisível pré-stream**: detecta erros HTTP (`402`, `429`, `5xx`) e frames SSE de erro antes de enviar o primeiro token ao Hermes.
- **Dashboard Web e CLI** em `http://127.0.0.1:8787/ui`, com visão por sessão do Hermes: uma linha por conversa e, ao expandir, os modelos/métricas de cada interação.

## Instalação Rápida (Fedora + `uv`)

```bash
cd ~/Projetos/hermes-free-router
uv sync --extra dev
```

## Configuração e Integração com o Hermes

1. Inicialize a configuração (importando automaticamente os provedores/modelos cadastrados no Hermes):

```bash
uv run hermes-router init
```

2. Verifique chaves, modelos descobertos e conectividade:

```bash
uv run hermes-router doctor
```

3. Simule a configuração no Hermes (`--dry-run` primeiro) e aplique com backup automático:

```bash
uv run hermes-router configure-hermes --dry-run
uv run hermes-router configure-hermes
```

> O `configure-hermes` também declara `session_affinity_header: x-hermes-router-session` no provedor local. É esse cabeçalho (opaco, sem conteúdo de prompt) que permite ao painel agrupar as requisições por conversa do Hermes. Configurações antigas precisam rodar o comando novamente e reiniciar as sessões do Hermes para passar a enviar o cabeçalho.

4. Inicie o roteador manualmente ou via `systemd --user`:

```bash
# Manual
uv run hermes-router serve

# Ou como serviço permanente no Fedora
uv run hermes-router install-systemd
systemctl --user status hermes-router.service
```

5. Use o Hermes normalmente (`hermes`) e acompanhe o roteamento no painel `http://127.0.0.1:8787/ui` ou via CLI:

```bash
uv run hermes-router status
uv run hermes-router models
uv run hermes-router history
```

Para reverter o Hermes ao estado anterior a qualquer momento:

```bash
uv run hermes-router restore-hermes
```

## Status e documentação viva

O projeto **hermes-free-router** está em evolução. A fase 0 (build/testes) está concluída e as mudanças da fase 1 têm testes: a suíte passa 33 testes (13 base + 16 novos + 1 de endpoints + 3 de sessões/migração). O serviço pode estar rodando código anterior ao disco — não reinicie antes de `pytest` e backup.

- [Guia do Projeto](docs/PROJECT_GUIDE.md) — o que é, como funciona, o que é bom, limitações e operação segura.
- [Roadmap de evolução](docs/ROADMAP.md) — fases, status, métricas e log de avanço, atualizado a cada sessão. É a referência para saber o que vem a seguir.

## Documentação Adicional

- [Arquitetura e Decisões Técnicas](docs/architecture.md)
- [Guia de Operação, Manutenção e Recuperação de Erros](docs/operations.md)
- [Guia do Projeto](docs/PROJECT_GUIDE.md) — referência principal (inclui limitações e operação com segurança).
- [Roadmap de evolução](docs/ROADMAP.md) — progresso e próximas tarefas.
