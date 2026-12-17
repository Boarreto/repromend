## Summary

<!-- Explain what this PR changes and why. Link any related issue: Closes #... -->

## Checklist

- [ ] No project-specific/ERP logic added to the core package (`agent-scope.yaml` / adapters only)
- [ ] Security guardrails preserved (`_validate_guardrails`, `auto_merge=False`, `internal=True` sandbox)
- [ ] New or updated tests cover the change
- [ ] Local checks passed:
  - [ ] `ruff check .`
  - [ ] `mypy src`
  - [ ] `pytest -q --cov=repromend`
  - [ ] `node scripts/check_panel.mjs` *(if `src/repromend/daemon/ui/index.html` changed)*
