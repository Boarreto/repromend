# Contribuindo com o ReproMend

<p align="center"><a href="CONTRIBUTING.md">English</a> · <strong>Português (Brasil)</strong></p>

Obrigado pelo interesse em evoluir o **ReproMend**. Este projeto nasce com foco em código limpo, contratos tipados e isolamento rigoroso entre agente e aplicação alvo.

## Setup local

```bash
git clone https://github.com/Boarreto/repromend.git
cd repromend
python -m venv .venv
source .venv/bin/activate  # ou .\.venv\Scripts\Activate.ps1 no Windows
pip install -e ".[sdk,daemon,dev]"
ruff check .
mypy src
pytest -q --cov=repromend
node scripts/check_panel.mjs   # só se mexeu no painel
```

A suíte do `pytest` não precisa de Docker, navegador nem de modelo; para ver o ciclo inteiro, siga a [demo](examples/demo/README.md). Opcional: `pip install pre-commit && pre-commit install` roda o lint antes de cada commit.

Se mexeu no painel (`/ui`), rode também os testes de navegador (eles ficam fora da coleta padrão do `pytest -q`):

```bash
pip install -e ".[sdk,daemon,dev,panel]"
playwright install chromium
pytest -q tests/panel
```

### Atualizando o Ruff

A versão do Ruff é fixa no extra `dev` do `pyproject.toml`, para que a CI e a sua máquina formatem o código do mesmo jeito. Para atualizar, troque a versão fixada e a revisão do hook Ruff em `.pre-commit-config.yaml` juntas, reinstale com `pip install -e ".[sdk,daemon,dev]"`, rode `ruff format .` e `ruff check .` e faça um único commit com a nova versão e os arquivos reformatados.

## O que roda no seu PR

Todo PR, inclusive de fork, passa pelos mesmos checks. Eles rodam sem acesso a segredos e com permissão só de leitura.

| Check | O que confere |
| :--- | :--- |
| **Lint, tipos e painel** | `ruff check`, `mypy src` e a sintaxe do JavaScript do painel |
| **Testes** | `pytest` no Ubuntu (Python 3.11 a 3.14) e no Windows (Python 3.12), com cobertura mínima de 80%. O macOS (Python 3.12) roda num workflow diário, fora dos checks do PR |
| **Painel** | `pytest -q tests/panel` no Chromium via Playwright (layout, rotas, filtros, paginação e temas) |
| **Pacote** | o wheel monta, passa no `twine check` e instala num ambiente vazio |
| **Demo** | os testes da demo e o `repromend smoke` na sandbox Docker |
| **Segurança** | CodeQL, `pip-audit` e revisão das dependências novas (vulnerabilidade alta ou licença GPL/AGPL barram o PR) |

O merge só acontece com o check **CI ok** verde e a revisão do mantenedor. Na primeira contribuição, o GitHub pede aprovação do mantenedor antes de rodar os workflows; é normal o PR ficar parado alguns minutos esperando isso.

## Diretrizes de arquitetura para PRs

1. **Desacoplamento obrigatório:** Nunca adicione lógica específica de um projeto/ERP no núcleo do pacote. Toda customização deve acontecer via `agent-scope.yaml` ou adaptadores plugáveis.
2. **Segurança antes de conveniência:** Patches do agente nunca podem bypassar `_validate_guardrails`, nunca devem ter `auto_merge=True` por padrão e a sandbox deve manter rede isolada (`internal=True`) por padrão.
3. **Contratos explícitos:** Toda entrada/saída de LLM, evento ou configuração deve ser modelada com Pydantic v2.
4. **Higiene de commit:** Rode os comandos do setup acima antes de abrir o Pull Request; um PR com teste novo para o que mudou é revisado mais rápido. Use mensagens no padrão Conventional Commits (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`).

## Onde contribuir

Consulte o [Roadmap Master](docs/ROADMAP.md) e os roadmaps individuais em `docs/roadmaps/` para escolher entregas abertas das próximas fases.
