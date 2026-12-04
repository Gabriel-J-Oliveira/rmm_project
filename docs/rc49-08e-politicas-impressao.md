# RC49-08E — Impressão por políticas inteligentes

## Estado desta entrega

A 08E integra a ação de impressão ao editor de políticas inteligentes e ao processamento de campanhas 08D. A política aprovada referencia um perfil de impressão aprovado por UUID e revisão, uma operação tipada (`install`, `update`, `repair` ou `remove`), o escopo de endpoints congelado por identidade, agenda/recorrência, condições, janela, concorrência e comportamento para endpoints offline e condições não atendidas.

O processamento não cria outro scheduler, fila ou executor. `process_job_automations` cria a ocorrência persistida; a ocorrência é vinculada idempotentemente a uma campanha 08D única por revisão e horário da ocorrência; o processador existente de campanhas continua sendo a única via que materializa `AgentJob` para o executor 08C. A manutenção recorrente já existente chama esse processador. As flags `NIGHTOWL_PRINTER_POLICY_CAMPAIGNS_ENABLED`, `NIGHTOWL_PRINTER_CAMPAIGNS_ENABLED`, despacho de campanhas e operações permanecem desligadas por padrão.

Cada campanha originada por política preserva snapshot da revisão, digest, janela, condições, perfil/revisão, operação e coorte. O vínculo de ocorrência usa relação única; a criação de campanha é serializada pela revisão em transação e protegida por restrição única `(source_policy_revision, source_window_start)`. A repetição da mesma ocorrência reusa a campanha e o alvo existentes.

Antes de despachar, o gate revalida política ativa e revisão atual, autorização do operador, UUID e `machine_id`, escopo congelado, perfil e revisão aprovados, digest, validade original da ocorrência, capability, conflitos (incluindo intenção de reinicialização ativa da 04E) e condições. Condições `not_met` ou indeterminadas nunca liberam mutação: ficam aguardando dentro da janela, ou são excluídas conforme o comportamento salvo. Endpoints offline aguardam sem ocupar slots. A confirmação da política autoriza suas ocorrências; não há confirmação individual por campanha. Jobs já enviados seguem acompanhados pelo ciclo 08D.

Para não repetir uma mutação recorrente logo após um resultado confirmado, pode-se reutilizar apenas um resultado 08C `verified` (install/update/repair) ou `removed`/`not_present` (remove), validado contra o job, perfil/revisão/digest exatos, identidade atual e sem recibos conflitantes, operação de impressão posterior ou inventário de impressoras mais novo. A evidência deve ter no máximo 15 minutos. `pending_install`, `pending_remove`, UNC pendente de logon, resultados inconclusivos/antigos e reparo solicitado nunca são tratados como estado satisfeito. Sem evidência recente suficiente, o fluxo segue as verificações e controles normais da campanha.

## Escopo e 04F

O contrato `resolve_policy_target_scope(revision)` retorna uma coorte de snapshots com UUID, `machine_id`, hostname e domínio, e não faz resolução por hostname nem consulta AD. Ele é a fronteira para o adaptador tipado da RC49-04F. Até esse adaptador existir, o escopo de impressoras continua uma seleção explícita, imutável e limitada a 1.000 endpoints. Não há expansão dinâmica de grupo neste incremento.

## Interface

“Aplicar perfil de impressão” aparece como ação selecionável no editor de políticas apenas para usuários que atendem às permissões do catálogo. O formulário carrega revisões aprovadas, fixa a revisão escolhida e permite selecionar operação. Agenda, condições, janela, concorrência, offline e tratamento de condição reutilizam os campos comuns da política. A página de campanhas identifica a origem manual ou a política/revisão; o histórico da ocorrência oferece navegação à campanha correspondente.

## Persistência

A migration `agents.0076_rc49_printer_policy_campaigns`, dependente de `0075_rc49_endpoint_restart_intents`, adiciona o vínculo de revisão/janela e snapshot à campanha, o vínculo único da ocorrência ao alvo, estado de espera por condição e unicidade da campanha da janela. Não há execução de migrations operacionais nesta entrega.

## Validação e limites

Os testes automatizados usam endpoints, operadores, perfis e evidências sintéticos. Incluem reuso idempotente do fluxo 04B → campanha 08D → job 08C, pausa/revogação, condição indeterminada, expiração da janela original, limite de 1.000 alvos e concorrência de transações independentes no PostgreSQL. A validação PostgreSQL é executada no gate explícito do workflow de identidade.

Não foram executadas operações reais em impressoras. Homologação futura deve confirmar flags, permissões e escopo em ambiente autorizado, condições recorrentes, conflitos GPO, resultados 08C e tratamento de filas pendentes; esta implementação não altera o agente nem suas capabilities.
