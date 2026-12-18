# REC-01 — Recuperacao independente do agente

## Escopo e seguranca

O procedimento diagnostica e recupera um agente Windows sem depender do agente para transporte. Usa WinRM HTTPS (5986), validacao TLS padrao do Windows e uma credencial `PSCredential` fornecida em memoria. Nao salva credenciais, nao faz reenrollment e nao muda a versao instalada.

O primeiro piloto e `CS-CVEL-0207` (UUID `8f18e58b-9abb-4017-bfb1-2fe1bfb9528e`; Machine ID `315b643d-6ae6-481e-9f53-5113f5e066cf`). O job de reparacao `bccee661-f9aa-45b3-89a3-a44b61c7a48f` foi confirmado como `repair_agent/queued`, sem despacho/inicio, e cancelado em transacao pelo Django em 2026-12-18. O evento de auditoria `19304b62-5ec1-47cf-b8ca-6129310e53b2` registra `job.cancelled`, ator `gabriel.oliveira` e motivo `REC-01`.

## Comandos

Abra PowerShell 5.1 em uma estacao administrativa com rota para o endpoint. O preflight nao pede credenciais:

```powershell
.\scripts\Recover-NightOwlAgent.ps1 -PreflightOnly
```

Para diagnostico remoto, a credencial e solicitada uma vez e pode ser reutilizada em outra chamada da mesma sessao PowerShell:

```powershell
$cred = Get-Credential
.\scripts\Recover-NightOwlAgent.ps1 -Mode Diagnose -Credential $cred
```

O resultado e JSON sanitizado. Ele valida hostname, dominio, Machine ID da configuracao e identidade local; lista integridade de arquivos JSON sem exibir seu conteudo; inclui hashes/assinaturas dos binarios, eventos SCM/.NET, servico, processos e tarefa legada. O teste de WinRM usa `-UseSSL`; o certificado nao e ignorado.

## Recuperacao limitada

O modo `Repair` so pode tocar no `agent.state.json` configurado dentro da raiz `ProgramData\NightOwl`, se todas estas condicoes forem verdadeiras:

- Hostname, dominio, Machine ID do `agent.config.json` e `agent.identity.json` conferem.
- A excecao .NET recente confirma `System.Text.Json.JsonException`, `0x00` e `StateService.Load`.
- O arquivo exato continua invalido e seu SHA-256 coincide com o valor coletado no diagnostico.
- O servico e o processo do agente/updater estao parados; nao ha estado do Updater ativo ou corrompido.
- Existe uma representacao recuperavel do estado: JSON completo apos remover um prefixo NUL e com o mesmo Machine ID; copia legada valida com a mesma identidade; ou arquivo comprovadamente preenchido apenas com bytes NUL (sem campos legiveis), caso em que o original e preservado e e escrito apenas um estado minimo com o Machine ID confirmado.

Exemplo, somente depois de conferir o JSON e a stack trace:

```powershell
.\scripts\Recover-NightOwlAgent.ps1 -Mode Repair -Credential $cred `
  -CorruptFilePath 'C:\ProgramData\NightOwl\State\agent.state.json' `
  -ExpectedSha256 '<sha256 confirmado>' -ConfirmedExceptionSite StateService.Load `
  -CancelledJobId 'bccee661-f9aa-45b3-89a3-a44b61c7a48f' `
  -BackendAuditEventId '19304b62-5ec1-47cf-b8ca-6129310e53b2'
```

O script move o arquivo original intacto para `ProgramData\NightOwl\Diagnostics\REC-01\quarantine`, grava um manifesto sem segredos, restaura o JSON recuperavel em arquivo temporario/renomeacao, compara o inventario de hashes da fila de resultados pendentes e so inicia o servico depois das verificacoes. Configuracao, identidade, trust roots, estado do Updater, journals e resultados pendentes nunca sao movidos ou editados. Se o estado nao puder ser reconstruido sem perda, ou a identidade conflitar, o script interrompe antes de alterar arquivos. A tarefa `RMM-Agent-Heartbeat` e apenas inventariada; nao e desabilitada/removida sem provar que causa execucao concorrente.

No caso confirmado desta estacao, `State\agent.state.json` tem 340 bytes, todos `0x00`, sem conteudo JSON legivel ou campos de historico recuperaveis. O SHA-256 e `480c52f030d9e55cec53a16e454ffe8f12b56b9d93a0dadd28f226af89393195`. A substituicao minima preserva o Machine ID; os bytes originais ficam em quarentena, enquanto os resultados e journals permanecem separados e intocados.

O script reporta 30 segundos de estabilidade local do servico; isso nao prova heartbeat. Confirmar no backend que o mesmo UUID/Machine ID voltou a registrar heartbeat, e conferir `last_job_pull_at` antes de validar jobs. A conclusao do job cancelado nao sera reutilizada como prova de recuperacao.

## Evidencia da recuperacao piloto — 2026-12-18

- Antes da alteracao, o job `bccee661-f9aa-45b3-89a3-a44b61c7a48f` foi cancelado ainda queued, com `dispatched_at` e `started_at` vazios. Auditoria Django: `job.cancelled`, ator `gabriel.oliveira`, evento `19304b62-5ec1-47cf-b8ca-6129310e53b2`.
- A recuperacao preservou RC45. O arquivo original foi movido para `C:\ProgramData\NightOwl\Diagnostics\REC-01\quarantine\agent.state.json.corrupt.20261218T164318Z`; SHA-256 `480c52f030d9e55cec53a16e454ffe8f12b56b9d93a0dadd28f226af89393195`. O manifesto `REC-01-recovery.json` registra `zero_filled_state_reinitialized`, o Machine ID esperado e as referencias de auditoria. Foi escrito apenas o estado minimo de identidade; nao havia campos JSON recuperaveis no original.
- A lista de arquivos de resultados pendentes tinha zero itens antes e depois. Configuracao, identidade, trust bundle, Updater e versao nao foram alterados. Hashes de Agent, Updater e Tray continuaram iguais aos do pacote RC45 listado acima.
- O script confirmou o servico estavel por 30 segundos; uma segunda chamada idempotente retornou `already_repaired=true`, sem criar outra quarentena. Uma verificacao WinRM posterior confirmou `Running`, PID 25480, exit code 0 e Machine ID valido no novo estado.
- O backend recebeu heartbeat autenticado em `2026-12-18T16:43:33.569106Z` para o mesmo UUID e Machine ID, mudou o endpoint para `online`, e reportou agente/updater `0.1.1.0-rc45`. Auditoria de `job.pull_requested` registrou pulls recentes; todos retornaram zero jobs. Portanto, a fila e o canal autenticado estao funcionando, mas a execucao/ACK de um job nao foi comprovada nesta rodada. Nenhum job novo foi criado.
- O heartbeat RC45 nao incluiu capabilities; a ausencia do campo nao deve ser interpretada como capability negativa. A coleta de estado atual do agente mostra o processo de servico ativo. O backend conserva o Machine ID e a identidade.

### Componentes legados

A tarefa `RMM-Agent-Heartbeat` continua habilitada e chama `C:\RMM\RmmAgent.ps1`; ela nao foi removida nem desabilitada. A causa raiz foi diretamente demonstrada dentro do processo RC45: `StateService.Load` tentou desserializar o arquivo de estado totalmente NUL. A tarefa legada pode ser independente, mas nao ha evidencia de que causou essa corrupcao ou que seja segura para remocao. Antes de desativar componentes legados em outros endpoints, inventariar seu script, gatilhos, efeitos, logs e eventual dependente consumidor, e comparar com a telemetria/heartbeat do agente atual.

### Validacao automatizada local

`tests/Test-REC01RecoveryScript.ps1` valida parsing no Windows PowerShell 5.1 e que a recuperacao falha fechada quando faltam as referencias auditadas, antes de iniciar WinRM. A execucao de producao tambem validou caminho positivo e repeticao idempotente no endpoint autorizado. Isso nao substitui uma prova de job executado e recebido com ACK.

## Atualizacao posterior

REC-01 recupera primeiro RC45 para separar reparo de upgrade. A atualizacao para RC49.5 e uma etapa posterior, pelo pacote/Updater oficial e somente quando a politica de release permitir a selecao manual do piloto. A verificacao publica anterior encontrou o pacote RC45 com SHA-256 `9d7a3a72d345d2a8f19ac6308add2e42d7dd687fe4e5254741e59531cf2b36e8`; hashes de referencia dos executaveis:

| Arquivo | SHA-256 |
| --- | --- |
| `NightOwl.Agent.Windows.exe` | `b5eb952fe4f1f0f416452f3b7b3a697482c4a1bae58989170b403d141baad714` |
| `NightOwl.Agent.Updater.exe` | `1cd2cc8ed2baaad8608bf091bcd22be5aa6996056500771647afd046f52e42b1` |
| `NightOwl.Agent.Tray.exe` | `396798a4deb58292093fd4b7a76e7ec9b745a567ff2aa42ada3faf805086e197` |

Esses hashes sao referencia do pacote publico, nao comparacao dos arquivos da estacao. A assinatura RSA do pacote nao foi revalidada nesta REC-01. Antes do upgrade, comparar os hashes do diagnostico com esses artefatos e verificar a assinatura pelo fluxo oficial. O instalador atual resolve Machine ID de configuracao/estado existente e preserva o token/configuracao; nenhum reenrollment e permitido neste plano.

## Validacao local

O script e destinado a Windows PowerShell 5.1, WinRM e eventual execucao local como SYSTEM via GPO (`-LocalExecution`). Validar sintaxe nas versoes suportadas e exercitar Diagnose/Repair com dados sinteticos antes de reutilizar em outros endpoints. Nao distribuir em massa nesta etapa.
