# Modo proativo em Pull Requests (GitHub Actions)

<p align="center"><a href="README.md">English</a> · <strong>Português (Brasil)</strong></p>

Para rodar o ReproMend a cada Pull Request:

1. Ative `proactive.enabled: true` nos agentes desejados do `agent-scope.yaml`.
2. Cadastre o segredo `LLM_API_KEY` nas configurações do repositório.
3. Crie `.github/workflows/repromend.yml`:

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

Fixe a mesma versão nos dois lugares (`@v0.3.1` e `repromend-ref`), com uma tag ou o SHA de um commit. O workflow recusa `main`, porque a sua CI rodaria, com a chave do modelo e permissão de comentar, o que estivesse na main naquele dia.

Cada push no PR roda a auditoria de novo. O comentário de cada agente é atualizado no lugar, sem empilhar um novo a cada vez. Quando o bug some, o comentário passa a dizer que está limpo.

## Limites

- **PR vindo de fork:** o GitHub não repassa segredos para workflows disparados por `pull_request` de fork. Sem a chave, a auditoria é pulada com um aviso no check, que fica verde.
- **Imagem da sandbox:** a imagem de `sandbox.base_image` precisa estar num registro público, porque o Docker a baixa sozinho. Se ela é montada a partir de um Dockerfile do seu repositório, acrescente antes um passo `docker build` com a mesma tag.
