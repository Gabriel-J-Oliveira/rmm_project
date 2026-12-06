# RC49 — Auditoria transversal pré-publicação

**Versão:** 1.0

**Data da auditoria:** 2026-12-04 (America/Sao_Paulo)

**Base auditada:** `main` em `b30f178429f53be980089b2418e0895d5714b731` (merge da PR #102 / RC49-04F)
**Natureza:** revisão somente leitura do código, testes sintéticos locais e documentação. Nenhum código funcional, flag, banco operacional, agente ou endpoint foi alterado.

## 1. Conclusão executiva

**NO-GO para declarar a RC49 pronta para publicação geral neste momento.** Não foi confirmado um defeito crítico de segurança que, sozinho, exija alterar o código funcional nesta auditoria. Há, porém, três bloqueios objetivos de prontidão: (1) o comando que cria ocorrências de Políticas Inteligentes não consta no registro do invocador recorrente `run_maintenance_tasks`, apesar de a documentação da 08E afirmar que a manutenção recorrente chama o processador; (2) dois testes da suíte transversal falham na `main` limpa; e (3) o SHA consolidado da `main` não tem checks/status associados no GitHub.

Também faltam evidências externas ao repositório: estado real das migrations no banco de produção, variáveis efetivamente carregadas pelos processos, presença e frequência dos invocadores, dimensões/crescimento do banco, e homologação Windows/PostgreSQL representativa. Essas lacunas não podem ser preenchidas por leitura de defaults ou testes SQLite.

O NO-GO é para **congelamento/publicação como RC49 pronta**. O código integrado e os testes sintéticos não habilitam funcionalidades: os defaults operacionais permanecem fail-closed. A publicação só deve avançar depois dos bloqueios e critérios de GO da seção 11.

### Acompanhamento após a base auditada

Esta auditoria registra o estado da main `b30f178...` como fotografia histórica.
Depois da integração da PR #104, a main avançou para `17773a3...` e recebeu a
biblioteca de scripts aprovada (migration 0078, dependente de 0077). A PR #105
adiciona um invocador systemd dedicado, ainda desabilitado até instalação e
ativação autorizadas, e cobre a integração do scheduler com `run_approved_script`.
Ela também corrige os dois testes Windows Update: o fixture produzia heartbeats
com `received_at` empatado e capabilities divergentes, e a ordenação agora usa
`created_at`/PK como desempate. As conclusões A-01/A-02 descrevem corretamente a
base original; a confirmação final destas correções depende do CI consolidado da
PR #105 sobre a main que contém 0078. Os dados operacionais de A-03, limites e
retenção de A-05/A-06 e intermitências históricas de A-08 continuam pendentes de
medição ou homologação fora deste repositório.

## 2. Escopo e método

Incluído:

- Interoperabilidade entre software/atualização do agente, Windows Update, limpeza de disco, reinicialização, impressão, Políticas Inteligentes e escopos AD.
- Revisão estática de autorização, identidade, capabilities, flags, allowlists, conflitos, locks, retries, auditoria e validação de artefatos.
- Consulta ao SHA remoto da `main`, checks/status do commit e grafo de migrations.
- `manage.py check`, `makemigrations --check --dry-run`, `git diff --check` e testes Django com dados sintéticos em banco de teste SQLite.
- Escala sintética de 100, 500 e 1.000 endpoints para o resolvedor AD; testes existentes de campanhas com 1.000 alvos.

Fora do escopo: acesso a produção, consulta ou exportação de credenciais, inspeção do `.env` operacional, aplicação de migrations, publicação/assinatura de agente, serviços Windows reais, LDAP/AD real, jobs reais e alterações no trabalho paralelo do Codex 1. O checkout da `main` já contém `agents/script_library.py`, o catálogo aprovado e o executor Windows correspondente; esta auditoria só registra a flag/default e sua presença, sem revisar em profundidade nem alterar o módulo. A PR #86 não foi alterada.

Não foi executada consulta PostgreSQL real nesta estação. Os testes sob `config.settings_test` usam SQLite; os testes que exigem recursos PostgreSQL foram ignorados pelo guard do backend. Portanto, a evidência sintética não substitui a concorrência PostgreSQL do CI nem a homologação operacional.

## 3. Matriz de interoperabilidade

| Área | Controles encontrados na `main` | Compatibilidade / risco residual |
| --- | --- | --- |
| Distribuição MSI/EXE | Operações v2 usam `AgentJob`, snapshot do pacote/perfil/hash/revisão, identidade do endpoint, autorização e capability específica. A flag `NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED` tem default `False`; campanhas têm gates próprios e dry-run default `True`. O protocolo legado `install_software` v1 continua em caminho separado. | Agentes antigos sem capability não devem receber operação v2. Não tratar código presente no agente como prova de capability anunciada. É necessário validar heartbeat recente e versão/configuração efetiva do agente antes do piloto. |
| Atualização do agente | `update_agent` continua no fluxo de job/updater próprio. O agente reinicia por helper e conclui o resultado pelo serviço reiniciado. Guardas de mutação incluem atualização e instalação de software. | Distribuição do agente e instalação de pacotes são contratos distintos. Não habilitar ambos no mesmo piloto sem limites e estado por endpoint claros. Nenhuma atualização foi executada nesta auditoria. |
| Windows Update | Instalação é opt-in e UUID-scoped; capacidades e estado do job são revalidados. Jobs não reconciliados/ambíguos bloqueiam mutações subsequentes. | Resultados incertos demandam recibo/evidência. Testes de política de WU abaixo falham na suíte transversal; investigar/corrigir os testes ou a causa antes de usar a suíte como gate confiável. |
| Limpeza de disco | Flag e allowlist próprias; jobs de limpeza pendentes/ambíguos e recibos conflitantes bloqueiam nova mutação. | Não é seguro converter timeout ou resultado incerto em sucesso. Validação real de categorias/efeitos exige VM descartável autorizada, fora desta auditoria. |
| Reinicializações | Flag e allowlist próprias, concorrência limitada a 1–5; intenção, janela, recibos e reconciliação persistidos. Helpers do agente tratam reboot como fluxo explícito; códigos de operação MSI podem sinalizar reboot pendente sem reinício automático. | O scheduler que avança políticas/intents depende do invocador separado `process_job_automations`. Não inferir que o timer de manutenção comum avança essa fila. |
| Impressoras | Inventário, operação individual e campanha têm flags/capabilities/RBAC próprios; operação usa identidade por UUID/Machine ID, evidência tipada e reconciliação. `pending_logon` não significa efetividade em sessão interativa. A 08E integra políticas com campanhas 08D e perfil/revisão congelados. | Há limites globais por subsistema, não um único orçamento comprovado para todas as mutações da frota. A 08E depende de o processador de políticas executar para criar ocorrência/campanha, além do processador recorrente de campanhas. |
| Políticas Inteligentes | Reutilizam `AutomationDefinition`, `AutomationOccurrence`, `AgentJob`, scheduler e idempotência. Pausa/revogação/revisão e condição são revalidadas antes do despacho. | A execução recorrente não está registrada no `TASKS` do invocador de manutenção. Sem chamada externa explícita, políticas e sincronização AD podem ficar paradas mesmo com flags corretas. |
| Escopos dinâmicos AD | 04F usa snapshot completo/recente, GUID+SID e binding auditado com UUID+Machine ID. Falha, snapshot vencido/incompleto, identidade alterada e endpoint inelegível falham fechados. Limites configuráveis/validados e sem autorização por hostname isolado. | A sincronização depende de configuração LDAP/AD efetiva e de execução do scheduler. Não foi consultado domínio real nem verificado se os bindings atuais estão corretos. |

### Intertravamento entre operações

Os caminhos de materialização e despacho encontrados incluem `select_for_update` do endpoint/job/alvo, leitura de jobs ativos e verificações de resultados incertos. O contrato de software rejeita outros jobs ativos; campanhas de impressora verificam jobs ativos e operações de impressora não reconciliadas; WU, limpeza e reinicialização mantêm verificadores próprios de resultados incertos; o guard de reinicialização verifica WU, limpeza, impressão, campanhas de software e outros jobs ativos. As políticas 08E também verificam intenção de reinicialização ativa e revalidam escopo/capability.

Esses controles reduzem duplicidade por endpoint, mas são distribuídos por módulos. Os schedulers de software e impressão têm estados/locks de frota separados. Os defaults permitem até 25 operações/campanha globais em cada subsistema; o código não demonstra um semáforo global único compartilhado por todas as famílias. **Achado arquitetural confirmado; sobrecarga real é condicional** (ver A-05). Não foi reproduzida uma corrida cross-module; falta teste concorrente PostgreSQL que tente admitir operações distintas simultaneamente para o mesmo endpoint e medir o limite agregado da frota.

## 4. Achados classificados

Nenhum achado crítico foi comprovado nesta revisão. Achados confirmados são separados de riscos que ainda exigem reprodução ou medição.

### A-01 — Alto: invocador de Políticas Inteligentes não está no fluxo recorrente versionado

**Status:** defeito de integração operacional comprovado no código/documentação; presença de um cron/timer externo equivalente não foi confirmada.

**Evidência:** `agents/management/commands/process_job_automations.py` é o comando que chama `scheduler_round()`. Esse round executa automações/políticas, sincronização AD quando devida e reconciliações associadas. A lista `TASKS` em `agents/management/commands/run_maintenance_tasks.py` inclui avaliação de software, reconciliação de publishers e processamento recorrente de campanhas de software/impressoras, mas não inclui `process_job_automations`. Em contraste, `docs/rc49-08e-politicas-impressao.md` afirma que “a manutenção recorrente já existente chama esse processador”.

**Impacto:** se o ambiente apenas invocar `run_maintenance_tasks` (como no histórico operacional previamente fornecido, ainda não revalidado), campanhas 08E podem não receber ocorrências de políticas, a sincronização periódica de escopos AD não avançará pelo runner, e políticas de restart/automação podem não progredir. Os processadores de campanhas não substituem a criação da ocorrência pelo scheduler de políticas.

**Localização:** `agents/management/commands/run_maintenance_tasks.py:12-52`; `agents/management/commands/process_job_automations.py:1-18`; `agents/automation.py:708-760`; `docs/rc49-08e-politicas-impressao.md`.

**Correção proposta:** antes do piloto, identificar o invocador real em `systemd timer/service`, cron ou plataforma equivalente e confirmar comando, frequência, usuário, environment, logs e health. Se o contrato esperado for que `run_maintenance_tasks` seja o invocador único, decidir e testar uma integração explicitamente opt-in, sem executar trabalho automático por padrão. Corrigir a documentação para descrever a topologia comprovada. Nesta auditoria não foi criado timer nem alterado código.

### A-02 — Alto para prontidão de validação: dois testes da política de Windows Update falham na `main` limpa

**Status:** falha reproduzida no SHA atual; não foi atribuída a mudança recente da RC49 nem a defeito runtime comprovado.

**Evidência:** execução sintética transversal de 342 testes SQLite (`agents.test_automation`, `agents.test_execution_policies`, `agents.test_ad_policy_scopes`, `agents.test_software_publisher_policy`, `agents.test_windows_update`, `agents.test_disk_cleanup`, `agents.test_restart_management`, `agents.test_printer_operations`, `agents.test_printer_campaigns`, `agents.test_printer_policy_campaigns`, `agents.test_fleet_policy`, `agents.test_rollout_campaigns`, `dashboard.test_software_package_api`) terminou com 2 errors e 22 skips. Os erros são `test_windows_update_policy_materializes_operational_job_and_reconciles_local_condition` e `test_windows_update_policy_failure_is_terminal_and_timeout_requires_reconciliation`, em `agents/test_execution_policies.py:57-124`: cada teste tenta obter `AgentJob` com `result['job_id']`, mas esse registro não existe (`AgentJob.DoesNotExist`).

**Impacto:** a suíte ampla não é um sinal verde reproduzível; o erro aparenta estar na expectativa/fixture da política, mas não foi diagnosticado além da exceção e não se deve relaxar a asserção nem inferir que o runtime está correto.

**Correção proposta:** corrigir a fixture/teste ou o caminho de materialização somente após rastrear a condição e demonstrar o contrato esperado; executar os testes no SQLite e PostgreSQL e manter o caso de reconciliação como regressão.

### A-03 — Alto para prontidão: estado operacional e configuração efetiva não comprovados

**Status:** limitação de evidência, não defeito de código.

**Evidência:** o endpoint de auditoria foi somente leitura no repositório e nos testes isolados. Não foram consultados processos reais, banco de produção, configuração carregada por cada serviço, allowlists em uso, heartbeat/capabilities, tamanho das tabelas ou timers correntes. O código define defaults, mas `settings.py` não prova valores do ambiente.

**Impacto:** não é possível afirmar quais migrations estão aplicadas, se as flags estão realmente desligadas em todos os processos, se o invocador está instalado ou se existe espaço/folga para a carga. Informações operacionais fornecidas em turnos anteriores (Debian/PostgreSQL/timer de cinco minutos) são tratadas como contexto histórico, não revalidadas nesta auditoria.

**Próxima evidência:** coleta autorizada, sanitizada e somente leitura pelo responsável operacional, comparando `django_migrations` com folhas do código, environment de HTTP/ASGI/maintenance, timers/cron, heartbeats/capabilities e métricas do PostgreSQL. Não exportar secrets, `nginx -T` bruto ou dumps.

### A-04 — Médio: commit consolidado da `main` sem checks associados

**Status:** observação confirmada na consulta GitHub em 2026-12-04.

**Evidência:** o `main` remoto aponta para `b30f178429f53be980089b2418e0895d5714b731`; o endpoint de check-runs retornou `total_count=0`, o combined status retornou `total_count=0`/`statuses=[]`, e a busca de workflow runs do evento `push` para esse SHA não retornou runs.

**Impacto:** não há evidência de que todos os gates tenham rodado contra o merge commit consolidado. Checks em PRs anteriores não provam que a combinação final foi testada no SHA `b30f178`.

**Correção proposta:** disparar o mecanismo de validação existente para o SHA congelado, sem mudar workflows para ocultar falhas; guardar os resultados de cada gate no handoff de publicação.

### A-05 — Médio: limites globais de software e impressão são independentes

**Status:** arquitetura configurada por subsistema confirmada; impacto sobre capacidade depende da medição operacional.

**Evidência:** `NIGHTOWL_SOFTWARE_DEPLOYMENT_GLOBAL_CONCURRENCY` default `25` e `NIGHTOWL_PRINTER_CAMPAIGNS_GLOBAL_CONCURRENCY` default `25`. Software usa `SoftwareDeploymentSchedulerState`/`_lock_global_software_operation_capacity`; impressão usa `PrinterOperationCampaignSchedulerState`/`lock_printer_scheduler_state`. Não são o mesmo lock global.

**Impacto:** em uma hipótese de ambos os fluxos habilitados e admitindo trabalho ao mesmo tempo, a capacidade somada pode superar 25 (até 25 por família antes de limites individuais e conflitos por endpoint). Isso pode pressionar rede, disco, serviço Windows ou workers, mesmo sem duplicidade por endpoint.

**Correção proposta:** medir carga e decidir explicitamente se 25 é limite por família ou para toda mutação de frota. Se o objetivo for teto conjunto, desenhar um orçamento/lease comum em incremento próprio com testes PostgreSQL; não reaproveitar flags de outro módulo como substituto.

### A-06 — Médio: retenção de histórico operacional e crescimento não medidos

**Status:** ausência de tarefa de retenção geral comprovada no registry; volume e taxa de crescimento são desconhecidos.

**Evidência:** `run_maintenance_tasks.TASKS` não contém expurgo de `AgentJob`, recibos/progressões, `AuditEvent`, tentativas, ocorrências, campanhas, `MaintenanceRun` ou `MaintenanceTaskResult`. Os dados históricos têm índices por endpoint/status/data e alguns são intencionalmente imutáveis/auditáveis. Há retenção específica de amostras de telemetria (1 minuto 7 dias, 5 minutos 30 dias, 1 hora 90 dias) em `config/settings.py:472-476`; a compactação tem limite e só grava com `--apply` em `agents/management/commands/compact_telemetry.py` e não está na lista recorrente.

**Impacto:** tabelas append-only e payloads JSON de jobs/auditoria podem crescer sem limite demonstrado. Isso pode aumentar armazenamento, índices, vacuum e custo de queries. Apagar histórico sem política de compliance e integridade seria inadequado.

**Correção proposta:** medir bytes/linhas/índices por tabela, taxa diária e payload médio em staging/produção por consulta read-only. Definir retenção, arquivamento/particionamento e proteção de referências; não excluir auditoria ou recibos nesta etapa.

### A-07 — Médio: não foi executada validação PostgreSQL local

**Status:** limitação de ambiente confirmada.

**Evidência:** os testes locais foram executados com `config.settings_test`, que usa SQLite. A suíte transversal marcou 22 cenários como skipped quando exigiam recursos PostgreSQL. CI associado ao SHA consolidado está ausente (A-04).

**Impacto:** concorrência em `select_for_update`, advisory locks, `skip_locked`, deadlocks, índices/constraints e idempotência sob workers simultâneos ainda não têm evidência consolidada neste SHA.

**Correção proposta:** executar os gates PostgreSQL já existentes em banco descartável/CI no SHA candidato, incluindo simultaneidade entre schedulers de software, impressora, WU, limpeza, restart e pull para o mesmo endpoint; coletar duração e queries sem usar dados de produção.

### A-08 — Baixo, risco histórico: intermitências Chrome/CDP e Repair Runner sem causa raiz

**Status:** histórico documentado; não reproduzido nesta auditoria.

**Evidência:** `docs/deploy-RC48.md`, `docs/rc49-03c-b2-msi-executor.md`, `docs/rc49-02-noc-operacional.md` e handoffs RC49 registram ocorrências Chrome/CDP/terminal e Repair Runner. Runs posteriores passaram, mas os próprios registros dizem que não provam resolução. Nesta auditoria não foram executados os E2Es Windows nem o Repair Runner.

**Impacto:** flakiness pode mascarar estabilidade do gate; não há evidência para imputar uma causa ou defeito funcional atual.

**Tratamento:** manter registro; se a falha ocorrer no SHA candidato, capturar fase/ambiente/processos e evidência sanitizada. Não pular testes nem aumentar timeouts sem medição causal.

## 5. Performance e carga sintética

Todos os ensaios abaixo usaram dados de teste sintéticos em SQLite local. Não representam latência de PostgreSQL de produção ou I/O Windows.

| Caminho / tamanho | Evidência observada | Interpretação |
| --- | --- | --- |
| Resolver escopo AD — 100 endpoints | 7 queries; 0,032 s | Sem crescimento de query por endpoint no cenário testado. |
| Resolver escopo AD — 500 endpoints | 7 queries; 0,094 s | Mesmo número de queries; tempo cresce com payload/serialização. |
| Resolver escopo AD — 1.000 endpoints | 7 queries; 0,188 s | Teste adicional 04F usa 1.001 alvos e limite de 12 queries/20 s; este ensaio parametrizado confirmou 1.000 membros dentro do escopo com 7 queries. |
| Prévia campanha de impressoras — 1.000 endpoints | teste passou; afirma exatamente 8 queries, zero jobs e menos de 10 s | Alvos eram offline sintéticos; valida prévia/bounded queries, não despacho nem mutações. Teste `agents.test_printer_campaigns.PrinterCampaignScaleTests.test_preview_1000_synthetic_endpoints_is_bounded_and_offline_targets_have_no_jobs`. |
| Admissão de campanha de software — 1.000 alvos | teste passou em 4,105 s no runner local; o teste usa rodadas limitadas, concorrência global 25 e apenas 3 endpoints online no fixture | Evidência de bounded admission; não é throughput de instalação nem teste de 1.000 endpoints online. Teste `dashboard.test_software_package_api.SoftwarePackageApiTests.test_campaign_admission_processes_1000_synthetic_targets_across_bounded_rounds`. |

O tempo de 0,032/0,094/0,188 s é tempo de uma resolução no banco SQLite de teste, medido localmente, não SLO. A massa sintética de campanha também não mede download, assinatura, disk I/O, Windows installer, fila real ou tráfego. Não extrapolar linearmente para 500/1.000 endpoint reais sem medir consultas e bytes no PostgreSQL.

### Consultas, índices e retenção

Há índices compostos/únicos para alvos de campanhas por campanha/estado/tempo e por endpoint/estado; jobs por endpoint/status/tempo, status/tempo e tipo/tempo; recibos por endpoint/job/tempo; tentativas por alvo/ordinal e restrições únicas para requests/ocorrências. O grafo atual declara uma única folha de `agents` em 0077 e `makemigrations --check` não detectou alterações pendentes no estado dos modelos.

Não foram obtidos `EXPLAIN (ANALYZE, BUFFERS)`, estatísticas de cardinalidade, bloat, tamanho de índices ou taxa de escrita reais. São necessárias medições read-only no banco representativo antes de afirmar capacidade para 100/500/1.000 endpoints. Não foram alterados períodos de retenção.

## 6. Segurança e governança

### Defaults observados no código (não são valores efetivos dos processos)

- `NIGHTOWL_JOB_AUTOMATIONS_ENABLED=False`; sincronização e ações automáticas não começam só porque o código foi integrado.
- Software: operação e campanhas desligadas; campanhas dry-run `True`; publisher sync desligado.
- Impressoras: inventário, operações, campanhas e campanhas por política desligados; allowlist UUID vazia; campanhas dry-run `True`.
- Windows Update, limpeza de disco e reinicialização desligados; allowlists UUID vazias.
- Serviços Windows desligados e allowlist vazia.
- Descoberta AD de computadores desligada por padrão; escopo AD requer configuração segura, snapshot completo e recente e bindings auditados.
- Rollout automático e scripts aprovados desligados por padrão. O módulo de scripts aprovado existente na `main` usa `NIGHTOWL_APPROVED_SCRIPTS_ENABLED=False`; alterações adicionais em desenvolvimento pelo Codex 1 não foram incorporadas ou examinadas. Capacidades do agente dependem de implementação e configuração local; capability só deve ser considerada presente quando heartbeat recente a anunciar.

**Não ligar flags em bloco.** Operações possuem gates cumulativos: flag funcional, gate de despacho, RBAC, allowlist/escopo, endpoint ativo e identidade sem ambiguidade, capability recente, aprovação/hash do pacote/perfil/publisher, ausência de conflito e evidência/reconciliação válida. Um `True` em uma flag não equivale a autorização completa.

### Configurações a conferir por processo no ambiente real

| Área | Nomes de configuração relevantes no código |
| --- | --- |
| Políticas/scheduler | `NIGHTOWL_JOB_AUTOMATIONS_ENABLED`, `NIGHTOWL_PERSISTED_TELEMETRY_ANALYSIS_SCHEDULER_ENABLED`, `NIGHTOWL_PERSISTED_TELEMETRY_ANALYSIS_SCHEDULER_DRY_RUN` |
| Software | `NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED`, `NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED`, `NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED`, `NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN`, `NIGHTOWL_SOFTWARE_DEPLOYMENT_GLOBAL_CONCURRENCY`, `NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED`, `NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SIGNING_KEY_ID`, `NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM` (segredo; não ler/registrar valor) |
| Impressoras | `NIGHTOWL_PRINTER_INVENTORY_ENABLED`, `NIGHTOWL_PRINTER_OPERATIONS_ENABLED`, `NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS`, `NIGHTOWL_PRINTER_CAMPAIGNS_ENABLED`, `NIGHTOWL_PRINTER_CAMPAIGNS_DISPATCH_ENABLED`, `NIGHTOWL_PRINTER_CAMPAIGNS_DRY_RUN`, `NIGHTOWL_PRINTER_POLICY_CAMPAIGNS_ENABLED`, `NIGHTOWL_PRINTER_CAMPAIGNS_GLOBAL_CONCURRENCY` |
| Windows Update / limpeza / restart | `NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED`, `NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS`, `NIGHTOWL_DISK_CLEANUP_ENABLED`, `NIGHTOWL_DISK_CLEANUP_ALLOWED_ENDPOINT_IDS`, `NIGHTOWL_WINDOWS_RESTART_ENABLED`, `NIGHTOWL_WINDOWS_RESTART_ALLOWED_ENDPOINT_IDS`, `NIGHTOWL_WINDOWS_RESTART_CONCURRENCY` |
| AD / scripts / serviços | `AD_COMPUTER_DISCOVERY_ENABLED`, `AD_COMPUTER_SCOPE_SYNC_INTERVAL_MINUTES`, `AD_COMPUTER_SCOPE_MAX_AGE_MINUTES`, `NIGHTOWL_APPROVED_SCRIPTS_ENABLED`, `NIGHTOWL_SERVICE_COLLECTION_ENABLED`, `NIGHTOWL_SERVICE_COLLECTION_ALLOWED_ENDPOINT_IDS` |
| Dados/armazenamento | `NIGHTOWL_SOFTWARE_PACKAGE_STORAGE_ROOT`, `NIGHTOWL_SOFTWARE_PACKAGE_MAX_UPLOAD_BYTES`, `NIGHTOWL_TELEMETRY_RETENTION_1M_DAYS`, `NIGHTOWL_TELEMETRY_RETENTION_5M_DAYS`, `NIGHTOWL_TELEMETRY_RETENTION_1H_DAYS`; alinhar o limite de upload com Nginx e volume privado |
| Terminal já homologado | `NIGHTOWL_TERMINAL_ENABLED`, `NIGHTOWL_TERMINAL_SINGLE_PROCESS`, `NIGHTOWL_TERMINAL_CONPTY_ENABLED`, `NIGHTOWL_TERMINAL_BROWSER_ENABLED`, `NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED` |

Essa é uma lista para inspeção sanitizada, não uma ordem para mudar valores. Deve-se confirmar a configuração carregada individualmente por HTTP, ASGI, maintenance e qualquer worker. Para variáveis que contêm chave privada, senha, token ou material SSH, registrar somente presença/validade e nunca valor.

### Identidade, artefatos e auditoria

Os fluxos examinados associam mutações a UUID e `machine_id`; o escopo AD adiciona GUID/SID e binding explícito. Os contratos MSI/EXE vinculam operação ao artefato aprovado por hash/revisão e política de publisher assinada; protocolos legados permanecem separados. Não foi identificada neste recorte uma nova autorização baseada apenas em hostname. Isso é revisão estática; não substitui testes PostgreSQL nem inspeção de configuração real.

Revogação de autorização bloqueia novo despacho pelo backend; política publisher divergente/expirada e identidade mudada falham fechadas. Operações já enviadas precisam seguir em reconciliação e não devem ser reportadas como canceladas sem confirmação. O piloto deve verificar que os processos não usam heartbeat velho ou capability de versão errada.

## 7. Migrations, dependências e compatibilidade

### Grafo versionado no código

- Última migration de `agents`: `0077_rc49_ad_computer_policy_scopes`, dependente de `0076_rc49_printer_policy_campaigns`.
- Cadeia RC49 consolidada: 0071 software campaigns → 0072 intelligent policies → 0073 printer profiles → 0074 printer campaigns → 0075 restart intents → 0076 printer policy campaigns → 0077 AD computer policy scopes.
- Outras folhas identificadas pelo loader Django: `dashboard.0006_noc_notification_preferences`, `tickets.0011_ticket_requester_ad_user`, além de folhas padrão `auth`, `admin`, `contenttypes`, `sessions` e `access_inventory`.
- `makemigrations --check --dry-run`: **No changes detected**.

Isso descreve o grafo do checkout, não o estado aplicado no servidor. A equipe de banco precisa comparar `django_migrations` e fazer a validação da cadeia antes de publicar; não executar migrations como parte desta auditoria.

### Dependências operacionais e componentes

- Django/Python e PostgreSQL; backend HTTP, processo ASGI/WebSocket do terminal, Nginx e invocadores de manutenção/scheduler.
- Agente Windows .NET e updater compatível, com as capabilities correspondentes para funções novas; agentes antigos continuam suportando caminhos legados, mas não devem receber jobs para capabilities ausentes.
- Armazenamento privado de instaladores, acesso controlado e espaço monitorado; validade/hash do pacote e política de publisher precisam ser válidos no momento de despacho/execução.
- Biblioteca de scripts aprovados já presente no SHA auditado; configuração `NIGHTOWL_APPROVED_SCRIPTS_ENABLED` é desligada por padrão. Mudanças paralelas do Codex 1 continuam isoladas desta auditoria.
- Configuração AD/LDAPS, TLS e service identity para resolução de escopo dinâmico, caso seja ativada.
- Processo de release oficial versionado em `scripts/Publish-NightOwlAgentRelease.ps1`, `.github/workflows/nightowl-agent-release.yml`, `docs/nightowl_agent_release_publishing.md` e `docs/nightowl_agent_release_ci.md`.
- Configuração de release documentada por `NIGHTOWL_RELEASE_SIGNING_KEY_PATH`/`NIGHTOWL_RELEASE_SIGNING_KEY_ID`, bundle público e trust roots, além de base URL/caminho/SSH no environment aprovado. Conferir somente existência, permissões e correspondência criptográfica; não revelar valores secretos.

Os documentos do deploy RC48 registram que a chave original `nightowl-release-2026-02` foi localizada/validada e o DryRun RC48 passou no SHA `218526a8…`. Essa evidência é histórica da RC48 e **não** valida ou assina um candidato RC49. A chave privada não foi acessada nesta auditoria. Um SHA RC49 congelado exigirá ValidateOnly e novo DryRun oficial, com testes, build, manifesto, RSA-PSS, hashes e verificação de trust. Não gerar nem copiar segredo; não executar publicação.

O código do upload privado usa teto inicial de 1 GiB (`NIGHTOWL_SOFTWARE_PACKAGE_MAX_UPLOAD_BYTES`), mas isso não comprova que Nginx, proxy, workers, diretório de staging, filesystem e volume tenham o mesmo limite/espaço/permissões. A homologação deve validar upload por streaming, substituição segura, cache/estáticos e capacidade do volume em staging sem `collectstatic --clear` ou alteração preventiva de ACL.

## 8. Preparação de publicação e ordem de ativação

### Pré-condições do backend

1. Fixar o SHA RC49 candidato e confirmar ausência de diff não revisado; CI completo no SHA, incluindo gates PostgreSQL e Windows/browser aplicáveis.
2. Conferir backup/proteção e espaço conforme procedimento operacional autorizado; verificar previamente migrations e dependências no banco de homologação representativo. Aplicação ao banco pertence a uma mudança operacional aprovada.
3. Fazer staging com PostgreSQL representativo, dados sintéticos e fixtures seguras; executar `check`, migration plan, smoke autenticado e consultas de integridade.
4. Preparar e verificar staticfiles/assets, cache/versionamento, permissões e rollback de código/estáticos sem mistura de versões. Não usar `collectstatic --dry-run` como prova de escrita.
5. Registrar versão de código separadamente nos processos HTTP/ASGI/maintenance e confirmar restart coordenado necessário; validar health autenticado, WebSocket e asset hashes.
6. Confirmar timer/cron e frequências reais por serviço. Não declarar automações ativas até verificar especificamente `process_job_automations` e os comandos de campanha.

### Ordem segura para funcionalidades opt-in

1. Publicar backend e aplicar migrations somente na janela aprovada; manter novas flags desligadas.
2. Confirmar defaults e variáveis efetivas de cada unit/processo, allowlists vazias ou explicitamente restritas e RBAC com operadores autorizados.
3. Validar leitura/inventário e health sem mutações; confirmar que recursos de runtime antigos continuam ativos.
4. Para escopos AD: validar LDAPS/TLS/configuração, sincronizar snapshot completo isoladamente, revisar bindings GUID/SID/UUID/Machine ID e confirmar idade/hash antes de políticas.
5. Para operações Windows: publicar somente agente assinado e compatível com as capabilities requeridas; confirmar heartbeat recente por endpoint. Não atualizar frota como efeito colateral do deploy do backend.
6. Habilitar um fluxo por vez com UUID piloto autorizado, prévia/dry-run, concorrência 1 quando disponível, observação de ACK/recibos/estados e critério de abortar; expandir somente após evidência mensurável.
7. Manter software, Windows Update, limpeza, impressão, restart, política e AD como gates independentes; não ligar conjuntos de flags sem plano de desativação e dono operacional.

## 9. Dívidas de testes e evidência

| Validação | Resultado nesta auditoria |
| --- | --- |
| `manage.py check --settings=config.settings_test` | PASS — sem issues. |
| `makemigrations --check --dry-run --settings=config.settings_test` | PASS — sem migrations implícitas. |
| `git diff --check` na base limpa | PASS. |
| Suíte transversal SQLite (342 testes) | **FAIL** — 2 errors WU em teste de política; 22 skips condicionados ao backend PostgreSQL. Não suprimir. |
| AD scope 100/500/1.000 sintético | PASS — 7 queries em todos; 0,032/0,094/0,188 s. |
| Prévia de campanha impressora 1.000 alvos | PASS — asserção do teste: 8 queries, sem AgentJobs para alvos offline, <10 s. |
| Admissão software 1.000 alvos | PASS — teste bounded rounds; 4,105 s no processo de teste local. |
| PostgreSQL concorrência real | NÃO EXECUTADO localmente; exige gate/serviço PostgreSQL descartável. |
| Windows .NET, updater, Terminal/ConPTY, Repair Runner e browser E2E | NÃO EXECUTADO nesta auditoria. Riscos históricos de Chrome/CDP e Repair Runner continuam sem causa raiz conforme documentação. |
| GitHub checks no SHA `b30f178…` | NENHUM associado: check-runs 0, statuses 0, workflow runs `push` 0. |

Warning de diretório estático ausente apareceu em um teste do Django test client de pacote privado; o teste passou e o diretório era temporário. Não é evidência de falha de staticfiles em produção.

## 10. Defeitos comprovados vs. hipóteses e melhorias

### Confirmados

- O comando de scheduler de Políticas Inteligentes não está listado no invocador de maintenance registrado no código, enquanto a documentação da 08E sugere que a manutenção recorrente o chama (A-01).
- Dois testes de Windows Update falham com `AgentJob.DoesNotExist` na suíte transversal executada sobre a `main` (A-02).
- O commit consolidado `b30f178…` não tem status/checks ou run de push registrados no GitHub (A-04).
- Locks/limites globais de software e impressoras são independentes por subsistema, com defaults numéricos de 25 (A-05).
- `run_maintenance_tasks` não registra expurgo geral de jobs, recibos, auditoria, campanhas e resultados de manutenção; só há rotina de compactação/retention de telemetria opt-in/manual (A-06).
- O estado aplicado de migrations, configuração de runtime e timer atual não foi consultado; portanto é desconhecido, não PASS/FAIL (A-03).

### Não comprovados; não classificar como defeito

- Uma corrida entre dois schedulers distintos admitindo ao mesmo tempo a mesma máquina: há locks de endpoint e checagens de conflitos, mas não foi reproduzida uma simultaneidade cross-feature no PostgreSQL.
- Saturação real a 100/500/1.000 endpoints: medições são SQLite sintético, sem download, Windows, rede, produção ou cardinalidades representativas.
- Intermitências do Chrome/CDP ou Repair Runner nesta `main`: não reproduzidas durante esta auditoria; documentação registra ocorrências históricas sem causa confirmada.
- Falha de autenticação, segredo exposto, publisher inválido ou divergência de capability em produção: nenhum ambiente ou segredo operacional foi acessado.

### Melhorias opcionais

- Um orçamento agregado de capacidade para campanhas de software e impressão, se medições indicarem que o teto por subsistema não é apropriado.
- Retenção/particionamento de histórico depois de medir e obter decisão de compliance; não apagar registros por antecipação.
- Dashboard operacional para idade de scheduler, falhas consecutivas, backlog, conflitos e crescimento por tabela, caso métricas atuais sejam insuficientes.

## 11. Critérios objetivos de GO/NO-GO

### GO para congelar candidato somente quando

- [ ] Os dois testes WU da suíte transversal forem diagnosticados e passarem sem remover/relaxar assertions.
- [ ] CI completo executar e passar contra o SHA candidato consolidado, com PostgreSQL concorrente e gates Windows/browser exigidos; flakiness histórica permanece documentada.
- [ ] Invocadores e frequências de todos os comandos recorrentes forem comprovados em units/cron reais e o health demonstrar progresso; em especial `process_job_automations` e processadores de campanhas.
- [ ] `django_migrations` for comparado com o grafo de migrations do SHA; plano e capacidade do banco aprovados, sem executar fora da janela autorizada.
- [ ] Valores efetivos de flags/allowlists por HTTP, ASGI, worker e invocador forem coletados sem segredos; nenhuma funcionalidade nova deve estar habilitada acidentalmente.
- [ ] Teste PostgreSQL com dois schedulers para o mesmo endpoint e limite agregado for realizado; nenhuma execução duplicada ou estado terminal incorreto.
- [ ] Métricas de tamanho, taxa de crescimento e plano de consulta das tabelas principais estiverem disponíveis em ambiente representativo; política de retenção aprovada para dados que não são legalmente imutáveis.
- [ ] Release agent candidate for congelado, ValidateOnly/DryRun oficiais passarem no mesmo SHA e assinatura/trust/hashes forem verificados. Nenhum pacote ou código deve ser substituído depois do DryRun sem repetição.
- [ ] Plano de rollback de código, estáticos, migration e agente estiver explícito; rollback de banco não deve presumir reversibilidade.

### NO-GO imediato se

- Há check vermelho no SHA candidato, scheduler esperado não executa, identidade/capability/recibo é ambíguo, migration/backup/armazenamento não cabe, flag operacional está fora do plano, assinatura/trust não confere, ou smoke de leitura/autenticação falha.
- É necessário contornar RBAC, allowlist, approval, proteção de branch, integridade de artefato, teste de segurança ou validação de ACK para prosseguir.

## 12. Pendências que exigem decisão ou coleta humana

1. Confirmar quais invocadores existem hoje, seu comando, frequência, unit/environment e service account; decidir se `process_job_automations` entra no ciclo regular ou em timer separado administrado.
2. Informar/autorizar leitura sanitizada de migration state, tabelas de flags e métricas de banco; confirmar o conjunto exato de migrations que ainda precisa de aplicação.
3. Decidir política inicial de captura/execução das políticas novas e os limites agregados entre subsistemas, após medir recursos.
4. Definir retenção de recibos, AgentJobs, tentativas e auditoria respeitando exigências de investigação/compliance.
5. Aprovar endpoints, capacidades, publishers e versão do agente para o piloto; revisar separadamente o delta da frente de scripts do Codex 1 quando ela estiver pronta para integração.
6. Executar homologação em VM Windows descartável para MSI/EXE/Windows Update/limpeza/restart/impressão e terminal, sem confundir simulação com evidência operacional.

## Apêndice — comandos sintéticos executados

```text
manage.py check --settings=config.settings_test
manage.py makemigrations --check --dry-run --settings=config.settings_test
manage.py test agents.test_automation agents.test_execution_policies agents.test_ad_policy_scopes agents.test_software_publisher_policy agents.test_windows_update agents.test_disk_cleanup agents.test_restart_management agents.test_printer_operations agents.test_printer_campaigns agents.test_printer_policy_campaigns agents.test_fleet_policy agents.test_rollout_campaigns dashboard.test_software_package_api --settings=config.settings_test --noinput --verbosity 1
manage.py test agents.test_printer_campaigns.PrinterCampaignScaleTests.test_preview_1000_synthetic_endpoints_is_bounded_and_offline_targets_have_no_jobs dashboard.test_software_package_api.SoftwarePackageApiTests.test_campaign_admission_processes_1000_synthetic_targets_across_bounded_rounds --settings=config.settings_test --noinput --verbosity 1
```

O teste parametrizado 100/500/1.000 do resolvedor AD foi criado temporariamente no worktree isolado, executado contra a base SQLite de teste e removido após a coleta. Nenhum teste permanente ou código funcional foi alterado.
