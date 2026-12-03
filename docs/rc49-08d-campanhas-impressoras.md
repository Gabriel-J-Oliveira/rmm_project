# RC49-08D — Campanhas de impressão em massa

## Escopo

Este incremento prepara campanhas específicas para aplicar um perfil de impressão aprovado a uma seleção congelada de endpoints. Ele reutiliza `AgentJob`, o executor tipado da RC49-08C, recibos, auditoria e o scheduler de manutenção existente. Não utiliza `AgentRolloutCampaign` e não cria outro executor.

O incremento não instala drivers, não altera GPO, não executa impersonação e não envia operações reais nesta etapa. A verificação posterior é somente leitura e continua limitada ao contexto de serviço/SYSTEM; `verified` não prova efetividade na sessão interativa. Estados `pending_install` e `pending_remove` permanecem pendentes e nunca contam como sucesso.

## Persistência e contratos

- `PrinterOperationCampaign` congela perfil, revisão, digest da configuração, operação, seleção/identidade dos endpoints, operador, parâmetros e intenção temporal.
- `PrinterOperationCampaignTarget` mantém o estado e a identidade UUID/machine_id de cada endpoint.
- `PrinterOperationCampaignAttempt` preserva request ID, job, ordinal, dispatch, recibos, resultado e prova de retry.
- `PrinterOperationCampaignSchedulerState` fornece o lock compartilhado de admissão usado também pelas operações individuais 08C.

A migration local `0074_rc49_printer_operation_campaigns` depende de `0073_rc49_printer_profiles`. A numeração e a dependência final precisam ser confirmadas com o responsável pela RC49-07B antes de publicar a branch; esta migration não foi aplicada operacionalmente.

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

Execução local mais recente:

- `agents.test_printer_campaigns` e `dashboard.test_software_center`: **27 passaram, 2 skips** (concorrência `select_for_update` não disponível em SQLite).
- `agents.test_printer_operations` e `agents.test_printer_campaigns`: **31 passaram, 3 skips** (testes condicionados a PostgreSQL).
- Chrome E2E desktop/mobile: passou; confirmou prévia, confirmação explícita, criação sem despacho (dispatch desligado), detalhe paginado e ausência de overflow móvel.
- `manage.py check`, `makemigrations --check --dry-run`, `git diff --check`, `node --check` e contrato estático JS: passaram.

Os testes concorrentes de PostgreSQL são gate de CI e ainda precisam ser executados no runner PostgreSQL antes da integração. A sincronização do navegador no runner Windows também depende dos gates remotos; o teste local usa Chrome instalado apenas como teste.

Na regressão local ampla (`manage.py test agents dashboard config --exclude-tag windows_e2e`), executaram-se 1.712 testes, com 73 skips, 4 falhas e 4 erros. Os casos identificados são anteriores e fora dos arquivos/fluxos desta entrega: `agents.test_execution_policies.ExecutionPolicyTests.test_windows_update_policy_failure_is_terminal_and_timeout_requires_reconciliation` (job ausente), `dashboard.test_remote_install_diagnostics.InstallDiagnosticTests.test_only_safe_frames_are_consumed_and_actual_exit_preserved` (chamada de helper sem os novos argumentos obrigatórios) e `dashboard.test_remote_install.RemoteInstallJobTests.test_global_single_active_job_and_stale_reconciliation` (job ficou `QUEUED`). A suíte focada 08C/08D passa. Como o resumo amplo registrou ainda resultados além desses casos e o terminal truncou parte dos diagnósticos, a validação CI remota continua necessária para classificar o conjunto completo.

Este ambiente local não tem serviço PostgreSQL nem Docker; a concorrência PostgreSQL real não foi executada localmente. A branch ainda não foi publicada: a confirmação de numeração da migration 0074 foi solicitada na conversa da PR #86 e os gates GitHub ainda não foram disparados.

## Operação e limitações

- Nenhuma campanha operacional foi criada ou executada fora do banco temporário dos testes.
- Não há publicação, ativação de flag, migration operacional, distribuição de agente ou alteração em endpoints reais.
- O executor 08C tem limitações já documentadas: instalação por SYSTEM não comprova visibilidade na sessão do usuário; drivers continuam preinstalados ou gerenciados pelo servidor; nenhuma porta/driver compartilhado é removido.
- Antes de publicar, coordenar a folha de migration com Codex 1. O merge da PR #86 permanece fora de escopo e intacto.
