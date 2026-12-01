# RC49-04A — Biblioteca de ações nativas

## Escopo entregue

O backend mantém um catálogo fechado e versionado em `agents/native_actions.py`. O catálogo descreve identificador/versão, parâmetros, capabilities, permissões, modo, risco, confirmação, timeout, concorrência, idempotência e evidências. A API autenticada `/api/agent/native-actions/` entrega somente ações compatíveis com o modo e as permissões do operador; a rota com UUID também apresenta disponibilidade calculada para aquele endpoint. As respostas não são armazenadas em cache.

O catálogo descreve contratos existentes; não é um executor, não aceita comandos livres e não cria scheduler ou fila. A validação autoritativa continua no endpoint de criação, no despacho e nos validadores independentes do agente.

## Ações e modos

As ações de inventário/diagnóstico `force_inventory`, `collect_disks`, `collect_security`, `collect_software`, `collect_logs`, `ping` e `windows_update_scan` usam `AgentJob` existente e podem ser usadas manualmente e na interface de automações recorrentes existente. A automação continua sujeita ao protocolo v2, identidade, permissões e política atuais. “Automation” não significa política inteligente: o modo `policy` não é publicado nem aceito.

`collect_services` é manual e depende da flag, allowlist UUID, heartbeat recente e capability paginada real (`collect_services_paged:2` ou `:3`). Ações operacionais (`query_service`, `flush_dns`, `gpupdate` e controle de serviço) usam o contrato `operational_action` existente e mantêm seus gates, escopos, permissões, confirmação e auditoria. Scripts continuam limitados ao catálogo imutável aprovado. Contratos de contas locais sem executor seguro permanecem fora do catálogo público.

Windows Update de instalação, limpeza de disco, reboot e novos tipos de ação não fazem parte desta entrega. Ações de software continuam no contrato separado de operações de software; este catálogo não duplica campanhas, pacotes ou filas.

## Formulários

`static/js/native_action_form.js` renderiza schemas fechados e versionados, incluindo texto, inteiro/número, booleano, enumeração, multiseleção, defaults, limites, validação HTML e campos condicionais. O frontend não mantém lista paralela de parâmetros. A validação do navegador melhora a experiência, mas o backend revalida cada payload. Formulários de automação e ações rápidas do endpoint compartilham o renderizador; as interfaces de API e os jobs legados permanecem compatíveis.

## Versionamento e auditoria

Os eventos de auditoria da definição e da criação do job registram o identificador e a versão efetiva; cada ocorrência agendada guarda essa versão no snapshot, e a validação do despacho rejeita versões indisponíveis ou contratos divergentes. As definições existentes conservam seu `job_type` e payload; os contratos presentes são versão 1. Uma mudança incompatível futura deve adicionar nova versão, preservar a validação das versões históricas ainda em uso e coordenar uma alteração de persistência antes de permitir que definições selecionem o novo contrato. Um job já criado nunca deve ser reinterpretado silenciosamente.

Eventos de automação e criação de job registram ação, versão e parâmetros validados. Os campos não aceitam executáveis, senhas ou conteúdo arbitrário. Resultados continuam sujeitos ao contrato atual de `AgentJob` e ACK.

## Banco e operação

Esta entrega não adiciona migration nem altera configuração operacional. Flags e permissões mantêm os valores/gates existentes. Nenhum job real, alteração de flag, deploy ou ação em endpoint foi executado.

## Validação

Os testes cobrem o catálogo fechado, validação de tipos e condições, filtro de autenticação/permissão, disponibilidade de coleta de serviços e criação/execução recorrente existente. O teste Playwright da tela de automações também exercita os tipos suportados, condicionais, fluxo real de agendamento, desktop/mobile e deep link de job. Validação adicional de ambiente depende dos resultados CI anexados à PR.
