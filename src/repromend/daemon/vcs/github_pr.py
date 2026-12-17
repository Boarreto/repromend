# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""Integração VCS com PyGithub para abertura de Pull Requests auditáveis."""

import os
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from repromend.daemon.orchestrator.loop import HealingOutcome
from repromend.daemon.orchestrator.untrusted import md_code, md_text
from repromend.daemon.scope.ast_mapper import normalize_repo_path
from repromend.schemas.config import AgentScopeConfig, SandboxConfig
from repromend.schemas.events import ErrorEvent
from repromend.sdk.sanitizer import find_secret_patterns


class PRResult(BaseModel):
    created: bool
    dry_run: bool = False
    branch_name: str
    pr_url: str | None = None
    pr_number: int | None = None
    draft_path: str | None = None
    message: str
    # True quando o PR já existia (o mesmo incidente rodou de novo) e só foi atualizado.
    reused: bool = False


def build_branch_name(agent_name: str, event: ErrorEvent) -> str:
    safe_agent = "".join(c if c.isalnum() or c in "-_" else "-" for c in agent_name.lower())
    return f"repromend/{safe_agent}/{event.fingerprint[:8]}-{event.event_id[:6]}"


def _identifier(text: str, limit: int = 80) -> str:
    """Nome de exceção ou função vindo do evento: só letras, números, "_" e "."."""
    return re.sub(r"[^A-Za-z0-9_.]", "_", text)[:limit] or "?"


def build_pr_title(agent_name: str, event: ErrorEvent) -> str:
    exception = _identifier(event.exception_type)
    return f"fix({agent_name}): resolve {exception} in {_identifier(event.culprit_function)}"


def build_validation_note(
    agent: AgentScopeConfig | None = None, sandbox: SandboxConfig | None = None
) -> str:
    """Rodapé do PR: diz só o que a sandbox de fato usou (rede, banco e etapas rodadas)."""
    if sandbox is None:
        environment = "sandbox Docker isolada"
    else:
        details = ["com acesso à rede" if sandbox.network_access else "sem acesso à rede"]
        details.append("PostgreSQL efêmero" if sandbox.postgres else "sem banco de dados")
        environment = f"sandbox Docker isolada ({', '.join(details)})"
    if agent is None:
        return f"Validado em {environment}."
    stages = []
    if agent.lint_command:
        stages.append("lint")
    stages.append("teste de reprodução")
    stages.append("testes unitários")
    if agent.test_commands.contract:
        stages.append("testes de contrato")
    listed = ", ".join(stages[:-1]) + f" e {stages[-1]}"
    return f"Validado em {environment}: {listed}."


def build_pr_description(
    agent_name: str,
    event: ErrorEvent,
    outcome: HealingOutcome,
    agent: AgentScopeConfig | None = None,
    sandbox: SandboxConfig | None = None,
) -> str:
    """Gera o corpo Markdown estruturado para o Pull Request do incidente."""
    # Texto do evento (vem de fora) e o que o modelo escreveu entram como Markdown inerte:
    # sem link, imagem, HTML nem menção (@), para o PR não virar canal de phishing.
    modified_list = "\n".join(f"- {md_code(path)}" for path in sorted(outcome.patches))
    exception = md_code(f"{event.exception_type}: {event.exception_message}")
    origin = md_code(f"{event.culprit_file}:{event.culprit_function}")
    invariant = md_text(outcome.learned_invariant).replace("\n", "\n> ")
    warning = ""
    if outcome.injection_hints:
        hints = ", ".join(md_code(hint, 80) for hint in outcome.injection_hints[:5])
        warning = (
            "> [!WARNING]\n"
            "> O evento contém texto com cara de instrução para o modelo "
            f"({hints}). Revise o patch com atenção redobrada: ele pode ter sido "
            "influenciado por dados da requisição.\n\n"
        )
    return (
        f"## ReproMend Autofix — {md_code(agent_name)}\n\n"
        f"{warning}"
        f"**Incidente:** {md_code(event.event_id)} ({md_code(event.fingerprint)})\n"
        f"**Exceção:** {exception}\n"
        f"**Origem:** {origin}\n"
        f"**Iterações na sandbox:** {outcome.iterations_used}\n\n"
        f"### Causa Raiz\n{md_text(outcome.root_cause)}\n\n"
        f"### Invariante Aprendido (Memória do Módulo)\n"
        f"> {invariant}\n\n"
        f"### Arquivos Incluídos (Teste de Regressão + Patch)\n{modified_list}\n\n"
        "---\n"
        f"*{build_validation_note(agent, sandbox)} Revisão humana obrigatória: o ReproMend "
        "nunca faz merge.*\n"
    )


MAX_BRANCH_ATTEMPTS = 20


class BranchPlan(BaseModel):
    model_config = {"arbitrary_types_allowed": True}

    name: str
    # PR aberto que vai receber os commits novos (o mesmo incidente rodou de novo).
    open_pr: Any | None = None
    # PRs abertos que não dava para reaproveitar e que o PR novo substitui.
    superseded: list[Any] = []


def prepare_branch(
    repo: Any, branch_name: str, base_sha: str, patch_paths: set[str] | None = None
) -> BranchPlan:
    """Branch para o PR do incidente, sem atropelar o que já está no GitHub.

    - não existe: cria a partir da base;
    - tem PR aberto que só mexe em arquivos do patch novo: reaproveita (os commits novos
      sobrescrevem todos eles);
    - tem PR aberto com outros arquivos (sobrariam mudanças da tentativa anterior), ou teve
      PR fechado ou mergeado: usa `<branch>-2`, `-3`... sem reescrever o que foi revisado;
    - existe sem PR nenhum (sobra de um ciclo interrompido): volta para a base e reaproveita.
    """
    from github import GithubException

    owner = repo.owner.login
    superseded: list[Any] = []
    for attempt in range(1, MAX_BRANCH_ATTEMPTS + 1):
        name = branch_name if attempt == 1 else f"{branch_name}-{attempt}"
        try:
            repo.create_git_ref(ref=f"refs/heads/{name}", sha=base_sha)
            return BranchPlan(name=name, superseded=superseded)
        except GithubException as exc:
            if exc.status != 422 or "already exists" not in str(exc.data).lower():
                raise
        pulls = list(repo.get_pulls(state="all", head=f"{owner}:{name}"))
        open_pr = next((pr for pr in pulls if pr.state == "open"), None)
        if open_pr is not None:
            changed = {changed_file.filename for changed_file in open_pr.get_files()}
            if patch_paths is None or changed <= patch_paths:
                return BranchPlan(name=name, open_pr=open_pr, superseded=superseded)
            superseded.append(open_pr)
            continue
        if not pulls:
            repo.get_git_ref(f"heads/{name}").edit(sha=base_sha, force=True)
            return BranchPlan(name=name, superseded=superseded)
    raise RuntimeError(f"{branch_name} e as variações -2..-{MAX_BRANCH_ATTEMPTS} já têm PR")


class GitHubPRCreator:
    def __init__(
        self,
        token: str | None = None,
        repo_full_name: str | None = None,
        base_branch: str | None = None,
        dry_run: bool | None = None,
        drafts_dir: str | Path = ".repromend/pr_drafts",
    ) -> None:
        self.token = token if token is not None else os.getenv("GITHUB_TOKEN")
        self.repo_full_name = (
            repo_full_name if repo_full_name is not None else os.getenv("GITHUB_REPO")
        )
        self.base_branch: str = base_branch or os.getenv("GITHUB_BASE_BRANCH") or "main"
        self.dry_run = (
            dry_run
            if dry_run is not None
            else os.getenv("REPROMEND_PR_DRY_RUN", "false").lower() == "true"
        )
        self.drafts_dir = Path(drafts_dir)

    def create_fix_pr(
        self,
        agent_name: str,
        event: ErrorEvent,
        outcome: HealingOutcome,
        agent: AgentScopeConfig | None = None,
        sandbox: SandboxConfig | None = None,
    ) -> PRResult:
        branch_name = build_branch_name(agent_name, event)
        title = build_pr_title(agent_name, event)
        body = build_pr_description(agent_name, event, outcome, agent, sandbox)

        if outcome.status != "fixed" or not outcome.patches:
            return PRResult(
                created=False,
                dry_run=self.dry_run,
                branch_name=branch_name,
                message=f"PR ignorado: outcome.status='{outcome.status}' sem patches válidos.",
            )

        extra_secrets = [self.token] if self.token else []
        for patch_path, patch_body in outcome.patches.items():
            leaked = find_secret_patterns(patch_body, extra_secrets)
            if leaked:
                return PRResult(
                    created=False,
                    dry_run=True,
                    branch_name=branch_name,
                    message=(
                        f"PR bloqueado por segurança: possível segredo em {patch_path} "
                        f"({', '.join(leaked)})."
                    ),
                )

        if self.dry_run or not self.token or not self.repo_full_name:
            draft_file = self._write_local_draft(event.event_id, branch_name, title, body, outcome)
            reason = (
                "Modo dry-run ativo."
                if self.dry_run
                else "GITHUB_TOKEN ou GITHUB_REPO não configurados."
            )
            return PRResult(
                created=False,
                dry_run=True,
                branch_name=branch_name,
                draft_path=str(draft_file),
                message=f"{reason} Rascunho salvo localmente em {draft_file}.",
            )

        from github import Auth, Github, GithubException, UnknownObjectException

        gh = Github(auth=Auth.Token(self.token))
        repo = gh.get_repo(self.repo_full_name)

        base_sha = repo.get_git_ref(f"heads/{self.base_branch}").object.sha
        # Só o prefixo "./": lstrip("./") tirava o ponto de ".github/" e de ".env".
        clean_patches = {
            normalize_repo_path(path): content for path, content in outcome.patches.items()
        }
        plan = prepare_branch(repo, branch_name, base_sha, set(clean_patches))
        branch_name, open_pr = plan.name, plan.open_pr

        for clean_path, content in sorted(clean_patches.items()):
            commit_msg = f"fix({agent_name}): update {clean_path} for incident {event.event_id[:8]}"
            try:
                existing = repo.get_contents(clean_path, ref=branch_name)
                if isinstance(existing, list):
                    raise ValueError(f"Caminho aponta para diretório no GitHub: {clean_path}")
                repo.update_file(
                    path=clean_path,
                    message=commit_msg,
                    content=content,
                    sha=existing.sha,
                    branch=branch_name,
                )
            except UnknownObjectException:
                repo.create_file(
                    path=clean_path,
                    message=commit_msg,
                    content=content,
                    branch=branch_name,
                )

        if open_pr is not None:
            # O mesmo incidente rodou de novo (replay, retomada depois de reinício): o PR
            # aberto recebe os commits novos em vez de falhar com "branch já existe".
            open_pr.edit(title=title, body=body)
            return PRResult(
                created=False,
                reused=True,
                branch_name=branch_name,
                pr_url=open_pr.html_url,
                pr_number=open_pr.number,
                message=f"Pull Request #{open_pr.number} já existia e foi atualizado.",
            )

        pr = repo.create_pull(
            title=title,
            body=body,
            head=branch_name,
            base=self.base_branch,
        )

        try:
            pr.add_to_labels("repromend", "automated-fix")
        except GithubException:
            # Labels opcionais não devem falhar a abertura do PR
            pass

        for old in plan.superseded:
            # Não fecha nada sozinho: quem revisou o PR antigo decide.
            try:
                old.create_issue_comment(
                    f"O ReproMend rodou este incidente de novo e abriu o #{pr.number}, com "
                    "outro conjunto de arquivos. Este PR pode ser fechado."
                )
            except GithubException:
                pass

        return PRResult(
            created=True,
            dry_run=False,
            branch_name=branch_name,
            pr_url=pr.html_url,
            pr_number=pr.number,
            message=f"Pull Request #{pr.number} aberto com sucesso.",
        )

    def _write_local_draft(
        self,
        event_id: str,
        branch_name: str,
        title: str,
        body: str,
        outcome: HealingOutcome,
    ) -> Path:
        self.drafts_dir.mkdir(parents=True, exist_ok=True)
        draft_path = self.drafts_dir / f"pr_{event_id}.md"
        sections = [
            f"# {title}",
            f"**Branch sugerida:** `{branch_name}`",
            "",
            body,
            "## Conteúdo dos Patches Validados",
        ]
        for rel_path, content in sorted(outcome.patches.items()):
            sections.append(f"\n### `{rel_path}`\n```python\n{content}\n```")
        draft_path.write_text("\n".join(sections), encoding="utf-8")
        return draft_path
