# REC-03/04 — Recuperação de agentes sem canal NightOwl

## Objetivo e princípio

Recuperar agentes antigos ou avariados sem depender do pull de `AgentJob`. As vias de recuperação são transporte fora de banda já disponível (REC-03/WinRM) ou execução local autenticada pela infraestrutura de domínio (REC-04/GPO). Nenhuma delas deve criar identidade nova, reenrolar silenciosamente o endpoint ou instalar uma release fora da política normal. A configuração operacional v9 e a identidade existentes devem sobreviver a reparo e upgrade.

Não se adicionam grants por endpoint. A autorização é governada por RBAC para operadores no painel e por escopo administrativo de computadores/OU na política corporativa; o escopo da GPO é política de infraestrutura, não uma exceção de homologação no NightOwl.

## Estado conhecido

- REC-01 implementa `scripts/Recover-NightOwlAgent.ps1` para Windows PowerShell 5.1, diagnóstico/reparo por WinRM HTTPS 5986 com validação TLS e identidade, além de modo `-LocalExecution` compatível com execução local. O reparo é estreito: exige comprovação do estado corrompido e preserva configuração, identidade, token, journals e resultados pendentes.
- REC-02/RC49.7 instala `NightOwl Agent Healthcheck` pelo instalador/upgrade/reparo em modo serviço. A tarefa inicia no boot e executa a cada cinco minutos. Ela pode iniciar uma vez o serviço parado, mas não prova heartbeat, corrige identidade/configuração nem instala pacote.
- A RC49.7 foi publicada em `development`, pausada, rollout 0%, não obrigatória. Nenhum endpoint recebeu a versão nesta entrega; não há campanha/job associado. A v9 permanece intacta.
- O último diagnóstico conhecido da CS-CVEL-0207 confirmou WinRM/HTTPS inacessível a partir de CS-HOST-INFRA na ocasião. Isso não determina se a estação estava desligada, sem rota, bloqueada por firewall ou indisponível ao domínio. O estado deve ser reavaliado quando houver uma nova evidência de rede.

## REC-03 — Recuperação fora de banda por WinRM

REC-03 deve operacionalizar o mecanismo existente, sem introduzir outro transporte ou executor:

1. O painel cria uma operação de diagnóstico/reparo auditada. O worker usa WinRM HTTPS com verificação normal de TLS e credenciais fornecidas em memória; nunca grava senha.
2. Antes de mutação, correlaciona endpoint NightOwl, Machine ID, identidade local e identidade de domínio disponíveis. Divergências bloqueiam reparo e preservam os arquivos.
3. Diagnóstico é somente leitura e parcial: falha de uma categoria não apaga resultados válidos das demais. Retorno parcial é distinguido de ausência comprovada.
4. Reparo limitado requer evidência específica e hash do arquivo; move apenas o estado comprovadamente corrompido para quarentena e preserva a identidade/configuração e os resultados pendentes. A execução é idempotente.
5. A operação não é marcada como recuperada por “comando executado” ou serviço `Running`: exige heartbeat autenticado correlacionado ao mesmo UUID/Machine ID. Timeout é inconclusivo, não autorização para repetir reparo.

Quando WinRM não alcança a máquina, REC-03 não deve insistir, fazer redispatch ou converter a falha de rede em diagnóstico da estação. Nesse caso, REC-04 é a rota independente.

## REC-04 — Bootstrap local por GPO

Usar uma GPO de computadores já administrada pela Controlsul para executar um bootstrap assinado como SYSTEM, independente do serviço NightOwl. O bootstrap deve ser pequeno, idempotente e executar o healthcheck/reparo suportado localmente. A recuperação não fica condicionada a job NightOwl, grant individual, canal ou heartbeat prévio.

### Sequência proposta

1. Distribuir script e dependências imutáveis em local corporativo autenticado, com ACL de leitura para computadores alvo e escrita restrita a administradores de deployment. Validar assinatura Authenticode e hash antes da execução; falha de confiança encerra sem mutação.
2. Aplicar por OU/coorte corporativa definida pelo dono de AD, excluindo explicitamente servidores e grupos de laboratório conforme a política de endpoints. Não usar UUID/Machine ID fixos no script nem allowlist de pilotos.
3. Em cada boot e por periodicidade limitada, o bootstrap verifica a instalação local, binding de serviço, estado/locks, identidade e configuração. Pode chamar o healthcheck REC-02 e coletar diagnóstico sanitizado.
4. Reparos automáticos ficam limitados a estados determinísticos e não destrutivos. Corrupção de arquivo exige preservação/quarentena e validação de identidade. Identidade divergente, estado irrecuperável, binário sem proveniência ou necessidade de reenrollment ficam em estado de intervenção, sem sobrescrita.
5. O primeiro heartbeat NightOwl autenticado reconcilia o resultado local com o endpoint existente. Até essa prova, a execução local é “bootstrap executado”, não “agente recuperado”.
6. Depois do heartbeat, atualização para RC49.7 ou posterior ocorre pelo publisher, release assinada e fluxo manual/automático normal já autorizado. GPO não baixa nem contorna a política de releases.

### Segurança, repetição e observabilidade

- Sem senha/token em argumentos, arquivos, transcript ou logs. O bootstrap não injeta credenciais NightOwl nem cria token.
- Sem alteração de Machine ID, token, configuração v9, trust roots ou resultados pendentes; sem reinstalação/re-enrollment automático.
- Lock local único impede instâncias concorrentes. Estado de execução registra versão/hash do bootstrap, horário, categoria, código sanitizado e resultado; não registra conteúdo sensível.
- Backoff limita execução repetida em boot/refresh. Falhas transitórias e permanentes são distintas; nunca repetir uma mutação de resultado desconhecido sem reconciliar o estado.
- Uma falha do SYSVOL/AD deixa o endpoint sem ação e não é tratada como sucesso. Máquinas desligadas ou fora da rede do domínio só serão alcançadas quando retornarem e processarem a política.
- Desinstalação/rollback remove somente a política/artefatos NightOwl administrados, preservando tarefas e componentes de terceiros.

## Limites físicos

Não há solução remota capaz de alcançar um computador desligado ou sem qualquer caminho de rede. GPO cobre a máquina quando ela volta à rede e alcança um controlador de domínio; WinRM cobre quando o listener e o caminho administrativo estão disponíveis. Equipamento sem acesso ao domínio/rede requer recuperação de conectividade/energia pela infraestrutura antes de qualquer canal NightOwl.

## Lacunas a confirmar antes do primeiro rollout REC-04

Estas são dependências de infraestrutura, não novos gates individuais de endpoint:

- OU/coorte de computadores e exclusões administradas pelo dono do AD, incluindo confirmação de que a GPO não alcança servidores/laboratórios fora do escopo.
- Local corporativo de distribuição, ACLs e replicação; autoridade de assinatura/certificado confiável nos Windows alvo e procedimento de atualização/revogação do bootstrap.
- Política de execução (startup vs. tarefa agendada), frequência/backoff e retenção dos diagnósticos.
- Canal para transportar resultado sanitizado até o NightOwl, ou confirmação de que a reconciliação será feita pelo heartbeat existente mais consulta local via GPO. Não adicionar um endpoint de ingestão novo sem necessidade comprovada.
- Prova em OU de teste com estação sintética/descartável, cobrindo boot, estação fora da rede, retorno à rede, idempotência, v9, identidade e heartbeat. Isso valida a política/coorte; não cria autorização individual por endpoint.

## Entrega incremental recomendada

1. **REC-03:** finalizar a operação WinRM existente e os estados assíncronos; corrigir apenas defeitos reproduzíveis e manter auditoria/identidade. Sem exigir que o agente esteja online.
2. **REC-04a:** empacotar bootstrap assinado que chama o healthcheck REC-02 e faz diagnóstico local sanitizado; sem reparos automáticos além do comportamento determinístico já coberto.
3. **REC-04b:** habilitar reparo conservador de estado comprovadamente corrompido, com quarentena, lock, idempotência e reconciliação de heartbeat; expandir somente após evidência de coorte.
4. **REC-04c:** usar o fluxo de atualização existente para levar instalações recuperadas a uma RC aprovada. Não instalar por GPO nem habilitar distribuição Stable como parte de recuperação.

## Estado desta proposta

Este documento prepara a implementação e separa o que já existe do que ainda depende de contrato de infraestrutura. Não altera GPO, endpoint, release, configuração operacional ou código do agente. O backend RC49.7 e a release assinada estão disponíveis conforme `rec02-autonomous-updater-healthcheck.md`; a versão não foi aplicada a endpoints nesta etapa.
