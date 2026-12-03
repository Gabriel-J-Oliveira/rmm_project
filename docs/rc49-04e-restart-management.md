# RC49-04E — Gestão inteligente de reinicializações

## Escopo e segurança

O fluxo de reinicialização usa `AgentJob`, o catálogo de ações nativas, as automações/políticas existentes e o runner existente. Não cria scheduler nem fila próprios. O contrato é `windows_restart:1`; o agente revalida identidade, autorização, condições locais e conflitos antes de solicitar o reboot. Aplicações não são forçadas a fechar e o agente não reinicia a máquina por causa de um ACK perdido ou timeout.

Os gates `NIGHTOWL_WINDOWS_RESTART_ENABLED` e `NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED` são falsos por padrão. `NIGHTOWL_WINDOWS_RESTART_ALLOWED_ENDPOINT_IDS` começa vazio. A concorrência é configurável, com máximo de cinco endpoints. As flags devem permanecer desabilitadas até aprovação operacional explícita. Endpoints só são aceitos se a identidade for única, a capability estiver confirmada e a evidência de tipo for uma workstation/notebook/desktop. Servidores, VMs, hypervisors e tipo desconhecido são recusados; fabricante/modelo com identificação virtual também é recusado.

## Evidência de reboot

O agente combina fontes do registro Windows e do Windows Update Agent. Cada origem conserva estado, identificador de origem e instante de coleta. O estado consolidado é `pending` se qualquer fonte confirmar pendência; `not_pending` somente quando todas as fontes necessárias foram lidas e negam pendência; qualquer falha ou ausência de fontes resulta em `indeterminate`. O campo legado `reboot_pending` é `true`, `false` ou `null`, respectivamente. `null` não pode ser convertido em autorização para reiniciar.

Sessões são consultadas via Windows Terminal Services e classificadas como ativas/desbloqueadas, bloqueadas, conectadas, desconectadas, sem usuário ou indeterminadas. Falha de consulta não é tratada como ausência de usuário. Comprimentos de texto enviados ao WTS são medidos em bytes UTF-16; as estruturas nativas usam alinhamento sequencial do ABI Windows. Sessão bloqueada ou desconectada não significa ausência de usuário. A modalidade “sem usuários conectados” falha fechada quando há sessão presente ou informação incompleta. A notificação requer evidência de entrega antes de aguardar resposta ou executar. A aprovação/notificação congela o conjunto observado de Session ID, SID e estado; o agente compara novamente esse conjunto imediatamente antes do reboot. Inclusão, remoção, mudança de estado ou identidade desconhecida bloqueia a solicitação.

## Modalidades

- `inform`: consulta e registra evidências, sem solicitar reboot.
- `when_no_users`: aguarda comprovação de ausência de sessões interativas.
- `notify_defer`: notifica sessões elegíveis, registra entrega e decisão; adiamentos e seu prazo são persistidos.
- `authorized_window`: executa apenas dentro da janela e timezone congelados na intenção, mediante autorização de manutenção.
- `technician_approval`: permanece pendente até aprovação por operador com permissão específica.

Parâmetros padrão: aviso 15 minutos (mínimo 5), adiamento 30 minutos, até 3 adiamentos, janela 19:00–23:00 em `America/Sao_Paulo`, concorrência 5, `force=false`. O operador deve escolher explicitamente a autorização de manutenção; “report only” das integrações existentes permanece inalterado.

## Estados e reconciliação

`EndpointRestartIntent` persiste modo, endpoint e Machine ID congelados, operador, parâmetros, autorização, prazo, janela, baseline de boot, adiamentos e evidências. `EndpointRestartAttempt` registra cada fase e o AgentJob correspondente. Uma intenção ativa por endpoint é garantida no banco. Cancelamento é permitido somente antes do despacho; após a solicitação de reinício, o estado não é reversível por cancelamento.

O reboot só é confirmado por inventário autenticado com o mesmo Machine ID, `last_boot_time` posterior à solicitação e ao baseline, e uptime menor que o baseline. Desconexão, heartbeat isolado, job criado ou ACK isolado não confirmam reboot. Timeout, ACK perdido ou execução ambígua tornam o resultado inconclusivo e bloqueiam repetição automática. A ocorrência conserva seu `expires_at` original; o prazo separado `reconciliation_expires_at` encerra a espera de retorno (24 horas por padrão, configurável de 1 a 168 horas), registra o resultado inconclusivo e libera o slot sem repetir o reboot. Evidência autenticada de boot pode reconciliar a intenção mesmo após esse prazo; isso resolve o histórico e não reabre nem repete o reboot. No agente, um journal local durável vincula intenção, AgentJob e Machine ID antes da chamada Windows. O retorno de `InitiateSystemShutdownEx` registra somente que o countdown foi agendado, não que o reboot terminou; operações mutáveis permanecem serializadas/bloqueadas até novo boot confirmado. Inspeções somente leitura, inclusive a coleta necessária para comprovar o novo boot, não são bloqueadas pelo journal. O mesmo AgentJob nunca pode solicitar novamente o reboot, inclusive após reinício do serviço e reconciliação de boot.

Antes de criar/despachar trabalho, o backend e o agente verificam permissões, capability, identidade, janela, política, status da intenção e conflitos com operações mutáveis, atualizações, limpeza ou resultados não reconciliados. Uma instalação de software concluída que aguarda reboot não é tratada como instalação concorrente; um alvo de software inconclusivo continua bloqueando. Jobs `update_agent` expirados antes do despacho e resultados posteriores reconciliados sem conflito não bloqueiam o reboot; resultados despachados ainda inconclusivos ou com recibos conflitantes bloqueiam. A execução exclusiva no agente também impede concorrência local.

## Integração com políticas

As políticas inteligentes usam o mesmo catálogo, AutomationOccurrence e AgentJob. O snapshot da ocorrência conserva ação, revisão, parâmetros, escopo, operador e prazo; despacho revalida a permissão do operador/aprovador, identidade, revogação, estado de pausa e a janela original. O aviso completo precisa caber tanto na janela quanto no prazo congelado antes de agendar o reboot. Para política, aprovação da política autoriza ocorrências dentro do escopo; cada ocorrência ainda revalida condições atuais no agente imediatamente antes da mutação. Condições locais indeterminadas não autorizam reinício e são aguardadas ou ignoradas conforme a política. Instalações iniciadas não são interrompidas pelo encerramento da janela.

As modalidades `technician_approval` e `notify_defer` não estão disponíveis em políticas recorrentes neste incremento; a validação rejeita explicitamente essas combinações. Permanecem disponíveis no fluxo manual conforme os respectivos contratos. A interface de endpoint expõe histórico, tentativas, aprovação/cancelamento auditados e apresenta-se em uma coluna em telas estreitas; a decisão de adiamento é registrada pelo mecanismo Windows de notificação, não simulada pela interface web.

## Migration

A migration de reinicializações é `agents.0075_rc49_endpoint_restart_intents`. A PR #100 (08D) reserva `0074`; nesta branch a dependência está temporariamente em `0073_rc49_printer_profiles` para permitir os testes sem incorporar trabalho ainda não integrado. Após a integração da 08D, ajustar a dependência definitiva para `0074_rc49_printer_operation_campaigns` e validar o grafo final antes de merge. Não aplicar migrations operacionais nesta tarefa.

## Verificações e limites

Os testes usam somente dados sintéticos e simuladores. Cobrem os gates fechados, allowlist, idempotência, permissões, estados terminais, aprovação, cancelamento, identidade, sessão vinculada, aviso dentro da janela, retenção do prazo congelado, expiração finita de `awaiting_return`, reconciliação tardia após liberação do slot, resolução dos conflitos de software/update_agent e prova de novo boot; o harness Windows cobre agregação tri-state das fontes, proteção local contra replay do mesmo job e passagem de inspeções somente leitura com journal pendente. Nenhum endpoint real é reiniciado nesta entrega.

O resultado é um incremento de backend/agente pronto para revisão, não autorização de operação. A validação visual do diálogo de notificação e da experiência desktop/mobile requer homologação humana em ambiente de teste. A disponibilidade de telemetria de sessões depende da execução do agente em contexto com acesso às sessões WTS. Flags continuam desabilitadas e a allowlist permanece vazia por padrão.
