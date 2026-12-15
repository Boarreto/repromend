# Painel

O painel é a página `/ui` do daemon: incidentes com a linha do tempo do ciclo RED/GREEN e a aba Conexões, onde se configuram o modelo, o GitHub e os alertas.

No incidente corrigido, **Ver diff** mostra só as linhas que a correção muda em cada arquivo, numeradas e comparadas com o commit em que o erro aconteceu. O arquivo inteiro continua em Resultado.

## Como abrir

Num terminal, na pasta do ReproMend, com o Docker rodando:

```powershell
.\.venv\Scripts\Activate.ps1
repromend serve --repo "C:\caminho\do\seu-app"
```

Da próxima vez, `repromend serve` sozinho abre a mesma aplicação. O terminal mostra o endereço do painel, `http://127.0.0.1:8787/ui` (com `--port`, a porta muda). Se o daemon tem `REPROMEND_TOKEN`, o painel pede o token uma vez por aba.

A tela atual fica no endereço (`#incidents/<id>`, `#connections/github`): recarregar a página ou usar o botão voltar mantém você onde estava.

## O que se configura nele

O que você salva em Conexões vale mais que as variáveis de ambiente e fica em `settings.json`, na pasta de estado. As chaves não voltam ao navegador: o painel mostra só os 4 últimos caracteres. A pasta de estado nasce com um `.gitignore` que a deixa fora do Git, e o painel avisa se o arquivo já estiver sendo rastreado.

### Modelos

Em **Conexões > Modelos (LLM)** você salva vários modelos, cada um com a sua chave e, se for o caso, o seu servidor:

- **Adicionar:** escolha o provedor, escreva o nome (`gemini-3.5-flash` basta; o painel completa para `gemini/gemini-3.5-flash`) e cole a chave. **Salvar e testar** faz uma chamada curta e, se o modelo responder, passa a usá-lo. Se não responder, ele fica salvo e o que estava em uso continua.
- **Mesma chave:** um segundo modelo do mesmo provedor pode ficar com o campo da chave vazio.
- **Trocar:** use o seletor no topo da página ou o botão **Usar**. A troca vale a partir do próximo ciclo; um ciclo que já começou termina com o modelo anterior.

### O painel abriu vazio

Se o modelo, as chaves e os incidentes sumiram, o daemon provavelmente está olhando para outra aplicação ou outra pasta de estado. O terminal mostra as duas ao subir; troque com `repromend serve --repo` e `--state-dir`. O painel e o terminal mostram um aviso quando a pasta da aplicação não existe, não é um repositório Git ou não tem um `agent-scope.yaml` válido.

O `repromend replay` e o `repromend alert-test` não leem o `settings.json`: rodam só com as variáveis de ambiente.

O passo a passo completo, do clone ao primeiro incidente, está no [README](../README.md#começando-powershell).
