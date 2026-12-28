# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import json
import os
import subprocess
import sys
from enum import StrEnum
from pathlib import Path
from typing import Annotated, get_args

import typer
import uvicorn
import yaml
from pydantic import ValidationError

from repromend import __version__
from repromend.daemon import alerts
from repromend.daemon.auth import TOKEN_ENV, configured_token, is_loopback_host, token_problem
from repromend.daemon.orchestrator.loop import HealingOrchestrator, HealingStatus
from repromend.daemon.preflight import repo_problem
from repromend.daemon.proactive import auditor as proactive_auditor
from repromend.daemon.proactive.diff import collect_changesets
from repromend.daemon.sandbox.runner import SandboxRunner
from repromend.daemon.scope.ast_mapper import build_scope_context, match_agent_for_file
from repromend.daemon.state_dir import protect_state_dir, state_problem
from repromend.daemon.storage import INFERRED_INCIDENT_STATUSES, EventStore, load_event_file
from repromend.daemon.token_usage import TokenBudgetExceeded
from repromend.daemon.triage import triage_event
from repromend.daemon.vcs.github_pr import GitHubPRCreator
from repromend.daemon.vcs.pr_commenter import CommentResult, post_report
from repromend.daemon.workspace import REPO_ENV, STATE_ENV, remember, resolve_workspace
from repromend.schemas.config import DEFAULT_LLM_MODEL, ScopeFileConfig, load_scope_config
from repromend.schemas.proactive import ProactiveReport
from repromend.sdk.sanitizer import redact_message

app = typer.Typer(help="ReproMend CLI — guardião autônomo de debug por módulo.")


def _print_version(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_print_version,
            is_eager=True,
            help="Mostra a versão do ReproMend (a mesma do /health) e sai.",
        ),
    ] = False,
) -> None:
    """Opções gerais da CLI."""


class InitTemplate(StrEnum):
    postgres = "postgres"
    minimal = "minimal"


_POSTGRES_SETUP = """\
  postgres:  # Banco temporário para os testes.
    image: "postgres:16-alpine"  # Imagem do servidor.
    tmpfs: true  # Guarda os dados em memória.
    db: "app_test"  # Nome do banco de teste.
    user: "test"  # Usuário local da sandbox.
    password: "test"  # Senha de teste, sem credenciais reais.
  setup_commands:  # Comandos que preparam o banco antes dos testes.
    - "alembic upgrade head"
"""

_SCOPE_TEMPLATE = """\
version: 1  # Versão do formato deste arquivo.

sandbox:  # Ambiente isolado em que os testes rodam.
  base_image: "app-sandbox:test"  # Imagem com as dependências do projeto.
  network_access: false  # Bloqueia o acesso à rede externa.
{postgres}
agents:  # Um agente por módulo.
  - name: "module-guardian"  # Identificador do agente.
    owner_paths:  # Caminhos que ele pode alterar, relativos à raiz do repositório.
      - "app/modules/example/**"
    read_only_context: []  # Arquivos dos quais ele só vê as assinaturas públicas.
    test_commands:  # Como reproduzir o erro e testar o módulo.
      repro_dir: "tests/regressions"  # Pasta para o teste de regressão.
      unit: "pytest tests/example -x -q"  # Comando dos testes unitários.
    lint_command: "ruff check app/modules/example"  # Verificação de estilo.
    guardrails:  # Limites para cada correção.
      max_iterations: 4  # Número máximo de tentativas.
      max_files_modified: 3  # Quantos arquivos podem mudar.
      cooldown_minutes: 20  # Espera antes de reprocessar o mesmo erro.
      require_repro_test: true  # Exige um teste que reproduza o erro.
      auto_merge: false  # Deixa o merge para revisão humana.
"""


@app.command()
def init(
    output: Path | None = None,
    template: Annotated[
        InitTemplate, typer.Option(help="Use minimal para projetos sem banco de dados.")
    ] = InitTemplate.postgres,
) -> None:
    """Gera um arquivo agent-scope.yaml inicial."""
    target = output or Path("agent-scope.yaml")
    postgres = _POSTGRES_SETUP if template == InitTemplate.postgres else ""
    try:
        with target.open("x", encoding="utf-8") as scope:
            scope.write(_SCOPE_TEMPLATE.format(postgres=postgres))
    except FileExistsError:
        typer.echo(f"Arquivo já existe: {target}", err=True)
        raise typer.Exit(code=1) from None
    except OSError as exc:
        # A folder path, a read-only location, etc. — report the path and why
        # it cannot be written instead of leaking a traceback.
        typer.echo(f"Não foi possível gravar o arquivo {target}: {exc.strerror or exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"Criado {target} com sucesso.")


def _load_scope_config_or_exit(path: Path, *, as_json: bool = False) -> ScopeFileConfig:
    """Carrega o agent-scope.yaml ou sai com código 2 e uma mensagem clara.

    Sem traceback: arquivo ausente, ilegível ou fora de UTF-8, YAML quebrado e
    campo errado são erros de quem configurou, não do programa. Com ``as_json``,
    o erro sai como um único objeto JSON em stdout, para consumo em CI.
    """
    errors: list[str] = []
    header: str | None = None
    try:
        return load_scope_config(path)
    except FileNotFoundError:
        errors = [f"Arquivo de configuração não encontrado: {path}"]
    except OSError as exc:
        errors = [f"Não foi possível ler o arquivo de configuração {path}: {exc.strerror or exc}"]
    except UnicodeDecodeError:
        errors = [
            f"O arquivo de configuração não está em UTF-8: {path}. "
            "Salve-o como UTF-8 e tente de novo."
        ]
    except yaml.YAMLError as exc:
        problem = getattr(exc, "problem", None) or str(exc)
        mark = getattr(exc, "problem_mark", None)
        where = f" (linha {mark.line + 1}, coluna {mark.column + 1})" if mark else ""
        errors = [f"YAML inválido em {path}: {problem}{where}"]
    except ValidationError as exc:
        header = f"Configuração inválida em {path}:"
        for detail in exc.errors():
            field = ".".join(str(part) for part in detail["loc"]) or "(raiz)"
            message = "campo obrigatório" if detail["type"] == "missing" else detail["msg"]
            errors.append(f"{field}: {message}")
    if as_json:
        payload = {"ok": False, "path": str(path), "errors": errors}
        typer.echo(json.dumps(payload))
    else:
        if header is not None:
            typer.echo(header, err=True)
        for error in errors:
            typer.echo(f"  {error}" if header is not None else error, err=True)
    raise typer.Exit(code=2) from None


@app.command("validate-config")
def validate_config(
    path: Path | None = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Imprime o resultado em JSON (para CI).")
    ] = False,
) -> None:
    """Valida a sintaxe e os contratos do agent-scope.yaml."""
    target = path or Path("agent-scope.yaml")
    cfg = _load_scope_config_or_exit(target, as_json=as_json)
    if as_json:
        names = [agent.name for agent in cfg.agents]
        payload = {"ok": True, "path": str(target), "agents": names, "errors": []}
        # Só ASCII: no Windows, a saída redirecionada não sai em UTF-8.
        typer.echo(json.dumps(payload))
    else:
        typer.echo(f"Configuração válida: {len(cfg.agents)} agente(s) configurado(s).")


@app.command()
def serve(
    host: str = "127.0.0.1",
    port: int = 8787,
    reload: bool = False,
    repo_path: Annotated[
        Path | None,
        typer.Option(
            "--repo", "--repo-path", help="Pasta da aplicação. Sem ela, usa a da última vez"
        ),
    ] = None,
    state_dir: Annotated[
        Path | None,
        typer.Option(help="Pasta de estado. Padrão: .repromend dentro da aplicação"),
    ] = None,
) -> None:
    """Inicia o daemon HTTP de ingestão de eventos e o painel (/ui)."""
    if repo_path is not None and not repo_path.is_dir():
        typer.echo(f"A pasta da aplicação não existe: {repo_path}", err=True)
        raise typer.Exit(code=2)
    token = configured_token()
    problem = token_problem(token)
    if problem:
        typer.echo(problem, err=True)
        raise typer.Exit(code=2)
    if token is None and not is_loopback_host(host):
        typer.echo(
            f"Recusado: --host {host} expõe o daemon na rede sem autenticação. "
            f"Defina {TOKEN_ENV} ou use --host 127.0.0.1. Para gerar um token: "
            'python -c "import secrets; print(secrets.token_urlsafe(32))"',
            err=True,
        )
        raise typer.Exit(code=2)
    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    typer.echo(f"Painel: http://{shown}:{port}/ui (status ao vivo e aba Conexões)")
    # Só avisa: o painel também mostra o problema, e o arquivo pode ser criado com o daemon no ar.
    workspace = resolve_workspace(repo_path, state_dir)
    repo = workspace.repo
    if repo.is_dir():
        again = " (a da última vez; para trocar, use --repo)"
        typer.echo(f"Aplicação: {repo}{again if workspace.source == 'última vez' else ''}")
        remember(workspace)
    typer.echo(f"Estado: {workspace.state_dir}")
    missing = repo_problem(
        repo, Path(os.getenv("REPROMEND_SCOPE_FILE", str(repo / "agent-scope.yaml")))
    )
    protect_state_dir(workspace.state_dir)
    for warning in (state_problem(workspace.state_dir), missing):
        if warning:
            typer.echo(f"Atenção: {warning['message']}\n{warning['action']}", err=True)
    # O daemon lê as duas ao ser importado, aqui ou no processo que o --reload cria.
    os.environ[REPO_ENV] = str(repo)
    os.environ[STATE_ENV] = str(workspace.state_dir)
    uvicorn.run("repromend.daemon.api:app", host=host, port=port, reload=reload)


@app.command()
def smoke(
    repo_path: Annotated[Path, typer.Argument(help="Caminho do repositório alvo (ex: seu ERP)")],
    scope_file: Annotated[
        Path | None, typer.Option(help="Caminho customizado para agent-scope.yaml")
    ] = None,
    agent_name: Annotated[str | None, typer.Option(help="Nome do agente a testar")] = None,
) -> None:
    """Executa smoke test na sandbox Docker + Postgres tmpfs sem chamar LLM."""
    resolved_repo = repo_path.resolve()
    cfg_path = scope_file or (resolved_repo / "agent-scope.yaml")
    config = _load_scope_config_or_exit(cfg_path)

    agent = (
        next((a for a in config.agents if a.name == agent_name), None)
        if agent_name
        else config.agents[0]
    )
    if agent is None:
        typer.echo(f"Agente não encontrado: {agent_name}", err=True)
        raise typer.Exit(code=1)

    typer.echo(f"Executando smoke test na sandbox para '{agent.name}'...")
    runner = SandboxRunner(resolved_repo)
    result = runner.run_validation(sandbox_cfg=config.sandbox, agent_cfg=agent, commit_sha="HEAD")

    typer.echo(
        f"Run ID: {result.run_id} | Sucesso: {result.success} | Etapa falha: {result.failed_stage}"
    )
    for step in result.executions:
        typer.echo(f"\n$ {step.command} (exit={step.exit_code}, {step.duration_seconds}s)")
        if step.stdout:
            typer.echo(step.stdout[:1000])
        if step.stderr:
            typer.echo(f"STDERR: {step.stderr[:1000]}")

    if not result.success:
        raise typer.Exit(code=1)


def _incident_field(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        return "-"
    return "".join(char if char.isprintable() else " " for char in redact_message(value))


_INCIDENT_STATUSES = sorted({*get_args(HealingStatus), *INFERRED_INCIDENT_STATUSES})
_STATUS_CHOICES = ", ".join(_INCIDENT_STATUSES)


@app.command()
def incidents(
    status: Annotated[
        str | None,
        typer.Option(help=f"Filtrar por status do incidente. Valores: {_STATUS_CHOICES}"),
    ] = None,
    limit: Annotated[int, typer.Option(min=1, help="Número máximo de incidentes")] = 20,
    repo_path: Annotated[
        Path | None, typer.Option("--repo", "--repo-path", help="Pasta da aplicação")
    ] = None,
    state_dir: Annotated[Path | None, typer.Option(help="Diretório de estado local")] = None,
) -> None:
    """Lista os incidentes locais mais recentes sem precisar do daemon."""
    if status is not None:
        status = status.strip()
        if status not in _INCIDENT_STATUSES:
            raise typer.BadParameter(
                f"Status inválido. Valores: {_STATUS_CHOICES}", param_hint="--status"
            )
    workspace = resolve_workspace(repo_path, state_dir)
    store = EventStore(workspace.state_dir, create_dirs=False)
    rows = store.list_incidents(limit=limit, status=status)
    if not rows:
        typer.echo("Nenhum incidente encontrado.")
        return

    typer.echo("Data\tStatus\tAgente\tArquivo")
    fields = ("timestamp", "status", "agent", "culprit_file")
    encoding = getattr(sys.stdout, "encoding", None)
    for row in rows:
        line = "\t".join(_incident_field(row.get(key)) for key in fields)
        if encoding and not line.isascii():
            # No Windows, a saída redirecionada pode usar uma página de código limitada.
            line = line.encode(encoding, errors="replace").decode(encoding)
        typer.echo(line)


@app.command()
def replay(
    event_file: Annotated[str, typer.Argument(help="Caminho do JSON do evento ou event_id salvo")],
    repo_path: Annotated[
        Path | None,
        typer.Option(
            "--repo", "--repo-path", help="Pasta da aplicação. Sem ela, usa a da última vez"
        ),
    ] = None,
    scope_file: Annotated[Path | None, typer.Option(help="Caminho para agent-scope.yaml")] = None,
    model: Annotated[str | None, typer.Option(help="Modelo LiteLLM a usar")] = None,
    state_dir: Annotated[Path | None, typer.Option(help="Diretório de estado local")] = None,
    open_pr: Annotated[
        bool, typer.Option(help="Abre PR real no GitHub em vez de salvar rascunho")
    ] = False,
    skip_triage: Annotated[
        bool,
        typer.Option(help="Roda o ciclo mesmo se a triagem disser que a falha é externa"),
    ] = False,
) -> None:
    """Reexecuta localmente um ErrorEvent salvo para depurar prompts e correções."""
    workspace = resolve_workspace(repo_path, state_dir)
    resolved_repo, resolved_state = workspace.repo, workspace.state_dir
    resolved_model: str = model or os.getenv("LLM_MODEL") or DEFAULT_LLM_MODEL
    cfg_path = scope_file or (resolved_repo / "agent-scope.yaml")
    config = _load_scope_config_or_exit(cfg_path)

    protect_state_dir(resolved_state)
    store = EventStore(resolved_state)
    # Arquivo que existe é lido como arquivo; qualquer outra coisa é um event_id.
    as_file = Path(event_file)
    try:
        event = load_event_file(as_file) if as_file.is_file() else store.load_event(str(event_file))
    except FileNotFoundError:
        typer.echo(f"Evento não encontrado: {event_file}", err=True)
        raise typer.Exit(code=1) from None
    except ValueError:
        typer.echo(f"Evento inválido: {event_file}", err=True)
        raise typer.Exit(code=1) from None
    agent = match_agent_for_file(event.culprit_file, config)

    diagnosis = None if skip_triage else triage_event(event, config)
    if diagnosis is not None:
        typer.echo(f"Problema externo ({diagnosis.service}), não é bug no código.")
        typer.echo(diagnosis.diagnosis)
        typer.echo(f"O que fazer: {diagnosis.action}")
        typer.echo(f"Regra: {diagnosis.rule}. Use --skip-triage para rodar o ciclo mesmo assim.")
        return

    if agent is None:
        typer.echo(f"Arquivo '{event.culprit_file}' fora de qualquer owner_paths.", err=True)
        raise typer.Exit(code=1)

    typer.echo(
        f"Replay do incidente {event.event_id} no agente '{agent.name}' "
        f"(modelo={resolved_model})..."
    )
    try:
        context = build_scope_context(
            resolved_repo, agent, event.culprit_file, resolved_state, commit_sha=event.commit_sha
        )
    except ValueError as exc:
        typer.echo(f"Erro: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    runner = SandboxRunner(resolved_repo)
    orchestrator = HealingOrchestrator(
        model=resolved_model,
        runner=runner,
        state_dir=resolved_state,
        api_base=os.getenv("LLM_API_BASE") or None,
        progress=lambda step, data: store.append_progress(event.event_id, step, data),
    )

    try:
        outcome = orchestrator.heal(event=event, sandbox_cfg=config.sandbox, context=context)
    except TokenBudgetExceeded as exc:
        typer.echo(f"Erro: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"Resultado: status={outcome.status} | iterações={outcome.iterations_used}")

    pr_result = None
    if outcome.status == "fixed":
        pr_creator = GitHubPRCreator(dry_run=not open_pr, drafts_dir=resolved_state / "pr_drafts")
        pr_result = pr_creator.create_fix_pr(
            agent.name, event, outcome, agent=agent, sandbox=config.sandbox
        )
        store.append_progress(
            event.event_id, "pr", {"message": pr_result.message, "url": pr_result.pr_url}
        )
        typer.echo(pr_result.message)
    elif outcome.last_stderr:
        typer.echo(outcome.last_stderr[:1500])

    store.save_outcome(event.event_id, agent.name, outcome, pr_result)


@app.command("alert-test")
def alert_test() -> None:
    """Envia um alerta de exemplo para REPROMEND_ALERT_WEBHOOK_URL (confere o receptor)."""
    url = alerts.webhook_url()
    if url is None:
        typer.echo(f"Defina {alerts.ALERT_URL_ENV} com uma URL http(s).", err=True)
        raise typer.Exit(code=1)
    payload = alerts.sample_alert()
    ok, detail = alerts.send_alert(payload, url, os.getenv(alerts.ALERT_TOKEN_ENV) or None)
    typer.echo(f"Alerta de teste: {detail}")
    if not ok:
        raise typer.Exit(code=1)


@app.command("audit-pr")
def audit_pr(
    base: Annotated[str, typer.Option("--base", help="Ref ou SHA base do PR")] = "main",
    head: Annotated[str, typer.Option("--head", help="Ref ou SHA de destino do PR")] = "HEAD",
    repo_path: Annotated[
        Path | None, typer.Option("--repo-path", help="Caminho do repositório alvo")
    ] = None,
    scope_file: Annotated[
        Path | None, typer.Option("--scope-file", help="Caminho para agent-scope.yaml")
    ] = None,
    model: Annotated[str | None, typer.Option("--model", help="Modelo LiteLLM a usar")] = None,
    state_dir: Annotated[
        Path | None, typer.Option("--state-dir", help="Diretório de estado local")
    ] = None,
    pr_number: Annotated[
        int | None, typer.Option("--pr-number", help="Número do Pull Request no GitHub")
    ] = None,
    comment: Annotated[
        bool,
        typer.Option(
            "--comment/--no-comment",
            help="Publica comentário no PR no GitHub em vez de salvar só rascunho",
        ),
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Imprime os relatórios em JSON")] = False,
) -> None:
    """Audita as alterações de um Pull Request nos agentes com modo proativo ativo."""
    resolved_repo = (repo_path or Path(os.getenv("REPROMEND_REPO_PATH", "."))).resolve()
    resolved_state = state_dir or Path(os.getenv("REPROMEND_STATE_DIR", ".repromend"))
    resolved_model: str = model or os.getenv("LLM_MODEL") or DEFAULT_LLM_MODEL
    env_scope = os.getenv("REPROMEND_SCOPE_FILE")
    cfg_path = scope_file or (
        Path(env_scope) if env_scope else (resolved_repo / "agent-scope.yaml")
    )
    github_repo = os.getenv("GITHUB_REPO") or os.getenv("GITHUB_REPOSITORY") or None

    try:
        config = load_scope_config(cfg_path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        typer.echo(f"Erro ao carregar configuração ({cfg_path}): {exc}", err=True)
        raise typer.Exit(code=2) from None

    try:
        changesets = collect_changesets(
            resolved_repo,
            base,
            head,
            config,
            repo=github_repo,
            pr_number=pr_number,
        )
    except (ValueError, RuntimeError, subprocess.SubprocessError, OSError) as exc:
        typer.echo(f"Erro ao extrair diff ({base}...{head}): {exc}", err=True)
        raise typer.Exit(code=2) from None

    if not changesets:
        if as_json:
            typer.echo("[]")
        else:
            typer.echo("Nenhuma alteração no escopo de agentes com modo proativo ativo.")
        return

    protect_state_dir(resolved_state)
    agents_by_name = {agent.name: agent for agent in config.agents}
    reports: list[ProactiveReport] = []
    deliveries: list[tuple[ProactiveReport, CommentResult]] = []
    had_error = False

    for changeset in changesets:
        agent = agents_by_name[changeset.agent_name]
        try:
            report = proactive_auditor.audit_changeset(
                changeset,
                agent,
                config.sandbox,
                repo_path=resolved_repo,
                state_dir=resolved_state,
                model=resolved_model,
            )
        except NotImplementedError as exc:
            typer.echo(
                f"Núcleo do modo proativo ainda não disponível ({exc}).",
                err=True,
            )
            raise typer.Exit(code=2) from None
        except Exception as exc:
            safe_err = redact_message(f"{type(exc).__name__}: {exc}")
            typer.echo(f"Erro ao auditar agente '{agent.name}': {safe_err}", err=True)
            raise typer.Exit(code=2) from None

        reports.append(report)
        if report.status == "error":
            had_error = True

        drafts_dir = resolved_state / "pr_drafts"
        try:
            delivery = post_report(
                report,
                repo=github_repo,
                dry_run=not comment,
                drafts_dir=drafts_dir,
            )
        except Exception as exc:
            # Preserva o rascunho local se a publicação no GitHub falhar.
            delivery = post_report(report, dry_run=True, drafts_dir=drafts_dir)
            safe_err = redact_message(f"{type(exc).__name__}: {exc}")
            typer.echo(
                f"Falha ao publicar comentário do agente '{agent.name}': {safe_err}",
                err=True,
            )
            had_error = True
        deliveries.append((report, delivery))

    if as_json:
        typer.echo(
            json.dumps(
                [report.model_dump(mode="json") for report in reports],
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        for report, delivery in deliveries:
            typer.echo(
                f"[{report.agent_name}] status={report.status} | "
                f"achados={len(report.findings)} | {report.summary}"
            )
            typer.echo(f"  {delivery.message}")

    if had_error:
        raise typer.Exit(code=2)

    should_fail = any(
        (report.status == "findings" or bool(report.findings))
        and agents_by_name[report.agent_name].proactive.fail_check_on_bug_found
        for report in reports
    )
    if should_fail:
        raise typer.Exit(code=1)
