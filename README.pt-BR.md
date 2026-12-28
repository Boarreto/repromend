# ReproMend

<p align="center"><a href="README.md">English</a> · <strong>Português (Brasil)</strong></p>

<p align="center"><img src="docs/assets/repromend.gif" width="640" alt="Animação em pixel art: um bug entra num módulo, o agente reproduz o erro num teste (RED), corrige e passa em lint, unit e contrato (GREEN) e entrega um Pull Request." /></p>

> **Guardião autônomo open-source de debug em tempo real com escopo declarativo por módulo.**

O **ReproMend** é uma alternativa open-source, *self-hosted* e agnóstica de telemetria/LLM a ferramentas proprietárias como *Sentry Seer Autofix* e *Datadog Bits Code*.

Em vez de expor o repositório inteiro para um agente genérico, você designa **agentes especialistas para módulos específicos** do seu código (ex.: `estoque`, `pedidos`, `billing`) por meio de um arquivo declarativo (`agent-scope.yaml`). Cada agente aprende os invariantes da sua área, escuta exceções em tempo real, reproduz o bug em uma **sandbox Docker isolada com Postgres efêmero**, valida a correção contra testes unitários e de contrato e abre um **Pull Request auditável no GitHub**.

---

## Status — v0.3.1, pré-lançamento

O ciclo completo já rodou num incidente real do ERP piloto (Python/FastAPI + PostgreSQL): o SDK capturou o erro, o agente do módulo reproduziu o bug num teste que falhava (RED), a correção passou em lint, reprodução, testes unitários e de contrato na sandbox (GREEN) e o rascunho do PR foi gerado. Na [demo](examples/demo/), o mesmo ciclo abriu um PR real no GitHub, com o teste de regressão e a correção.

Com um modelo de API (Gemini, via LiteLLM), o ciclo rodou de ponta a ponta num projeto de teste com três módulos e um bug em cada: o modelo escreveu o teste de reprodução, a correção passou na sandbox e o rascunho do PR saiu sem intervenção. As primeiras rodadas mostraram que um teste que só chama a função deixa passar uma correção que esconde o erro; desde então o teste precisa conferir o resultado esperado e é recusado sem `assert` nem `pytest.raises`.

Ainda não validado de ponta a ponta: o ciclo com um modelo local (Ollama) e o **modo proativo em PRs** de ponta a ponta com Docker, modelo e Pull Request reais no GitHub (issue #4). No piloto e na demo, as respostas foram dadas no **modo manual**.

O que existe hoje:

- **SDK (`repromend.sdk`):** middleware ASGI que captura exceções não tratadas, redige campos sensíveis e envia o evento ao daemon sem atrasar a aplicação.
- **Daemon (`repromend.daemon`):** `POST /events`, deduplicação por fingerprint com cooldown, histórico em `.repromend/`, acesso por token, ingestão de webhooks de PR do GitHub (`POST /webhooks/github`) e ingestão de webhooks do Sentry (`POST /ingest/sentry`) com redação defensiva na entrada.
- **Contexto por módulo:** cada agente declara `owner_paths` e `read_only_context` no `agent-scope.yaml`; o modelo recebe o código do módulo (o arquivo do erro sempre primeiro) e só as assinaturas públicas das dependências.
- **Sandbox:** clone no `commit_sha` do incidente, rede Docker `internal=True`, `cap_drop=ALL`, Postgres efêmero em `tmpfs` e limite de tempo por comando.
- **Loop RED/GREEN:** saídas estruturadas (Pydantic) via LiteLLM, reprodução obrigatória, guardrails de escopo e memória de invariantes por módulo.
- **Modo proativo em PRs (`repromend audit-pr`):** audita o diff de um Pull Request por módulo usando a memória de invariantes e testes de borda na sandbox antes do merge, pela CLI, por webhook do GitHub ou por GitHub Action reutilizável ([`examples/proactive/`](examples/proactive/README.md)).
- **Triagem de falhas externas:** timeout, limite de requisições (HTTP 429), provedor fora do ar, acesso bloqueado e banco inacessível (como um Supabase gratuito pausado) não são tratados como bug: viram um diagnóstico com a ação a tomar, sem modelo, sandbox nem PR.
- **Entrega:** PR no GitHub com o teste de regressão e o patch, ou rascunho local em modo *dry-run*.
- **Alertas:** um aviso por incidente (falha externa, correção pronta, correção que não passou ou erro no ciclo) por webhook, com o texto pronto para mensagem.
- **Painel (`/ui`):** dashboard ao vivo, lista filtrada de incidentes, ciclo RED/GREEN, saída de cada comando da sandbox, trocas com o modelo, aba Conexões e rascunho do PR, atualizado a cada 2 s.

---

## Estrutura do repositório

```text
repromend/
├── LICENSE / CONTRIBUTING.md / SECURITY.md
├── README.md / README.pt-BR.md
├── docs/
│   ├── VISION_AND_MARKET.md               # Visão completa e comparativo de mercado
│   ├── ARCHITECTURE.md                    # Arquitetura técnica e fluxo ponta a ponta
│   ├── ERP_BENCHMARK_CASES.md             # Estratégia e 5 cases de benchmark no ERP piloto
│   ├── LICOES.md                          # Padrões de bug que o agente confere
│   ├── panel.md                           # Como ligar o daemon e abrir o painel
│   ├── ROADMAP.md                         # Roadmap Master (Fase Inicial + Índice Posterior)
│   └── roadmaps/
│       ├── 01_PROACTIVE_PR_MODE.md        # Etapa 1 (v0.3): Modo Proativo em PRs e Mutation Testing
│       ├── 02_MULTILANG_TREESITTER.md     # Etapa 2 (v0.4): Multi-linguagem com Tree-sitter
│       ├── 03_OBSERVABILITY_ADAPTERS.md   # Etapa 3 (v0.5): OTel, Sentry, Loki e Logs JSON
│       ├── 04_SANDBOX_AND_QUEUE_SCALE.md  # Etapa 4 (v0.6): Redis/ARQ, Postgres TEMPLATE e Firecracker/E2B
│       ├── 05_SEMANTIC_MEMORY_MULTIAGENT.md # Etapa 5 (v0.7): Memória Vetorial e Coordenação Multi-Agente
│       └── 06_GOVERNANCE_SECURITY_METRICS.md # Etapa 6 (v1.0): Orçamento, Dashboard e Hardening Enterprise
├── examples/demo/                         # Demo: API de estoque com bug proposital
├── examples/erp/                          # agent-scope.yaml, Dockerfile e Compose de exemplo para um ERP
├── examples/proactive/                    # Exemplo de uso da GitHub Action reutilizável do modo proativo
├── scripts/check_panel.mjs                # Valida a sintaxe do JavaScript inline do painel
├── scripts/smoke_test_runner.py           # Smoke test direto do Docker SandboxRunner
├── scripts/pixel_repromend.py             # Gera a animação do topo deste README
├── src/repromend/                         # Código-fonte (schemas, sdk e daemon)
└── tests/                                 # Suíte de testes unitários
```

---

## Experimente em 5 minutos

A pasta [`examples/demo`](examples/demo) traz uma API de estoque com um bug proposital (divisão por zero ao consultar a cobertura de um produto sem vendas), um agente para o módulo de estoque e testes de contrato com o módulo vizinho. O [passo a passo](examples/demo/README.md) sobe o daemon e a API, dispara o erro e mostra o ciclo RED/GREEN no painel até o rascunho do PR. Dá para rodar sem nenhum modelo: no modo manual, a demo traz as respostas prontas.

## Começando (PowerShell)

Os passos abaixo levam do clone ao primeiro incidente no seu projeto. Os comandos são de PowerShell no Windows. No Linux e no macOS, troque `.\.venv\Scripts\Activate.ps1` por `source .venv/bin/activate` e `$env:NOME = "valor"` por `export NOME="valor"`.

### 0. Pré-requisitos

- Python 3.11 ou mais novo, e Git.
- Docker rodando (no Windows e no macOS, o Docker Desktop aberto): cada correção é validada num container.
- Uma aplicação Python ASGI (FastAPI ou Starlette) com testes em `pytest`, num repositório git com pelo menos um commit.
- Um modelo: uma chave de API (Gemini, Anthropic, OpenAI...), um servidor Ollama em outra máquina ou nenhum, no modo manual.

### 1. Instale

```powershell
git clone https://github.com/Boarreto/repromend.git
cd repromend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[sdk,daemon,dev]"
repromend --help     # init, validate-config, serve, smoke, replay, audit-pr e alert-test
repromend --version  # versão instalada, a mesma que o GET /health informa
pytest -q            # opcional: a suíte não precisa de Docker nem de modelo
```

O pacote ainda não está no PyPI: o comando `repromend` existe só no ambiente em que você o instalou. Ative o `.venv` em cada terminal novo.

O ReproMend lê a configuração das variáveis de ambiente do terminal em que roda. Ele não lê nenhum arquivo `.env`: o [`.env.example`](.env.example) só lista as variáveis e os valores padrão. No PowerShell, `$env:NOME = "valor"` vale até você fechar aquele terminal. Modelo, chave, GitHub e alertas também podem ser salvos no painel (passo 5) e aí não dependem do terminal.

### 2. Declare os agentes

O `agent-scope.yaml` fica na raiz do repositório da sua aplicação. Cada agente cuida de um módulo (`owner_paths`) e diz como testá-lo. Gere o arquivo inicial:

```powershell
cd C:\caminho\do\seu-app
repromend init       # cria agent-scope.yaml na pasta atual (não sobrescreve um que já exista)
```

Se o seu projeto não usa banco de dados, rode `repromend init --template minimal` no lugar de `repromend init`.
O arquivo sai sem `sandbox.postgres` e `sandbox.setup_commands`. O modelo padrão (`--template postgres`) inclui Postgres e uma migração do Alembic.

Ajuste o arquivo gerado para o seu projeto:

- `sandbox.base_image`: a imagem que você vai montar no passo 3.
- `sandbox.postgres`: apague o bloco se os testes não usam banco. Com ele, a sandbox sobe um Postgres vazio em memória e passa ao container `DATABASE_URL` (com o driver psycopg), `REPROMEND_PG_URL` e `REPROMEND_PG_HOST`, `_PORT`, `_USER`, `_PASSWORD` e `_DB`.
- `sandbox.setup_commands`: o que roda antes dos testes, como migrations e seed. Apague `alembic upgrade head` se você não usa Alembic.
- `sandbox.env`: variáveis extras para a aplicação durante os testes.
- `agents[].owner_paths`: os arquivos que o agente pode mudar, relativos à raiz do repositório, como `app/estoque/**`.
- `agents[].read_only_context`: arquivos de que o módulo depende. O modelo vê só as assinaturas públicas deles.
- `agents[].test_commands`: `unit` (obrigatório), `contract` (opcional) e `repro_dir`, a pasta em que o agente grava o teste de reprodução.
- `agents[].lint_command`: opcional. O programa precisa estar na imagem da sandbox.

Há um exemplo completo, com Postgres, em [`examples/erp/agent-scope.yaml`](examples/erp/agent-scope.yaml) e um menor, sem banco, em [`examples/demo/agent-scope.yaml`](examples/demo/agent-scope.yaml).

Cada agente aceita `guidance`: regras do projeto que vão para o prompt do teste e do patch (até 30, de até 400 caracteres). Vale pôr ali as regras que já foram quebradas uma vez; [`docs/LICOES.md`](docs/LICOES.md) explica de onde vem o checklist que todo agente já recebe.

```powershell
repromend validate-config    # confere o agent-scope.yaml da pasta atual (outro arquivo: --path)
repromend validate-config --json  # um objeto JSON para o CI: nomes dos agentes ou os erros; sai com 2 se falhar
```

O daemon relê o `agent-scope.yaml` a cada evento, então mudar o arquivo não exige reiniciar nada.

### 3. Monte a imagem da sandbox e teste sem o modelo

A sandbox roda sem internet. Por isso a imagem precisa trazer as dependências da aplicação, o `pytest` e o que mais os comandos usam (como o `ruff`). O código não entra na imagem: a cada ciclo, o ReproMend clona o repositório no commit do incidente e monta o clone em `/workspace`. Um `Dockerfile.sandbox` na raiz da aplicação resolve, como o da demo:

```dockerfile
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/workspace
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt pytest ruff
WORKDIR /workspace
```

```powershell
docker build -f Dockerfile.sandbox -t seu-app-sandbox:dev .
```

Ponha o nome da imagem em `sandbox.base_image` e monte de novo quando as dependências mudarem.

Como a sandbox parte de um commit, o que não foi commitado não entra nela: commite o código e os testes antes de seguir. O `agent-scope.yaml`, não: ele é lido da pasta.

```powershell
repromend smoke .    # setup, lint, unit e contrato na sandbox, sem chamar o modelo
```

O `smoke` roda no `HEAD` e usa o primeiro agente do arquivo (outro: `--agent-name`). Os testes precisam passar no código como ele está: é sobre essa base que o agente prova o bug (RED) e a correção (GREEN). Se o smoke não fica verde, o ciclo também não vai ficar.

### 4. Escolha o modelo

O ReproMend fala com o modelo pelo [LiteLLM](https://docs.litellm.ai/docs/providers), então serve qualquer provedor que ele suporte. O nome do modelo vai sempre no formato `provedor/modelo`: sem o provedor, a chamada falha e o painel recusa o valor. Sem nada configurado, o padrão é `anthropic/claude-sonnet-5-5`.

| Onde roda o modelo | Variáveis |
| :--- | :--- |
| API do Gemini (o ciclo foi validado com ele) | `LLM_MODEL=gemini/gemini-3.5-flash` e `GEMINI_API_KEY` |
| API da Anthropic ou da OpenAI | `LLM_MODEL=anthropic/claude-sonnet-5-5` e `ANTHROPIC_API_KEY`, ou `LLM_MODEL=openai/<modelo>` e `OPENAI_API_KEY` |
| Outro provedor do LiteLLM | `LLM_MODEL=<provedor>/<modelo>` e a variável de chave que o LiteLLM documenta para ele |
| Ollama em outra máquina da rede | `LLM_MODEL=ollama_chat/<modelo>` e `LLM_API_BASE=http://<ip>:11434` |
| Sem modelo (modo manual) | `LLM_MODEL=manual/<nome>`: cada pedido vira um arquivo `.prompt.md` em `<pasta de estado>/llm/<evento>/` e o daemon espera o `.response.json` ao lado |

Por exemplo, no terminal em que você vai subir o daemon:

```powershell
$env:LLM_MODEL = "gemini/gemini-3.5-flash"
$env:GEMINI_API_KEY = "<sua chave>"
```

Ou deixe as variáveis de lado e salve o modelo e a chave no painel, na aba Conexões.

Modelos pequenos costumam errar o formato das respostas estruturadas; prefira um modelo forte em código.

Cada chamada ao modelo tem um limite de 300 s (`REPROMEND_LLM_TIMEOUT_SECONDS`). Se o provedor responder que está sobrecarregado (503), com limite por minuto (429) ou com falha interna (500), o daemon espera e tenta de novo: 10 s, 30 s e 90 s (`REPROMEND_LLM_RETRIES`, `REPROMEND_LLM_RETRY_WAIT_SECONDS`). Cada nova tentativa aparece na linha do tempo do incidente.

O painel mostra quantos tokens o ReproMend usou no mês (UTC) e avisa quando o provedor recusa uma chamada por limite de uso. Defina `REPROMEND_MONTHLY_TOKEN_BUDGET` para receber aviso também em 80% e 100% do seu limite; é só aviso, os ciclos continuam. A conta é do que o ReproMend gastou, não da cota que resta no provedor.

### 5. Suba o daemon e abra o painel

Num terminal com o `.venv` do ReproMend ativo e o Docker rodando:

```powershell
repromend serve --repo "C:\caminho\do\seu-app"   # painel em http://127.0.0.1:8787/ui
```

- `--repo` é a raiz do repositório da aplicação. Da próxima vez, `repromend serve` sozinho usa a mesma. Sem `--repo`, ele olha `REPROMEND_REPO_PATH`, depois a pasta atual, se ela tiver um `agent-scope.yaml`, e por fim a última aplicação que atendeu. O `agent-scope.yaml` é lido da raiz (outro arquivo: `REPROMEND_SCOPE_FILE`).
- `--state-dir` (ou `REPROMEND_STATE_DIR`) é onde ficam incidentes, rascunhos de PR, memória dos agentes e o que você salva no painel. O padrão é `.repromend` dentro da aplicação, e cada aplicação tem a sua. Se você só define `REPROMEND_REPO_PATH`, é `.repromend` na pasta atual. O `repromend replay` acha a mesma pasta. Como guarda as chaves salvas no painel, o ReproMend cria um `.gitignore` dentro dela e avisa se o Git ainda levaria o `settings.json`.
- `repromend serve --port 9000` troca a porta. Aí a aplicação precisa de `REPROMEND_DAEMON_URL` apontando para ela (passo 6).

Para conferir que o daemon está no ar: `Invoke-RestMethod http://127.0.0.1:8787/health` responde `status: ok`.

Por padrão o daemon escuta só em `127.0.0.1` e, sem token, só atende a própria máquina. Para aceitar eventos de outro host ou container, defina um token (mínimo 16 caracteres) no daemon e na aplicação:

```powershell
$env:REPROMEND_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(32))"
repromend serve --host 0.0.0.0                # recusa subir em 0.0.0.0 sem REPROMEND_TOKEN
```

Com token, o painel pede o valor uma vez por aba.

O painel tem duas abas:

- **Incidentes:** cada erro com a linha do tempo do ciclo RED/GREEN. O item "Atividade ao vivo" mostra o último passo de cada incidente.
- **Conexões:** o modelo (LLM), o GitHub e os alertas, cada um com um botão de teste, e o passo a passo para plugar o SDK na sua aplicação, com o aviso de quando o último evento chegou.

No topo fica a faixa de status, sempre visível: daemon no ar, ciclos rodando e na fila, Docker, modelo, PRs, alertas e últimos eventos.

O que você salva em Conexões vale mais que as variáveis de ambiente. Fica em `settings.json`, na pasta de estado, fora do repositório e do Git. As chaves nunca voltam para o navegador; o painel mostra só os 4 últimos caracteres.

### 6. Plugue o SDK na aplicação (FastAPI/ASGI)

Instale o SDK no mesmo ambiente Python que roda a aplicação, a partir da pasta em que você clonou o ReproMend:

```powershell
pip install "C:\caminho\do\repromend[sdk]"
```

```python
from fastapi import FastAPI
from repromend.sdk.middleware import ReproMendMiddleware

app = FastAPI()
app.add_middleware(
    ReproMendMiddleware,
    redact_fields=["cpf", "cnpj", "senha", "token_acesso"],
)
```

Suba a aplicação a partir da raiz do repositório, com o SDK ligado:

```powershell
cd C:\caminho\do\seu-app
$env:REPROMEND_ENABLED = "true"
$env:REPROMEND_COMMIT_SHA = git rev-parse HEAD
uvicorn app.main:app --port 8000
```

- O middleware só age com `REPROMEND_ENABLED=true`. Use em desenvolvimento ou *staging*: o evento leva o stack trace e a requisição (já redigida).
- `REPROMEND_COMMIT_SHA` é o commit que a aplicação está rodando; a sandbox reproduz o erro nele. Sem a variável, vale o `HEAD` do repositório na hora do ciclo.
- `REPROMEND_DAEMON_URL` é o endereço do daemon. O padrão, `http://127.0.0.1:8787/events`, serve quando o daemon roda na mesma máquina; defina a variável só se ele estiver noutro endereço. Prefira um IP a `localhost`: no Windows, `localhost` pode tentar o IPv6 antes e atrasar a conexão, e o SDK desiste do envio se o daemon não responde em 2 s. Quando o envio falha, o SDK registra um aviso no log da aplicação (logger `repromend.sdk`), sem afetar a resposta.
- `REPROMEND_TOKEN` é o mesmo token do daemon, se você definiu um.
- O SDK calcula o caminho dos arquivos do stack trace a partir da pasta em que a aplicação roda, e é esse caminho que precisa casar com `owner_paths`. Se a aplicação não roda da raiz do repositório, passe `app_root=r"C:\caminho\do\seu-app"` ao middleware.

O middleware também aceita esses valores como argumentos (`daemon_url`, `token`, `commit_sha`, `enabled`, `environment`).

Em scripts, consumidores de fila e tarefas agendadas, chame o SDK no tratamento da exceção.
Inicie o processo na raiz do repositório com as mesmas variáveis de ambiente acima.
O evento vai sem requisição. Sem um loop de eventos ativo, a chamada espera a tentativa
de envio sem alterar o loop da aplicação. Com um loop ativo, uma thread em segundo
plano faz o envio de forma independente; o encerramento normal do processo aguarda a tentativa.

```python
from repromend.sdk import capture_exception

try:
    processar_proxima_tarefa()
except Exception as exc:
    capture_exception(exc)
    raise
```

### 7. O primeiro incidente

Provoque um erro não tratado numa rota cujo código está em `owner_paths` de um agente. A aplicação responde 500 normalmente, e o incidente aparece no painel. O agente monta o contexto do módulo, pede ao modelo um teste que reproduz o erro (RED) e depois a correção, que só passa se lint, reprodução, unit e contrato ficarem verdes (GREEN). No fim sai o PR (passo 8) ou o rascunho dele em `<pasta de estado>\pr_drafts\`, e o invariante aprendido vai para `<pasta de estado>\memory\<agente>.md`.

Se nada aparece no painel:

- A aba Conexões diz quando chegou o último evento. Se nunca chegou, confira `REPROMEND_ENABLED`, `REPROMEND_DAEMON_URL` e o token no terminal da aplicação. O log do daemon mostra cada `POST /events` recebido.
- O agente é escolhido pelo último arquivo da sua aplicação no stack trace. Se ele não casa com nenhum `owner_paths`, o daemon ignora o erro (a não ser que seja falha de terceiros, passo 9).
- O mesmo erro (mesmo tipo, arquivo e função) é ignorado durante o `cooldown_minutes` do agente depois da primeira vez.

### 8. Abra PRs no GitHub

Sem GitHub configurado, a correção sai como rascunho local em `<pasta de estado>\pr_drafts\`. Para abrir o PR de verdade, preencha o GitHub na aba Conexões ou defina, antes de `repromend serve`:

```powershell
$env:GITHUB_TOKEN = "<token>"
$env:GITHUB_REPO = "seu-usuario/seu-app"
$env:GITHUB_BASE_BRANCH = "main"    # padrão: main
```

- O token precisa de acesso ao repositório com escrita em conteúdo e em Pull Requests: num token *fine-grained*, as permissões **Contents** e **Pull requests** em *Read and write*; num token clássico, o escopo `repo`.
- A branch `repromend/<agente>/...` nasce da branch base no GitHub, e a correção entra nela por commits da API. Então a branch base no GitHub precisa ter o código do incidente: faça push antes.
- Se o GitHub falhar (token sem permissão, fora do ar), a correção não se perde: vira rascunho, e a linha do tempo diz por quê.
- `REPROMEND_PR_DRY_RUN=true` força o rascunho mesmo com o GitHub configurado.

### 9. Falhas de terceiros e alertas

Antes de acionar um agente, o daemon faz uma triagem. Se o erro vem de um serviço de terceiros, não há o que corrigir no código: o incidente fica como **externo** no painel, com o diagnóstico e o que fazer, e nenhum modelo, sandbox ou PR é usado. As regras prontas reconhecem:

- timeout e conexão recusada ou sem DNS (`httpx`, `requests`, `aiohttp`);
- respostas HTTP 429 (limite de requisições), 401/403 (acesso recusado) e 500/502/503/504;
- banco inacessível (`psycopg`, `asyncpg`, SQLAlchemy), com orientação específica para o Supabase, que pausa projetos gratuitos sem uso.

Declare os seus serviços no `agent-scope.yaml` para dar nome a eles e dizer o que fazer:

```yaml
external_services:
  - name: "API do painel do recebedor"
    hosts: ["*.recebedor.com.br"]          # com só hosts, vale para timeout, 429, 5xx...
    action: "Ligar para o suporte do recebedor e pedir a liberação do acesso."
  - name: "Recebedor (cota diária)"
    message_contains: ["limite diário"]     # ou exception_types: ["httpx.ReadTimeout"]
    action: "Pedir aumento da cota ao suporte."
```

A triagem roda antes da escolha do agente: uma falha externa no cliente HTTP ou na sessão do banco é avisada mesmo que nenhum agente cuide daquele arquivo. Cada serviço gera um aviso por cooldown, por mais vezes que a falha se repita. Para desligar as regras prontas e ficar só com as suas, use `builtin_external_rules: false`.

Para receber os avisos, aponte `REPROMEND_ALERT_WEBHOOK_URL` para um receptor (n8n, Make, Zapier ou um sistema seu, que podem repassar para WhatsApp, Telegram ou e-mail), ou preencha os alertas na aba Conexões. O daemon faz um `POST` com JSON a cada desfecho: `external`, `fixed`, `not_fixed` ou `error`. O campo `text` já vem pronto para mensagem, `action` diz o que fazer e `panel_url` abre o incidente (com `REPROMEND_PUBLIC_URL`). Com `REPROMEND_ALERT_TOKEN`, o pedido leva `Authorization: Bearer <token>`. Para conferir o receptor:

```powershell
repromend alert-test   # envia um alerta de exemplo para REPROMEND_ALERT_WEBHOOK_URL
```

O `alert-test` lê só as variáveis de ambiente; o que foi salvo no painel se testa pelo botão da aba Conexões.

### Outros comandos

```powershell
repromend replay <event_id>     # reexecuta um incidente salvo, ou passe o caminho do .json em <pasta de estado>\events\
repromend audit-pr --base main --head HEAD   # audita proativamente as mudanças de um PR por módulo antes do merge
```

O `replay` roda o ciclo no próprio terminal, sem o daemon. Ele usa a mesma aplicação e a mesma pasta de estado do `repromend serve` (outras: `--repo` e `--state-dir`), lê o `agent-scope.yaml` da raiz do repositório (outro: `--scope-file`) e só conhece as variáveis de ambiente: modelo (`LLM_MODEL` ou `--model`), chave do provedor e `GITHUB_*`. O que foi salvo no painel não vale para ele. Por padrão, o resultado vira rascunho; `--open-pr` abre o PR. Ele respeita a triagem; `--skip-triage` roda o ciclo mesmo numa falha externa.

Rodar o mesmo incidente de novo com PR real não falha por "branch já existe": se o PR dele ainda está aberto e só mexe em arquivos que a correção nova também traz, ele recebe os commits novos. Senão (PR fechado, mergeado ou com outros arquivos), sai um PR novo numa branch com sufixo (`-2`, `-3`...), e o PR antigo que ainda estava aberto ganha um comentário apontando o novo.

### Modo proativo por Webhook do GitHub

Além de rodar `repromend audit-pr` pela CLI ou pela GitHub Action reutilizável ([`examples/proactive/`](examples/proactive/README.md)), o daemon pode receber webhooks de Pull Request direto em `POST /webhooks/github`:

1. Defina `REPROMEND_GITHUB_WEBHOOK_SECRET` no ambiente do daemon (sem ela, `POST /webhooks/github` fica desligada e responde `404`).
2. Configure o webhook no repositório do GitHub:
   - **Payload URL:** `https://<seu-dominio>/webhooks/github`
   - **Content type:** `application/json`
   - **Secret:** o mesmo valor de `REPROMEND_GITHUB_WEBHOOK_SECRET` (validado por HMAC-SHA256 em `X-Hub-Signature-256`; corpo limitado a 5 MB e sem uso de `REPROMEND_TOKEN`)
   - **Events:** marque só **Pull requests** (`opened`, `synchronize` e `reopened` disparam auditoria para agentes com `proactive.enabled: true` e `proactive.trigger_on_pr: true`; `ping` responde `200`, outros eventos respondem `202 ignored`)
3. Ative `proactive.enabled: true` nos agentes desejados do `agent-scope.yaml` e configure `GITHUB_REPO` (ou pelo painel) para que eventos de outros repositórios sejam ignorados.
4. **Exposição na internet:** o GitHub precisa alcançar essa rota pela internet. Coloque o daemon atrás de um proxy reverso com HTTPS que exponha **só** `/webhooks/github` — **nunca** exponha o painel (`/ui`, `/api/*`) nem `/events`.

### Recebendo erros do Sentry

O daemon também pode receber webhooks de erro direto do Sentry (SaaS ou self-hosted, pela Integration Platform) em `POST /ingest/sentry`, sem precisar instalar o middleware ASGI do ReproMend:

1. Defina `REPROMEND_SENTRY_WEBHOOK_SECRET` no ambiente do daemon com o **Client Secret** da integração no Sentry (sem ela, `POST /ingest/sentry` fica desligada e responde `404`).
2. Aponte a **Webhook URL** da integração do Sentry para `https://<seu-dominio>/ingest/sentry` e habilite webhooks de erro ou alerta de issue (`Sentry-Hook-Signature` é validada por HMAC-SHA256 sobre o corpo bruto, limitado a 5 MB).
3. Só eventos que trazem uma exceção com stack trace entram no pipeline; os demais respondem `202 ignored`. Antes de gravar qualquer coisa em disco, o daemon redige cabeçalhos, query e corpo sensíveis, remove credenciais/query de URLs, mascara dados pessoais na mensagem e na requisição e recusa caminhos absolutos ou com `..`.
4. **Exposição na internet:** se o Sentry precisar alcançar o daemon pela internet, exponha **só** `/ingest/sentry` atrás de um proxy reverso com HTTPS — **nunca** exponha `/ui`, `/api/*` nem `/events`.

Todas as variáveis, com os valores padrão, estão em [`.env.example`](.env.example).

### Daemon em container

O [`Dockerfile`](Dockerfile) da raiz e [`examples/erp/docker-compose.override.yml`](examples/erp/docker-compose.override.yml) sobem o daemon num container, ao lado da sua aplicação no Docker Compose. O daemon cria a sandbox pelo Docker do host (`/var/run/docker.sock`), e o SDK da aplicação fala com ele pela rede do compose (`http://repromend-daemon:8787/events`).

1. Deixe o ReproMend numa pasta vizinha à da aplicação (`../repromend`, que é o `build` do override) e copie o override para a raiz da aplicação, ao lado do `docker-compose.yml` dela. O override monta a raiz da aplicação em `/workspace/repo` (só leitura) e acrescenta ao serviço `erp-api` as variáveis do SDK: troque esse nome pelo do serviço da sua API.
2. No `.env` da aplicação (o Compose lê esse arquivo; o ReproMend, não), defina pelo menos `REPROMEND_TOKEN`, `LLM_MODEL` e a chave do provedor (`GEMINI_API_KEY`, `ANTHROPIC_API_KEY` ou `OPENAI_API_KEY`). `GIT_SHA` é o commit que a aplicação roda (`git rev-parse HEAD`); sem ele, a sandbox usa o `HEAD`.
3. Construa a imagem da sandbox no Docker do host (o `base_image` do `agent-scope.yaml`): é ele que cria os containers da validação.
4. Suba e confira a sandbox de dentro do container do daemon:

```powershell
docker compose up -d --build
docker compose exec repromend-daemon repromend smoke /workspace/repo   # lint, unit e contrato verdes
```

O painel fica em http://127.0.0.1:8787/ui, só para a própria máquina.

**A pasta dos clones (`REPROMEND_WORK_DIR`).** Cada validação clona o repositório numa pasta nova e monta essa pasta no container da aplicação. Quem monta é o Docker do host, que procura o caminho no host, e não dentro do container do daemon. Por isso o override monta `REPROMEND_WORK_DIR` (padrão `/tmp/repromend-work`) no mesmo caminho dos dois lados. Use sempre um caminho Linux absoluto: num host Linux, ele é uma pasta da máquina; no Docker Desktop (Windows ou macOS), fica dentro da máquina virtual do Docker, e você não precisa criá-la. Sem essa pasta compartilhada, a sandbox recebe `/workspace` vazio e o ciclo para com um erro que cita `REPROMEND_WORK_DIR`. Rodando o daemon direto na máquina, deixe a variável vazia.

O repositório montado tem outro dono no container (num host Linux, o seu usuário; o daemon roda como root), e o git recusa clonar repositório de outro usuário. A imagem já confia nas pastas montadas (`safe.directory`), então o clone funciona com o `:ro`. A aplicação na sandbox roda com o usuário do daemon, que aqui é root, mas continua sem capabilities e com `no-new-privileges`.

**Estado e modo manual.** `REPROMEND_STATE_DIR` é `/app/.repromend`, dentro do container: incidentes, rascunhos de PR, memória dos agentes e o que você salvou no painel somem com `docker compose down` (um `restart` mantém). Para guardar, monte um volume em `/app/.repromend`. No modo manual (`LLM_MODEL=manual/...`), os pedidos ao modelo ficam nessa pasta; entregue as respostas com `docker compose cp`, por exemplo, na demo:

```powershell
docker compose exec repromend-daemon ls /app/.repromend/llm   # o id do evento
docker compose cp ../repromend/examples/demo/manual-answers/01-ReproTestProposal.response.json repromend-daemon:/app/.repromend/llm/<id do evento>/
```

---

## Segurança

- O daemon recebe stack traces e mostra código no painel: mantenha-o em `127.0.0.1` ou protegido por `REPROMEND_TOKEN`, numa rede confiável.
- O código do módulo afetado vai para o modelo que você configurar. Se o código não pode sair da sua rede, use um modelo local (Ollama) ou o modo manual.
- Nenhuma correção é aplicada sozinha: tudo chega como Pull Request para revisão humana.
- URLs nas mensagens de erro saem do SDK sem query string nem usuário e senha (onde costumam ficar chaves de API). Os alertas levam a mensagem do erro e o local, nunca o corpo da requisição.
- Os dados do erro vêm de quem usou a aplicação e podem tentar manipular o modelo. Eles chegam ao prompt marcados como dado externo (com marcadores que o atacante não consegue adivinhar), sem cabeçalhos e com o corpo cortado. Texto com cara de instrução vira um aviso no PR, pedindo revisão redobrada. No PR, o que veio do erro ou do modelo não vira link, imagem nem menção.
- Antes de sair no alerta, e-mail, CPF, CNPJ, cartão, telefone e IP viram marcadores (`[email]`, `[cpf]`...). `REPROMEND_ALERT_DETAIL=minimal` tira a mensagem do erro do alerta; `full` desliga o mascaramento.
- Na sandbox, nada roda como root: a aplicação usa o seu usuário, e o Postgres, o usuário `postgres`. Os dois containers rodam sem capabilities e com `no-new-privileges`. Com o daemon em container, a aplicação usa o usuário do daemon, root (veja "Daemon em container").

Mais detalhes e como reportar falhas em [SECURITY.md](SECURITY.md).

## Limitações conhecidas

- Só Python, com aplicações ASGI (FastAPI/Starlette) e testes em `pytest`.
- O contexto enviado ao modelo é lido da cópia de trabalho do repositório, não do `commit_sha` do incidente; a sandbox, sim, roda no commit do incidente.
- Os ciclos de correção rodam um de cada vez (`REPROMEND_MAX_CONCURRENT_JOBS`, padrão 1), sem fila externa. Se o daemon reiniciar, ele retoma do começo os incidentes das últimas 24 h que ficaram sem desfecho (`REPROMEND_RESUME_ON_START`, `REPROMEND_RESUME_MAX_AGE_HOURS`). Um ciclo interrompido no meio pode, então, chamar o modelo de novo. Depois de duas interrupções no mesmo incidente, ele desiste e marca erro.
- A prova do RED lê a saída do pytest e ignora o que o teste imprime. Mesmo assim, o teste roda na sandbox e, de propósito, consegue forjar essa saída: quem fecha essa porta é a revisão humana do PR.
- A proteção contra *prompt injection* reduz o risco, mas não o elimina: um patch influenciado por dados da requisição só é barrado na revisão humana do PR.
- O mascaramento de dados pessoais reconhece formatos comuns (principalmente brasileiros). Nomes e endereços passam: para não arriscar, use `REPROMEND_ALERT_DETAIL=minimal`.

---

## Documentação e Roadmaps

- [Visão do Produto e Comparativo de Mercado](docs/VISION_AND_MARKET.md)
- [Arquitetura Técnica (v0.2)](docs/ARCHITECTURE.md)
- [Benchmark no ERP Piloto (5 Cases)](docs/ERP_BENCHMARK_CASES.md)
- [Padrões de bug que o agente confere: checklist e regras por projeto](docs/LICOES.md)
- [Painel: como abrir e o que se configura nele](docs/panel.md)
- [Roadmap Master e Índice de Etapas Posteriores](docs/ROADMAP.md)

---

## Autor e Licença

Criado e mantido por **Vitor Alberto Boarreto** — [@Boarreto](https://github.com/Boarreto).

Distribuído sob a licença **MIT**. Consulte o arquivo [LICENSE](LICENSE) para mais detalhes.

> **Aviso:** o ReproMend é fornecido **"COMO ESTÁ"** (*AS IS*), sem garantia de nenhum tipo, expressa ou implícita. Ele executa código escrito por um modelo de linguagem e pode abrir Pull Requests no seu repositório: revise cada mudança antes do merge. Os autores não respondem por danos decorrentes do uso.
