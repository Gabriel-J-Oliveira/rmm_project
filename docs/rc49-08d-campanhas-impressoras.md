# RC49-08D — Campanhas de impressão em massa

## Escopo

Este incremento prepara campanhas específicas para aplicar um perfil de impressão aprovado a uma seleção congelada de endpoints. Ele reutiliza `AgentJob`, o executor tipado da RC49-08C, recibos, auditoria e o scheduler de manutenção existente. Não utiliza `AgentRolloutCampaign` e não cria outro executor.

O incremento não instala drivers, não altera GPO, não executa impersonação e não envia operações reais nesta etapa. A verificação posterior é somente leitura e continua limitada ao contexto de serviço/SYSTEM; `verified` não prova efetividade na sessão interativa. Estados `pending_install` e `pending_remove` permanecem pendentes e nunca contam como sucesso.

## Persistência e contratos

- `PrinterOperationCampaign` congela perfil, revisão, digest da configuração, operação, seleção/identidade dos endpoints, operador, parâmetros e intenção temporal.
- `PrinterOperationCampaignTarget` mantém o estado e a identidade UUID/machine_id de cada endpoint.
- `PrinterOperationCampaignAttempt` preserva request ID, job, ordinal, dispatch, recibos, resultado e prova de retry.
- `PrinterOperationCampaignSchedulerState` fornece o lock compartilhado de admissão usado também pelas operações individuais 08C.

A migration `0074_rc49_printer_operation_campaigns` está reservada para a RC49-08D e depende de `0073_rc49_printer_profiles`. Ela não foi aplicada operacionalmente.

O pré-check e a confirmação explícita usam um digest de prévia assinado pelo servidor. O request ID fica vinculado ao digest da intenção, portanto replay com horário, fuso ou concorrência diferentes é rejeitado. O scheduler revalida autorização, perfil aprovado, identidade, capability, flags, allowlist, conectividade e conflitos antes da materialização e novamente no pull.

## Política operacional

Configurações em `config/settings.py`:

| Configuração | Padrão | Efeito |
|---|---:|---|
| `NIGHTOWL_PRINTER_CAMPAIGNS_ENABLED` | `False` | Mantém o recurso indisponível por padrão. |
| `NIGHTOWL_PRINTER_CAMPAIGNS_DISPATCH_ENABLED` | `False` | Bloqueia despacho de jobs. |
| `NIGHTOWL_PRINTER_CAMPAIGNS_DRY_RUN` | `True` | O scheduler relata candidatos sem escrever nem criar jobs. |
| `NIGHTOWL_PRINTER_CAMPAIGNS_GLOBAL_CONCURRENCY` | `25` | Teto compartilhado para operações individuais e campanhas. |
| `NIGHTOWL_PRINTER_CAMPAIGNS_DEFAULT_CONCURRENCY` | `5` | Concorrência padrão por campanha; o piloto pode usar `1`. |
| `NIGHTOWL_PRINTER_CAMPAIGNS_ADMISSION_PER_ROUND` | `25` | Limite por execução do scheduler. |
| `NIGHTOWL_PRINTER_CAMPAIGNS_OFFLINE_DAYS` | `7` | Prazo de espera por endpoints offline. |
| `NIGHTOWL_PRINTER_CAMPAIGNS_MAX_ADDITIONAL_RETRIES` | `3` | Tentativas adicionais, limitadas à prova de job expirado antes do despacho e sem recibo. |
| `NIGHTOWL_PRINTER_CAMPAIGNS_RETRY_DELAYS_SECONDS` | `900, 3600, 14400` | Backoff de 15 minutos, 1 hora e 4 horas. |
| `NIGHTOWL_PRINTER_CAMPAIGNS_TIMEZONE` | `America/Sao_Paulo` | Interpretação dos horários locais agendados; instantes persistidos em UTC. |

O limite global é serializado com o pull dos jobs de impressora. Endpoints offline não recebem job nem ocupam slot. Jobs individuais ativos e operações de impressora sem reconciliação bloqueiam a mesma identidade de endpoint.

Só é permitido retry automático quando o job anterior expirou sem dispatch, sem início e sem recibos; a prova é revalidada até o novo dispatch. Timeout, ACK perdido, receipt conflitante, processo iniciado ou outro resultado ambíguo exigem intervenção/reconciliação, nunca repetição cega. Jobs já enviados continuam acompanhados após pause/cancel. Cancelamento não afirma que uma mutação já iniciada foi interrompida.

## Integração

O comando `process_printer_operation_campaigns` é chamado pelo runner de manutenção existente. Não foi criado serviço, timer ou scheduler paralelo. A prévia não materializa jobs. Flags permanecem desabilitadas por padrão e a coleta/inventário do agente não é ampliada.

## Validação automatizada

Cobertura incluída para prévia de 1.000 endpoints sintéticos, allowlist revogada, identidade duplicada, endpoint offline, agendamento futuro, dry-run sem escrita, idempotência, replay com intenção divergente, pausa antes do pull, cancelamento de job ainda queued, acompanhamento de job enviado, retry seguro e verificação de estados pendentes. O gate Windows executa a validação de layout/responsividade via navegador real e captura screenshots desktop e mobile.

Validação comparativa local:

- Foco 08D após a correção PostgreSQL: `agents.test_printer_campaigns`: **16 passaram, 2 skips** em SQLite; os skips são testes que exigem `select_for_update` real.
- Antes da correção do lock, `agents.test_printer_campaigns` + `dashboard.test_software_center`: **27 passaram, 2 skips**; `agents.test_printer_operations` + `agents.test_printer_campaigns`: **31 passaram, 3 skips**.
- Chrome E2E desktop/mobile passou, confirmando prévia, confirmação, ausência de despacho sob configuração padrão e ausência de overflow móvel.
- `manage.py check`, `makemigrations --check --dry-run`, `git diff --check`, `node --check` e contrato estático JS passaram.
- Main limpa `eb95892`: **1.697 testes, 4 failures, 4 errors, 73 skips**.
- Branch 08D antes do ajuste PostgreSQL: **1.712 testes, 3 failures, 4 errors, 73 skips** (inclui 15 testes do incremento).

As quatro ocorrências de erro coincidem nas duas bases: `test_windows_update_policy_failure_is_terminal_and_timeout_requires_reconciliation` (job ausente), `test_only_safe_frames_are_consumed_and_actual_exit_preserved` (helper chamado sem `endpoint_ip` e `expected_computer`) e os dois testes de `SecurityPreflightCommandTests` nos quais `git init` falha dentro de diretórios temporários. São fora do escopo da 08D e estão reproduzidas na main.

Falhas pré-existentes observadas em ambas as suítes amplas: `test_jobs_and_installation_render_batch_ui_without_dispatch` e `test_global_single_active_job_and_stale_reconciliation`. As outras falhas variaram com a composição/ordem da suíte: na main falharam `test_unreconciled_windows_update_blocks_a_later_policy_occurrence` e `test_stale_install_outcome_blocks_reinstallation`; na branch falhou `test_v3_is_selected_only_for_advertised_capability_and_keeps_actual_cursor_count`. Os três casos variáveis passaram em execução isolada na outra base; portanto são classificados como dependentes do contexto da suíte, não como regressões demonstradas da 08D.

O workflow remoto executou os testes PostgreSQL e Windows. O primeiro attempt identificou um defeito concreto da 08D em `queue_campaign_verification`: `select_for_update()` incluía a relação opcional `endpoint`, e PostgreSQL rejeitou o lock no lado nullable do outer join. O alvo agora é bloqueado com `of=('self',)` e o endpoint continua sendo bloqueado explicitamente pela consulta seguinte. Foi adicionada regressão `test_manual_verification_locks_nullable_target_without_locking_outer_join`, condicionada a backend com `select_for_update`. A revalidação remota desse ajuste está pendente no novo HEAD.

O primeiro attempt remoto aprovou os gates SQLite, concorrência/idempotência PostgreSQL, contratos/deployment Windows e comparação isolada Chrome. O Windows .NET e terminal E2E também passou. Apenas o workflow `Identity regression (postgresql)` ficou vermelho pelo erro de lock acima. Esta estação não possui PostgreSQL/Docker, então a regressão específica depende do runner PostgreSQL.

A branch `codex/rc49-08d-printer-campaigns` está publicada na PR #100, em draft. O commit original `9544cada8dae2a099e4300d699f8537c22d3b290` permanece como ancestral direto; os ajustes são commits adicionais sem reescrita de histórico.

## Operação e limitações

- Nenhuma campanha operacional foi criada ou executada fora do banco temporário dos testes.
- Não há publicação, ativação de flag, migration operacional, distribuição de agente ou alteração em endpoints reais.
- O executor 08C tem limitações já documentadas: instalação por SYSTEM não comprova visibilidade na sessão do usuário; drivers continuam preinstalados ou gerenciados pelo servidor; nenhuma porta/driver compartilhado é removido.
- O diff funcional permanece na PR #100, em draft, para revisão; a PR #86 permanece intacta.
