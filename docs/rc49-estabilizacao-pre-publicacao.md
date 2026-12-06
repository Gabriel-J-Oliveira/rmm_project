# RC49 — Estabilização pré-publicação

Este documento registra as correções de estabilização e o roteiro local de
diagnóstico. Ele não autoriza instalar units, alterar flags, executar jobs em
produção, aplicar migrations operacionais ou remover dados.

## Scheduler recorrente

O comando versionado continua sendo `process_job_automations`; o agente Windows
não executa o scheduler. A main anterior não incluía um invocador recorrente
versionado. `run_maintenance_tasks` continua independente: o scheduler não foi
adicionado à lista de manutenção, evitando duplicação e evitando herdar o
contexto privilegiado do timer de manutenção.

O incremento fornece as units `deploy/systemd/nightowl-job-automation.service`
e `.timer`. A unit oneshot usa o usuário restrito `nightowl`, o projeto em
`/opt/nightowl` e a venv documentada; a instalação deve ser comparada às units
efetivas do host antes de habilitar. `TimeoutStartSec=570s` cobre a duração
máxima de 480 segundos permitida pela descoberta AD, com 90 segundos de margem
para a rodada, e permanece abaixo do lease de 600 segundos da sincronização.
O teste de contrato da unit protege essa relação. O timer roda 60 segundos após
o boot e agenda a rodada seguinte 30 segundos depois do término da anterior.
Isso atende à validade mínima de 60 segundos das ocorrências e mantém, em
geral, a latência de agendamento abaixo de um intervalo de 15 minutos. Não
existe `Restart=` nem execução paralela pelo navegador, cron, manutenção ou
agente.

Antes de habilitar no futuro, o operador deve confirmar que nenhum cron, timer,
unit ou invocador externo já chama `process_job_automations`. O timer novo vem
desabilitado; o código não o instala nem habilita.

O comando retorna `mode=disabled` com saída bem-sucedida quando automações,
análise agendada e descoberta de computadores AD estão todas desligadas. As
flags são independentes:

- `NIGHTOWL_JOB_AUTOMATIONS_ENABLED` governa agendas e ocorrências de Jobs.
- `NIGHTOWL_PERSISTED_TELEMETRY_ANALYSIS_SCHEDULER_ENABLED` governa a análise
  persistida; o default permanece desligado e seu `DRY_RUN` permanece ligado.
- `AD_AUTH_CONFIG.ENABLED` e `COMPUTER_DISCOVERY_ENABLED` habilitam a
  sincronização AD recorrente, obedecendo intervalo, leases, snapshots completos
  e limites que já existem.

O parâmetro `--analysis-dry-run` continua sendo somente uma prévia da análise
persistida. Ele não simula Jobs, políticas inteligentes, sincronização AD,
campanhas ou o scheduler inteiro. `run_maintenance_tasks --dry-run` não foi
alterado e também não equivale a um dry-run geral do scheduler.

No PostgreSQL, uma advisory lock de sessão impede rodadas globais simultâneas.
O scheduler mantém os locks por definição/ocorrência, e os subsistemas AD,
reinicialização, software e impressoras mantêm suas proteções próprias. Se outra
rodada possuir a lock, a chamada retorna `already_running` sem marcar falha.
Cada rodada registra em `AutomationSchedulerHealth(key='jobs')` início,
duração, status, contagens e falhas sistêmicas com códigos sanitizados. Falhas
de itens permanecem parciais e não são convertidas em falhas sistêmicas. A
sincronização AD mantém seu próprio estado e snapshots: sucesso/incompleto,
timestamp, código de erro e duração são derivados do snapshot mais recente; o
último snapshot completo continua separado do resultado da tentativa mais
recente. O diagnóstico read-only emite esse resumo em `ad_scope_sync_health`,
sem expor conteúdo de diretório, GUIDs ou SIDs. A análise de telemetria continua
com seu próprio registro de saúde e circuit breaker. A implementação de script
library da 04G integrada na migration 0078 também passa pelo scheduler existente
como ação tipada `run_approved_script`, com timeout resolvido da versão imutável;
nenhum executor ou invocador paralelo foi adicionado.

## Windows Update — causa dos dois `DoesNotExist`

Na main limpa `b30f178429f53be980089b2418e0895d5714b731`, a suíte focalizada de
108 testes reproduziu `AgentJob.DoesNotExist` no teste de materialização de
Windows Update. Uma nova execução isolada da main também reproduziu o efeito do
mesmo fixture em outro caso: a ocorrência ficou bloqueada por autorização em
vez de chegar à reconciliação esperada. As duas ocorrências históricas de
`DoesNotExist` apontavam para testes que compartilham esse setup. A causa
principal era o fixture: os testes inseriam um segundo heartbeat com o mesmo
`received_at` do heartbeat base e capabilities diferentes. Isso também expôs
uma lacuna estreita no código: `known_v2()` ordenava apenas por `received_at`,
sem desempate quando dois heartbeats fossem recebidos no mesmo instante.
Conforme qual registro o banco retornasse, uma capability anunciada no heartbeat
mais recente persistido podia não ser considerada; a ocorrência era bloqueada,
`job_id` ficava vazio e o `.get()` do teste falhava.

`known_v2()` agora desempata por `created_at` e UUID, seguindo o padrão já usado
por `internal_capability()`. Os fixtures WU editam o heartbeat base em vez de
fabricar uma colisão temporal, e uma regressão específica prova que, quando
`received_at` empata, o heartbeat persistido depois é considerado. Os três
cenários Windows Update (materialização, falha/timeout e bloqueio por resultado
inconclusivo) passaram após o ajuste. A suíte focalizada do scheduler e os testes
de diagnóstico também passaram em SQLite. Os gates PostgreSQL continuam sendo
necessários para validar advisory locks e concorrência real.

## Diagnóstico read-only no host

Após publicar esta documentação e o comando, a coleta futura poderá ser feita
com a mesma venv e `WorkingDirectory` confirmados na unit efetiva:

```bash
sudo -u nightowl /opt/nightowl/.venv/bin/python3.13 manage.py diagnose_rc49_runtime
```

O comando apenas lê migrations, estado do systemd, registros de saúde, snapshots
de heartbeat, catálogos PostgreSQL e contagens de jobs. Não lê ou imprime o
conteúdo de `.env`, valores de chaves, tokens, URLs privadas, caminhos de pacote
ou UUIDs de allowlists. Em PostgreSQL informa estimativa de linhas e bytes por
tabela; estimativas de `reltuples` dependem das estatísticas do banco. Em SQLite
reporta o tamanho do arquivo/páginas, sem contagem de linhas por tabela.

O relatório de flags corresponde apenas ao processo de diagnóstico atual. Para
comparar backend HTTP, ASGI e timer, executar o mesmo comando separadamente em
cada contexto efetivo, sem `systemctl show Environment`, `cat` de arquivos de
ambiente ou leitura de `/proc/*/environ`. O JSON registra explicitamente
`current_management_process_only`. O comando não inicia outras units e não
dispara comandos de manutenção.

O comando conta correspondências na crontab do usuário atual e PIDs de processos
ativos que contenham os nomes dos dois comandos; nunca retorna linhas, argumentos
ou ambientes de processos. Ele não lê crontabs de outros usuários ou scripts
externos. A consulta systemd também lista os arquivos de timer NightOwl e só
solicita estados/horários das units conhecidas, nunca propriedades `Environment`
ou conteúdo de arquivos.

## Performance e retenção

Esta PR não aumenta concorrência, limites de campanha, retenção ou tamanho de
rodada. Use o relatório de auditoria transversal como base para medições. Os
ensaios sintéticos em SQLite não representam latência/carga de produção; antes
de rever limites, medir `EXPLAIN (ANALYZE, BUFFERS)`, duração, bytes, rows e taxa
de escrita em PostgreSQL representativo para 100, 500 e 1.000 endpoints.

Proposta para decisão futura, sem expurgo nesta PR:

| Dados | Retenção a definir após medição | Evidência a preservar |
| --- | --- | --- |
| `AgentJob` e tentativas | Prazo operacional/compliance separado por estado e idade | Jobs inconclusivos até reconciliação e vínculos a campanhas |
| Recibos e progressões de ACK | Não expirar enquanto o job/tentativa puder ser reprocessado ou reconciliado; prazo posterior sujeito a idempotência | Chaves de recibo, hashes, sequência e resultado aplicado |
| Auditoria | Política de compliance própria, preferencialmente arquivamento antes de descarte | Ator, alvo, autorização, mudanças e resultado |
| Ocorrências, campanhas e históricos | Preservar snapshots e estados finais durante o prazo acordado; conservar indefinidamente o que sustenta auditoria | Identidade congelada, revisão/hash, tentativas, reconciliação e motivos |

O grafo de migrations foi conferido após integrar a 04G: a folha é
`0078_approved_script_library`, dependente da `0077`, sem migration nova nesta
estabilização. Os gates da branch após sincronização cobrem a biblioteca de
scripts e o scheduler integrado. O próximo passo operacional é comparar as
units empacotadas com o host e executar o diagnóstico em contexto autorizado.
Nenhuma dessas ações foi executada nesta PR.
