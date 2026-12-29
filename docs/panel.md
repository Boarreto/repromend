# Painel

O painel é a página `/ui` do daemon: incidentes com a linha do tempo do ciclo RED/GREEN e a aba Conexões, onde se configuram o modelo, o GitHub e os alertas.

O aviso de eventos fora dos `owner_paths` sobrevive à reinicialização do daemon. O arquivo `ignored_scope.json` na pasta de estado guarda apenas o total e os cinco nomes de arquivo distintos mais recentes, já sanitizados. Depois de ajustar o escopo, use **Limpar aviso** para zerar o contador e remover esses nomes sem apagar incidentes.

No incidente corrigido, **Ver diff** mostra só as linhas que a correção muda em cada arquivo, numeradas e comparadas com o commit em que o erro aconteceu. O arquivo inteiro continua em Resultado.

## Como abrir

Num terminal, na pasta do ReproMend, com o Docker rodando:

```powershell
.\.venv\Scripts\Activate.ps1
repromend serve --repo "C:\caminho\do\seu-app"
```

Da próxima vez, `repromend serve` sozinho abre a mesma aplicação. O terminal mostra o endereço do painel, `http://127.0.0.1:8787/ui` (com `--port`, a porta muda). Se o daemon tem `REPROMEND_TOKEN`, o painel pede o token uma vez por aba.

A tela atual fica no endereço (`#incidents/<id>`, `#connections/github`): recarregar a página ou usar o botão voltar mantém você onde estava.

## Simulador de escopo e triagem

No **Início**, dentro de **Guardiões & Memória de Módulo**, o botão **Abrir simulador** abre o **Simulador de escopo & triagem (0 tokens)**. Você informa o arquivo culpado, a exceção, a mensagem e, se quiser, uma URL externa, e ele responde o que aconteceria com um incidente assim: assumido por um agente (com os arquivos do escopo, os de só leitura e os limites do agente), ignorado por estar fora de todos os `owner_paths`, bloqueado por caminho inseguro (absoluto ou com `..`) ou classificado pela triagem como falha de serviço externo.

É só uma simulação: não cria incidente, não grava nada em disco e não chama modelo nem Docker. Também não testa correção nenhuma; para isso, o erro precisa acontecer de verdade ou ser reexecutado num incidente salvo.

## Verificações de segurança

Ainda no **Início**, o card **Verificações de segurança** mostra o estado atual do daemon: autenticação da API, proteção da pasta de estado, isolamento de rede da sandbox, revisão humana e prova RED, fronteiras de escopo (`owner_paths`), HMAC dos webhooks externos e mascaramento de dados pessoais nos alertas. Cada item vem com um estado (ok, alerta ou crítico) e, quando algo pede ajuste, a ação sugerida.

O card só relata: ele não muda configuração nenhuma. Corrigir continua sendo editar o `agent-scope.yaml`, as variáveis de ambiente ou a tela de Conexões, conforme a ação indicada.

## Deduplicação (cooldown)

Quando há erros repetidos em espera, o **Início** mostra **Deduplicação (Cooldown · N)** em Guardiões & Memória de Módulo: cada fingerprint em cooldown com o agente, o número de ocorrências e o último disparo. **Liberar** tira um fingerprint da lista e **Limpar todos** esvazia a lista inteira; nos dois casos, o próximo erro igual pode ser processado na hora, sem esperar o `cooldown_minutes` do agente.

Liberar não apaga incidente nenhum e não muda o `cooldown_minutes` configurado: só encerra a espera dos fingerprints listados.

## Resposta manual do LLM

Com um modelo manual em uso, o detalhe do incidente mostra **Aguardando resposta manual do LLM** enquanto o ciclo espera. Ali você pode copiar o prompt completo, ver onde ficam os arquivos de pedido e de resposta, ou colar o objeto JSON da resposta e clicar em **Enviar resposta JSON**, sem precisar gravar o arquivo na mão.

A resposta precisa seguir o schema do pedido: JSON fora do schema é rejeitado, o erro aparece no próprio card e o ciclo continua esperando uma resposta válida. Nada é chamado em API de modelo nesse modo; quem responde é você ou outro agente.

## Baixar o .patch

Num incidente com correção, ao lado de **Ver diff** fica **Baixar .patch**: ele baixa `repromend-<id>.patch`, com a correção validada e o teste de regressão, pronto para aplicar com `git apply` onde você quiser.

Baixar não aplica nada: não muda o seu repositório, não faz commit e não abre Pull Request.

## Busca e filtro de datas

Acima da lista de incidentes há uma busca (erro, arquivo ou agente) e os campos **De** e **Até**, no formato `dd/mm/aaaa` ou pelo calendário ao lado de cada campo. O calendário continua aberto depois de escolher um dia; Esc, um clique fora ou o botão dele fecham, e **Hoje** e **Limpar** fecham ao aplicar. Os dois dias entram inteiros, no horário do seu navegador, e o filtro combina com a busca e com os chips de situação; **Limpar** desfaz busca e datas de uma vez.

O painel mostra até 200 incidentes por vez. **Carregar mais** acrescenta a próxima página à lista. A busca e as datas são aplicadas pelo daemon antes da paginação, então você pode encontrar um incidente antigo sem carregar as páginas anteriores. Os chips de situação filtram os itens já carregados.

## Webhooks recebidos

Em **Conexões**, **Webhooks recebidos** mostra os endereços que o GitHub e o Sentry chamam. Cada um liga quando o segredo dele é salvo. **Gerar segredo para o GitHub** cria um valor para colar nos dois lados; ele aparece inteiro só até você sair da tela.

**Testar** manda uma entrega assinada para o próprio daemon, sem iniciar ciclo nenhum. As últimas entregas de cada origem aparecem com o desfecho: auditado, virou incidente (com o botão que o abre), ignorado, em andamento, interrompido ou a falha que houve. **Interrompido** quer dizer que o daemon parou no meio da auditoria: no GitHub, reenvie a entrega em **Recent Deliveries**. Entregas com a assinatura errada só entram num contador, zerado quando o daemon reabre. O registro fica em `webhooks.json`, na pasta de estado, sem segredos.

## Este computador

O daemon mostra uma notificação do sistema quando cada incidente termina, sem webhook e sem mudar o seu projeto. Clicar nela, no Windows, abre o PR ou o incidente. Você pode escolher também o aviso de quando um erro chega, ou desligar. O texto segue **Detalhe no alerta**.

A mesma tela diz se o ReproMend abre sozinho com o computador e mostra o comando para ligar ou desligar. O painel não muda isso por conta própria.

## Idioma

O painel segue o idioma do navegador, português ou inglês. O seletor **PT / EN**, acima do tema, troca e guarda a escolha neste navegador. Diagnósticos e erros escritos pelo daemon continuam em português.

## Consumo de tokens

Em **Situação do sistema**, o quadro **Tokens no mês** mostra quantos tokens o ReproMend gastou no mês corrente (UTC). Sem limite definido, mostra também o número de chamadas; com `REPROMEND_MONTHLY_TOKEN_BUDGET`, a porcentagem do limite, e o **Início** ganha um aviso a partir de 80% e outro ao passar de 100%. Se o provedor recusar uma chamada por limite de uso (429), o aviso aparece por 24 horas, com ou sem limite definido. Os números vêm no campo `token_usage` de `GET /api/status`.

Por padrão é só um aviso: nenhum ciclo é bloqueado. Com `REPROMEND_TOKEN_BUDGET_BLOCK=true`, ao atingir o limite o ReproMend para de chamar o modelo até o mês virar ou o limite aumentar; o incidente termina com o erro na linha do tempo, sem rodar a sandbox. A chamada que cruza o limite ainda acontece, porque o gasto só é conhecido na resposta, então trate-o como um freio e não como um teto exato. A conta soma o `usage` devolvido nas respostas ao ReproMend; não consulta a cota que resta na sua conta do provedor. O modo manual e o teste de conexão não entram na conta.

## Rotas que essas telas usam

| Recurso | Rota |
| :--- | :--- |
| Simulador de escopo e triagem | `POST /api/simulate` |
| Verificações de segurança | `GET /api/security` |
| Limpar aviso de eventos fora de escopo | `DELETE /api/ignored-scope` |
| Cooldown: listar | `GET /api/cooldowns?limit=50` |
| Cooldown: liberar um ou todos | `DELETE /api/cooldowns` (com `?fingerprint=...` para um só) |
| Resposta manual do LLM | `POST /api/incidents/<id>/manual-response` |
| Baixar o .patch | `GET /api/incidents/<id>/patch` |
| Lista de incidentes | `GET /api/incidents?limit=200&offset=0` |

Para uso direto da API, `GET /api/incidents` também aceita `since` e `until` (data `YYYY-MM-DD` ou ISO-8601), além de `q`, `agent` e `status`. O parâmetro `offset` pula esse número de resultados após os filtros e começa em zero.

## O que se configura nele

O que você salva em Conexões vale mais que as variáveis de ambiente e fica em `settings.json`, na pasta de estado. As chaves não voltam ao navegador: o painel mostra só os 4 últimos caracteres. A pasta de estado nasce com um `.gitignore` que a deixa fora do Git, e o painel avisa se o arquivo já estiver sendo rastreado.

### Modelos

Em **Conexões > Modelos (LLM)** você salva vários modelos, cada um com a sua chave e, se for o caso, o seu servidor:

- **Adicionar:** escolha o provedor, escreva o nome (`gemini-3.5-flash` basta; o painel completa para `gemini/gemini-3.5-flash`) e cole a chave. **Salvar e testar** faz uma chamada curta e, se o modelo responder, passa a usá-lo. Se não responder, ele fica salvo e o que estava em uso continua.
- **Mesma chave:** um segundo modelo do mesmo provedor pode ficar com o campo da chave vazio.
- **Trocar:** use o seletor no topo da página ou o botão **Usar**. A troca vale a partir do próximo ciclo; um ciclo que já começou termina com o modelo anterior.

### O painel abriu vazio

Se o modelo, as chaves e os incidentes sumiram, o daemon provavelmente está olhando para outra aplicação ou outra pasta de estado. O terminal mostra as duas ao subir; troque com `repromend serve --repo` e `--state-dir`. O painel e o terminal mostram um aviso quando a pasta da aplicação não existe, não é um repositório Git ou não tem um `agent-scope.yaml` válido.

O `repromend replay`, o `repromend audit-pr` e o `repromend doctor` usam o modelo e as chaves salvos no painel. Para o GitHub e os alertas, `replay --open-pr`, `audit-pr --comment` e `alert-test` leem só as variáveis de ambiente.

O passo a passo completo, do clone ao primeiro incidente, está no [README](../README.md#começando-powershell).
