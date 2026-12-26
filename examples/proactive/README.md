# Proactive mode on pull requests (GitHub Actions)

<p align="center"><a href="README.md"><strong>English</strong></a> · <a href="README.pt-BR.md">Português (Brasil)</a></p>

To run ReproMend on every pull request:

1. Set `proactive.enabled: true` on the agents you want in `agent-scope.yaml`.
2. Add the `LLM_API_KEY` secret to the repository settings.
3. Create `.github/workflows/repromend.yml`:

```yaml
name: ReproMend Proativo
on: [pull_request]
permissions: { contents: read, pull-requests: write }
jobs:
  proactive:
    uses: Boarreto/repromend/.github/workflows/repromend-proactive.yml@v0.3.1
    with:
      repromend-ref: v0.3.1
      model: gemini/gemini-3.5-flash
    secrets:
      llm_api_key: ${{ secrets.LLM_API_KEY }}
```

Pin the same version in both places (`@v0.3.1` and `repromend-ref`), with a tag or a commit SHA. The workflow refuses `main`, because your CI would run — with the model key and permission to comment — whatever happened to be on main that day.

Every push to the PR runs the audit again. Each agent's comment is updated in place, instead of stacking a new one each time. When the bug is gone, the comment says it is clean.

## Limits

- **PR from a fork:** GitHub does not pass secrets to workflows triggered by `pull_request` from a fork. Without the key, the audit is skipped with a warning on the check, which stays green.
- **Sandbox image:** the `sandbox.base_image` image must be in a public registry, because Docker pulls it on its own. If it is built from a Dockerfile in your repository, add a `docker build` step with the same tag before it.
