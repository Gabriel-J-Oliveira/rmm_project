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

REC-03 operacionaliza o mecanismo existente, sem introduzir outro transporte ou executor:

1. O painel cria uma operação de diagnóstico/reparo auditada. O worker usa WinRM HTTPS com verificação normal de TLS e credenciais fornecidas em memória; nunca grava senha.
2. Antes de mutação, correlaciona endpoint NightOwl, Machine ID, identidade local e identidade de domínio disponíveis. Divergências bloqueiam reparo e preservam os arquivos.
3. Diagnóstico é somente leitura e parcial: falha de uma categoria não apaga resultados válidos das demais. Retorno parcial é distinguido de ausência comprovada.
4. Reparo limitado requer evidência específica e hash do arquivo; move apenas o estado comprovadamente corrompido para quarentena e preserva a identidade/configuração e os resultados pendentes. A execução é idempotente.
5. A operação não é marcada como recuperada por “comando executado” ou serviço `Running`: exige heartbeat autenticado correlacionado ao mesmo UUID/Machine ID. Timeout é inconclusivo, não autorização para repetir reparo.

O acompanhamento do painel consulta agora o `operation_id` retornado, sempre limitado ao endpoint e aos tipos de operação permitidos. Um diagnóstico/reparo mais novo não substitui o job que o operador está acompanhando. O POST continua criando uma única operação; o polling não reexecuta comando nem carrega credenciais.

Quando WinRM não alcança a máquina, REC-03 não deve insistir, fazer redispatch ou converter a falha de rede em diagnóstico da estação. Nesse caso, REC-04 é a rota independente.

## REC-04 — Bootstrap local por GPO

REC-04 implementa `scripts/Invoke-NightOwlRecoveryBootstrap.ps1` como bootstrap local e reutiliza `scripts/Recover-NightOwlAgent.ps1` para diagnóstico/reparo. Executado por GPO de computador como SYSTEM, ele funciona independentemente do serviço NightOwl. A recuperação não depende de job NightOwl, grant individual, canal ou heartbeat prévio. O bootstrap tem modos `Diagnose` e `Repair`; não instala nem atualiza uma release.

### Procedimento de implantação

1. `Build-NightOwlRecoveryGpoPackage.ps1` exige certificado válido com EKU Code Signing e chave privada, assina os dois scripts via Authenticode SHA-256, valida status/assinante, gera manifesto SHA-256 e ZIP. Não inclui certificado ou chave privada.
   Executar após receber o thumbprint aprovado: `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\Build-NightOwlRecoveryGpoPackage.ps1 -CertificateThumbprint <40-hex-thumbprint>`. Saída esperada: `artifacts\rec04-gpo\NightOwl-REC-04-GPO.zip` e manifesto correspondente.
2. O pacote assinado fica em local corporativo autenticado, leitura para computadores alvo e escrita restrita a administradores de deployment. Usar o mesmo thumbprint no valor de política `SignerThumbprint`; assinatura/trust inválidos encerram antes de mutação.
3. A GPO cria `HKLM\SOFTWARE\Policies\NightOwl\Recovery` com `Enabled` (DWORD 1), `PolicyId` (GUID) e `SignerThumbprint` (40 hex). Aplicar por OU/coorte definida pelo responsável de AD; não há UUID/Machine ID fixos, grupo piloto ou allowlist individual.
4. Configurar um startup script de computador, executado como SYSTEM, em PowerShell 5.1 com `AllSigned`, por exemplo: `powershell.exe -NoProfile -NonInteractive -ExecutionPolicy AllSigned -File "\\<dominio>\SYSVOL\<dominio>\scripts\NightOwl\Invoke-NightOwlRecoveryBootstrap.ps1" -Mode Repair`. Os dois `.ps1` permanecem juntos no diretório autenticado.
5. O bootstrap verifica SYSTEM, policy ID, assinatura/assinante Authenticode dos scripts, domínio, configuração/identidade com o mesmo Machine ID, token presente (sem expor seu valor), binding/caminho do serviço e estado local. Registra JSON sanitizado em `ProgramData\NightOwl\Diagnostics\REC-04\last-run.json`.
6. `Repair` pode iniciar uma vez o serviço parado quando identidade, estado e instalação forem válidos e não houver update ativo; não altera startup type. Para corrupção local, só chama REC-01 quando evento .NET confirma `JsonException`, `0x00`, `StateService.Load`, arquivo e SHA ainda correspondem e serviço está parado. A origem da autorização fica em manifesto `REC-04-recovery-<PolicyId>.json`; o original vai byte a byte para quarentena. Outros estados bloqueiam sem alterar arquivos.
7. O primeiro heartbeat autenticado, correlacionado ao UUID/Machine ID existente, confirma a recuperação remota. Até lá, GPO significa apenas “bootstrap executado”. Depois do heartbeat, atualização para RC49.7 ou posterior permanece no publisher/Updater e na política normal autorizada; GPO não baixa pacote nem contorna a política de releases.

### Segurança, repetição e observabilidade

- Sem senha/token em argumentos, arquivos, transcript ou logs. O bootstrap não injeta credenciais NightOwl nem cria token.
- Sem alteração de Machine ID, token, configuração v9, trust roots ou resultados pendentes; sem reinstalação/re-enrollment automático.
- Mutex local impede instâncias concorrentes. Estado de execução registra política, endpoint, horário, código sanitizado e resultado; não registra token nem conteúdo de comandos.
- A GPO é preparada como startup script, sem tarefa periódica adicional nesta entrega. Repetição de uma aplicação de política é idempotente; corrupção em estado desconhecido ou reparo interrompido não é repetido às cegas.
- Uma falha do SYSVOL/AD deixa o endpoint sem ação e não é tratada como sucesso. Máquinas desligadas ou fora da rede do domínio só serão alcançadas quando retornarem e processarem a política.
- Desinstalação/rollback remove somente a política/artefatos NightOwl administrados, preservando tarefas e componentes de terceiros.

### Estado dos artefatos e assinatura

O código de geração existe, mas este host não possui certificado válido com EKU Code Signing e chave privada. Os certificados locais encontrados eram para usos diferentes e não foram usados como substituto. O builder falha com `RECOVERY_CODESIGN_CERTIFICATE_NOT_FOUND_OR_INVALID` antes de criar/substituir artefatos. O administrador de PKI/deployment deve executar o builder num Windows autorizado com o thumbprint do certificado aprovado e configurar o mesmo thumbprint na GPO. Nenhum ZIP falsamente assinado, chave privada ou bypass de validação foi criado.

## Limites físicos

Não há solução remota capaz de alcançar um computador desligado ou sem qualquer caminho de rede. GPO cobre a máquina quando ela volta à rede e alcança um controlador de domínio; WinRM cobre quando o listener e o caminho administrativo estão disponíveis. Equipamento sem acesso ao domínio/rede requer recuperação de conectividade/energia pela infraestrutura antes de qualquer canal NightOwl.

## Requisitos antes de configurar a GPO REC-04

Estas são dependências de infraestrutura, não novos gates individuais de endpoint:

- OU/coorte de computadores e exclusões administradas pelo dono do AD, incluindo confirmação de que a GPO não alcança servidores/laboratórios fora do escopo.
- Certificado corporativo Code Signing com chave privada disponível apenas no ambiente autorizado de assinatura, cadeia confiável nos Windows alvo e processo de rotação/revogação. Este é o impedimento atual para o pacote assinado.
- OU/coorte e exclusões confirmadas pelo dono do AD; SYSVOL/share autenticado, ACLs e replicação.
- A implementação usa startup script via GPO; não registra tarefa/scheduler adicional. A reaplicação ocorre em boot/refresh de política.
- Canal para transportar resultado sanitizado até o NightOwl, ou confirmação de que a reconciliação será feita pelo heartbeat existente mais consulta local via GPO. Não adicionar um endpoint de ingestão novo sem necessidade comprovada.
- Prova em OU de teste com estação sintética/descartável, cobrindo boot, estação fora da rede, retorno à rede, idempotência, v9, identidade e heartbeat. Isso valida a política/coorte; não cria autorização individual por endpoint.

## Estado da implementação

1. **REC-03:** painel/WinRM preservado e polling correlacionado pelo ID exato da operação. Testes cobrem operação concorrente mais recente, escopo endpoint e ID inválido.
2. **REC-04:** bootstrap e builder implementados para Windows PowerShell 5.1. Testes cobrem sintaxe, negação fora de SYSTEM e guardas do caminho REC-01; caminho positivo sob SYSTEM/GPO/certificado requer homologação Windows/AD.
3. **Regularização:** após heartbeat comprovado, atualização de agentes antigos permanece no fluxo de release assinada e seleção/rollout autorizado. Nenhuma instalação por GPO foi implementada ou habilitada.

## Estado desta proposta

Esta implementação não altera GPO, endpoint, produção, configuração operacional ou agente. Nenhum endpoint recebeu a RC49.7 nesta entrega. O pacote final assinado e o teste positivo sob SYSTEM permanecem pendentes do certificado corporativo e de uma OU de teste; não foi criada assinatura de desenvolvimento como substituto.
