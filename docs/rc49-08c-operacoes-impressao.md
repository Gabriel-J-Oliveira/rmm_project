# RC49-08C — Operações de impressão por endpoint

## Escopo da implementação

Este incremento adiciona solicitações tipadas de instalação, atualização, reparo, remoção e verificação de filas, usando a revisão aprovada de um perfil de impressão. A interface fica na seção de impressoras do endpoint. Cada solicitação identifica o endpoint e `machine_id`, perfil/revisão/hash, operação, operador e `request_id`; o job é um `operational_action` v2 existente. Não há motor, fila, executor ou persistência de operações paralelo.

O dispatcher usa uma allowlist backend por UUID, `NIGHTOWL_PRINTER_OPERATIONS_ENABLED` e `NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED`, ambas `False` por padrão. A allowlist é vazia por padrão. O agente precisa anunciar `operational_action:printer_profile_operation:2` e `jobs_protocol_v2`, estar em Windows e sob token administrativo, com `operational_action` e `printer_profile_operation` explicitamente autorizados em configuração local. A versão 2 acrescenta evidências tipadas anterior/posterior; agentes que anunciam apenas a versão 1 não recebem os jobs. O pull revalida identidade única, lifecycle, operador/permissões, escopo opcional já existente, capability recente, flags, perfil corrente aprovado, digest e conflitos. Não há migração: AgentJob, recibos idempotentes, histórico e auditoria existentes são suficientes; a migration 0074 não foi criada nem renumerada.

## Tipos e limites de execução

- Somente escopo `machine`. O serviço não impersona a sessão interativa e não altera filas de usuário.
- Perfil UNC usa comandos fixos `PrintUIEntry /ga` e `/gd`. A resposta distingue `pending_install` de `pending_remove`. `Get-Printer` executado pelo serviço SYSTEM descreve no máximo a observação do contexto de serviço; não comprova efetividade na sessão interativa do usuário. Nenhuma impersonação é feita nesta etapa.
- Perfil TCP/IP aceita somente driver `preinstalled`, de arquitetura compatível verificada no endpoint, e portas RAW ou LPR. O executor valida destino, parâmetros da porta, driver e fila antes de dizer `verified`.
- Estratégia de driver `approved_package`, instalação de driver, perfis de usuário, comandos livres, scripts PowerShell configuráveis e páginas de teste não são executados.
- Remover, atualizar ou reparar uma fila TCP/IP exige que a configuração observada (fila, driver, porta e propriedades do provedor Windows) corresponda à impressão digital persistida pelo agente. Divergência ou reutilização detectável do nome bloqueia a mutação. A intenção durável é gravada antes da chamada de alteração; após interrupção, somente `verify` reconcilia o estado, sem repetição automática. Esta etapa não remove drivers nem portas, que podem ser preexistentes ou compartilhados.
- A política de segurança Windows Point and Print não é reduzida. Conflitos detectáveis na árvore local de políticas bloqueiam mutações. A origem GPO efetiva não é universalmente observável pelo serviço; ausência de conflito detectado não prova que uma fila futura não será imposta por domínio. Configurações não comprovadamente próprias não são sobrescritas.
- O journal de propriedade fica no armazenamento protegido de jobs do agente, é durável e vinculado ao `machine_id`; dados inválidos ou pontos de reparse bloqueiam a ação. Histórico operacional e ACK ficam em `AgentJob`/recibos e auditoria Django.

## Confirmação, retries e resultado ambíguo

O timeout do job é 120 segundos, com limite de 110 segundos para o processo PowerShell. Se houver timeout, interrupção, falha depois do despacho ou perda de ACK, a operação não é repetida automaticamente: a API exige reconciliação e aceita ACK tardio somente para job efetivamente despachado, resultado completo vinculado ao snapshot, sem conflito de recibo. A retenção do resultado síncrono após o sinal de cancelamento reutiliza o comportamento já exercitado na RC49-04C. Não se encerra processo remoto de instalação de driver — esse executor não instala drivers; em timeout, o processo de gerenciamento local é terminado e o estado permanece inconclusivo.

O backend valida campos exatos, identidade, fila, perfil, revisão, digest e estados permitidos por operação. Evidências `before`/`after` têm esquema tipado e distinguem ausente, divergente, parcial e inconclusivo. `verified` para TCP/IP exige fila/driver/arquitetura e protocolo efetivo RAW/LPR compatíveis com propriedades do provedor Windows. Para UNC, evidência observada por SYSTEM nunca prova efetividade da sessão interativa; resultados permanecem `pending_install` ou `pending_remove`. Falhas, filas divergentes e replays conflitantes não são tratados como sucesso. A verificação somente leitura continua disponível durante reconciliação; mutações permanecem bloqueadas.

## API, UI e privacidade

- `GET /api/agent/printer-operations/<endpoint UUID>/` lista disponibilidade, perfis aprovados compatíveis e histórico real.
- `POST` na mesma rota requer sessão, CSRF, RBAC e confirmação explícita do endpoint e perfil antes de criar o job.
- `GET .../jobs/<job UUID>/` consulta somente job do mesmo endpoint e operador.
- As respostas são `private, no-store`; não há URL de download, credencial ou dado de usuário.
- A UI permite seleção de perfil/operação, apresenta resultado e histórico persistidos e não simula sucesso. O E2E usa endpoint/API sintéticos interceptados e verifica que nenhum `AgentJob` é criado.

## Ativação futura

Não habilitar flags ou allowlist globalmente. Primeiro é necessário revisar a cadeia de confiança/Point and Print e ownership no ambiente alvo, reconciliar a identidade do endpoint por UUID/machine_id, instalar uma release Windows assinada que contenha o executor, e obter autorização operacional separada. Uma ativação piloto exigirá explicitamente ambas as flags e UUID autorizado, além de habilitação local do agente; nenhuma configuração de produção ou agente é alterada por esta PR.

Não houve execução real em impressoras, alterações de GPO, teste de página, deploy, migration operacional ou publicação Windows. O E2E automatizado sintético não é homologação de Windows Print Management, compartilhamento, driver, GPO ou aplicação no próximo logon.
