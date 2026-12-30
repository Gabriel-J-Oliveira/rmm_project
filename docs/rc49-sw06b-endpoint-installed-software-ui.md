# RC49 SW-06B — Interface de softwares instalados

## Escopo desta entrega

A aba Softwares do endpoint apresenta o inventário real em uma lista pesquisável, com fabricante, versão, tamanho estimado e data de instalação. A seleção abre detalhes somente leitura, incluindo arquitetura e origem quando fornecidas pelo inventário. Valores não coletados permanecem indicados como não informados; nenhum programa ou resultado é fabricado.

A ação de atualização aparece como link para a operação manual da Central de Software somente quando a resposta do servidor indicar `update.available=true` e fornecer um UUID de pacote compatível. A Central abre a aba de operação manual, seleciona a operação e pacote solicitados após revalidar a elegibilidade pelo endpoint.

## Fronteira com o executor

O contrato de desinstalação de um item descoberto no inventário ainda não foi publicado pelo Codex 1. Portanto, nesta UI a desinstalação fica desabilitada e explica que o executor por inventário não está conectado. A UI não cria AgentJobs, não chama uma API de operação de software por conta própria e não executa `UninstallString`/`QuietUninstallString`.

Quando o contrato for integrado, a tela aceita metadados operacionais fornecidos pelo backend no item (`management.operations`, motivo tipado, referência tipada do alvo e histórico real) e uma implementação autenticada de `window.NightOwlInstalledSoftwareOperations`. Antes de solicitar uma mutação, a interface mostra nome do programa e hostname, UUID exato e Machine ID observado. O backend continuará responsável por RBAC, identidade, elegibilidade, conflito, idempotência, job e auditoria. A resposta de acompanhamento deve vir do job persistido; a tela atualiza o inventário para confirmar o estado posterior.

O método de reconciliação somente leitura recebe o ID da operação histórica e as identidades do endpoint. Uma reconciliação retornada pelo servidor permanece junto ao item de histórico original; a tela não infere sucesso a partir da presença ou ausência local de um item.

## Testes

Os fixtures de navegador usam somente endpoints, programas e identificadores sintéticos. O teste confirma busca, item sem versão, detalhes, estado de bloqueio, identidade exibida, layout mobile e ausência de AgentJob. Nenhum instalador, operação remota ou comando de remoção é executado.

## Pendência de integração

Para liberar desinstalação e reconciliação, integrar o contrato tipado/API do Codex 1 e seu provider autenticado. A UI deliberadamente não adivinha rota, request body, registro de inventário nem método de uninstall. O update pela biblioteca reutiliza a operação manual existente; o E2E de atualização dependerá de um pacote compatível elegível na resposta real do servidor.
