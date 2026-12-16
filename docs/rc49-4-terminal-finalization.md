# RC49.4 — Finalização da homologação do terminal remoto

## Complemento final: Jobs e PiP administrativo (15/12/2026)

A PR #120 foi integrada e implantada no SHA `0ce501e71a53b9cae2b39b951cc191deb84dc169` após 23 checks aprovados. A ausência de histórico era causada pela omissão de `terminal_sessions` na normalização do frontend. A projeção de sessões e tentativas passa a usar os cartões de Jobs e o drawer existente, sem criar jobs artificiais. No piloto, a consulta retornou 20 IDs únicos e a interface autenticada exibiu os dois modos e os detalhes.

O PiP administrativo mantém o mesmo terminal e WebSocket montados na janela flutuante. O teste isolado em Chrome verificou saída enquanto minimizado, restauração e encerramento. O fluxo assistido não foi alterado. Em 16/12/2026, o operador confirmou a homologação humana integral do terminal, incluindo PiP administrativo, continuidade, clipboard, autenticação, expiração da autorização e histórico em Jobs. Não houve nova sessão ou alteração operacional nesta rodada.

## Escopo e estado

Esta entrega corrige o fluxo visual do terminal assistido, melhora copiar/colar nos modos assistido e administrativo e acrescenta um teste Windows real de alternância entre shells. A PR #108 permanece intacta. A PR #116 é a PR documental que está sendo atualizada para incorporar a auditoria final abaixo ao handoff principal.

Nenhum código de execução do agente Windows foi alterado. Portanto, esta entrega não requer nova release do agente. Não foi criada sessão no piloto durante a implementação original; os testes humanos posteriores e a auditoria read-only final estão registrados na seção de encerramento abaixo.

## Diagnóstico da sessão real

Sessão `4f2bffd0-216c-4f1e-9cff-60ab4b0ba60d`, endpoint piloto `c97045f2-35ff-48f1-afa5-095173fbb3dd`:

- Backend: solicitação e autorização registradas.
- Tray: consentimento aprovado em 14/12/2026 às 09:45:37 BRT.
- Agente: conectado aproximadamente 250 ms depois.
- Relay: operador conectado e evento `ready` aproximadamente 905 ms após a aprovação.
- Encerramento: os peers se desconectaram cerca de 7,2 segundos depois.

Os eventos correlacionados e o journal do relay mostram que esta tentativa ultrapassou consentimento, transporte e inicialização do terminal. Não há evidência de falha de autenticação ou rejeição do consentimento. A causa confirmada do popup que parecia preso era visual: a regra global `.install-credential-overlay { display: grid }` prevalecia sobre o atributo HTML `hidden` no overlay assistido. O modo administrativo já tinha uma regra explícita para esse atributo; o assistido não.

## Alterações

- O overlay assistido agora tem regra explícita `[hidden]`, é elevado ao `document.body` para não ser cortado por abas dinâmicas e permanece visível durante a espera. É fechado apenas quando chega `ready` ou quando a tentativa termina.
- Cancelar, fechar ou pressionar Escape durante a espera encerra a sessão pelo endpoint de cancelamento e descarta os recursos locais. Recusa, expiração, falha de conexão, encerramento e falha de inicialização apresentam mensagens distintas.
- A autorização e a duração continuam usando o mecanismo inline aprovado; o consentimento individual do Tray permanece obrigatório.
- Nos dois terminais, colagem normal preserva quebras de linha, indentação e caracteres Unicode, não acrescenta Enter final e não executa automaticamente uma linha isolada. Blocos multilinha solicitam uma única confirmação. A ação explícita “colar e executar” continua separada.
- Mantidos limites de tamanho, rejeição de caracteres de controle, OSC 52 bloqueado, isolamento por sessão, atalhos, contexto com botão direito e restauração do foco.
- O teste Windows usa o agente real local e ConPTY para alternar PowerShell → CMD → PowerShell aninhado → CMD → PowerShell principal, executar marcadores não presentes literalmente nas linhas enviadas, interromper `Start-Sleep` com Ctrl+C e encerrar a árvore ao sair do shell principal.

## Validação local

- `dotnet build NightOwl.Agent.Windows.Tests/NightOwl.Agent.Windows.Tests.csproj -c Release`: passou, zero avisos e zero erros.
- Teste ConPTY real: `dotnet run --project NightOwl.Agent.Windows.Tests/NightOwl.Agent.Windows.Tests.csproj -c Release -- --conpty-only`: passou, incluindo troca de shells, Ctrl+C e encerramento.
- Harness Windows completo: `dotnet run --project NightOwl.Agent.Windows.Tests/NightOwl.Agent.Windows.Tests.csproj -c Release --no-build`: passou, exit code 0. Executar o DLL diretamente com `dotnet` não é equivalente neste harness, porque um teste existente inicia o próprio apphost como fixture.
- Django: 47 testes direcionados passaram; dois testes de browser isolado foram pulados por dependerem de runner explícito.
- `manage.py check`: passou. `makemigrations --check --dry-run`: nenhuma alteração de modelo. Não há migration nesta entrega.
- Testes JS de clipboard/scrollback, UI administrativa e seletor de modalidade: passaram.
- Teste visual autenticado em ambiente sintético: passou em desktop e mobile, incluindo espera de consentimento, troca de aba, cancelamento, seletor de modo, abertura do modal administrativo e painel secundário de grants. Nenhuma sessão foi criada.
- CI da PR #117: todos os 23 checks aplicáveis passaram, incluindo teste ConPTY/browser em runner Windows limpo, suítes Django SQLite/PostgreSQL, identidade, builds Windows e contratos visuais.
- `git diff --check`: passou.

O teste visual utilizou servidor Django e sessões sintéticas isoladas; não usou credenciais reais nem abriu sessão no piloto. A sessão real de produção observada acima é evidência de diagnóstico, não a homologação manual final.

## Integração e publicação

- PR #117 integrada por fast-forward em 14/12/2026. SHA publicado: `c3fbfc70a18d9a1ce17193e93f05162caaa5b77d`; não houve merge commit.
- Atualizados somente backend/frontend e estáticos. `collectstatic --noinput` copiou 3 arquivos, deixou 236 inalterados e pós-processou 228; nenhum arquivo antigo foi removido. Não houve migration nem dump do banco.
- `manage.py check` passou antes e depois do restart. `nightowl.service` e `nightowl-terminal.service` permaneceram ativos; ambos estavam habilitados antes e depois. Não houve regressão nas flags do terminal.
- Nginx respondeu `302` na raiz para autenticação e `200` para o JS publicado. Os SHA-256 servidos coincidem com os arquivos coletados: JS `7f57198be3f9f751c33d2519ddf868e5dcb766046a19b148cf552b3515c9df6a`; CSS `fecfba5ffc365aa2524357f5d024436bbf5bd75f74495377b28122a46633904f`.
- A release `0.1.1.0-rc49.3` permanece `paused`, rollout `0%` e `mandatory=False`. Não houve publicação/atualização de agente, criação de job ou sessão de terminal. O diretório local não rastreado `certs/` foi preservado.
- `PR #108` e `PR #116` permaneceram intactas.

## Auditoria final pós-homologação — 14/12/2026

O operador confirmou a execução de comandos, alternância CMD/PowerShell, colagem multilinha com confirmação, clipboard, interrupção por Ctrl+C e encerramento. A correlação read-only no backend confirmou sessões reais bem-sucedidas nos dois modos:

| Modo | Sessão e sequência confirmada | Identidade observada | Encerramento |
| --- | --- | --- | --- |
| Assistido ConPTY | `4f2bffd0-216c-4f1e-9cff-60ab4b0ba60d`; solicitada/autorizada 09:44:18, grant temporário renovado para 30 min; consentimento aprovado pelo Tray 09:45:37; agente conectado e `ready` 09:45:38 (905 ms após consentimento). | SID `S-1-5-21-3096499256-2063954667-3172821386-1001`, sessão Windows 2, integridade Medium (8192). | `terminal.closed` às 09:45:45; estado `closed`, motivo `disconnected`. |
| Administrativo | `4ac17910-2a07-45fb-92bd-8d2e3b96eea1`; solicitação e conexões 15:05:54; autenticação Windows aceita, grant consolidado e `ready` 15:05:55. | Mesmo SID autorizado, sessão de processo 0, integridade High (12288). | `terminal.closed` às 15:07:03; estado `closed`, motivo `disconnected`. |

Todos os horários acima são BRT. A identidade de ambas as sessões corresponde ao SID autorizado do piloto. O modo assistido teve consentimento explícito do Tray; o modo administrativo não dependeu do Tray. A validação dos comandos, clipboard, colagem e Ctrl+C vem da confirmação humana; o sistema não persiste o conteúdo do terminal e, portanto, a auditoria não tenta reconstruir os comandos executados.

### Estado e limpeza observados

- Endpoint `CS-CVEL-0281`: UUID `c97045f2-35ff-48f1-afa5-095173fbb3dd`; Machine ID `1eca4af2-4950-4a2d-9b9f-fa7010a62464`; correspondência confirmada. Ativo/online, agente e updater `0.1.1.0-rc49.3`; heartbeat às 15:12:02 BRT com UUID/Machine ID e versão correspondentes e capabilities `remote_terminal_transport:1`, `remote_terminal_admin_auth:1` e `remote_terminal_conpty:1`.
- No momento da consulta: zero sessões em estados ativos no banco e zero conexões TCP estabelecidas ao listener do relay. O listener `127.0.0.1:8765` existia; `nightowl.service`, `nightowl-terminal.service`, Nginx e PostgreSQL estavam ativos; os dois serviços NightOwl estavam habilitados e com `NRestarts=0`. Não havia linhas de erro no journal do relay nas duas horas anteriores. HTTPS da aplicação respondeu `302` para autenticação, comportamento esperado; `manage.py check` não identificou problemas.
- O grant assistido estava habilitado, mas expirado às 10:14:18 BRT; não é autorização atualmente válida. O grant administrativo do piloto permanecia válido por desenho até 15:20:55 BRT, associado à autenticação bem-sucedida de 15:05:55 e à duração escolhida de 15 minutos. Não havia sessão ativa correspondente; a autorização expiraria naturalmente. Esta tarefa não revogou nem estendeu grants.
- A consulta de auditoria não encontrou sessões órfãs no estado do backend. O journal do relay não indicou erro recente. Não há interface de telemetria que prove remotamente a ausência de um processo ConPTY residual dentro do Windows; essa verificação de processo local não foi afirmada como concluída. Não foi aberta sessão adicional para verificá-la.
- A tabela `TerminalSession` não contém campos para senha, comandos, entrada ou saída. Nas 53 entradas de auditoria correlacionadas às seis sessões mais recentes, as chaves de metadata eram de sessão, modo, autorização, resultado e identidade; nenhuma chave de credencial ou conteúdo de terminal foi encontrada. A revisão do caminho de logging não encontrou persistência do conteúdo interativo. Nenhuma senha ou ticket foi consultado ou exposto.
- Nenhuma configuração foi alterada nesta auditoria. A identidade e as capabilities efetivas do piloto permaneceram correspondentes; isso confirma o estado reportado pelo agente, não uma leitura integral do arquivo local de configuração.
- Flags efetivas de terminal assistido, ConPTY, browser e admin auth permaneceram habilitadas. A release `0.1.1.0-rc49.3` continuava pausada, rollout 0% e não obrigatória.
- `manage.py check` passou sem avisos. `manage.py check --deploy` reportou apenas os avisos preexistentes `security.W005` (HSTS includeSubDomains) e `security.W021` (HSTS preload); nenhuma configuração foi alterada. O relay não teve reinícios reportados.

### Conclusão e próxima homologação

Homologação funcional humana concluída para Terminal Assistido/ConPTY e Terminal Administrativo, incluindo autenticação/identidade, consentimento no modo assistido, prontidão, uso interativo confirmado pelo operador e encerramento. A limpeza de sessão e conexão foi confirmada do lado do NightOwl. A única evidência residual não disponível remotamente é uma inspeção de processos dentro do Windows após o fechamento; se esse nível de prova for obrigatório, o operador poderá confirmar no console da VM, sem abrir outra sessão NightOwl.

A frente de terminal remoto fica encerrada. Próxima frente: homologação do Gerenciador de Serviços Windows, começando por validar disponibilidade/read-only da consulta e o escopo/autorização do serviço de teste antes de qualquer ação mutável. Nenhuma ação de serviço foi executada nesta etapa.

## Addendum RC49.5 — Continuidade de sessão e auditoria

Em 14/12/2026 foi preparada a implementação RC49.5 para fechar a autorização temporária inline junto com sua sessão, preservar o terminal durante navegação e minimizar/restaurar a mesma sessão, e integrar as tentativas e sessões reais ao histórico de Ações e Jobs. Esta implementação não muda o resultado da homologação humana da RC49.4 nem afirma uma nova sessão de produção.

- Grants inline são vinculados ao `TerminalSession` específico e expirados de forma idempotente quando a tentativa/sessão termina, é cancelada, recusada, expira ou perde conexão. Grants administrativos independentes não são expirados por esse mecanismo; uma terminação tardia não afeta outra sessão. Uma nova conexão continua exigindo autenticação Windows no modo administrativo e consentimento do Tray no modo assistido.
- A identificação Windows é derivada do token/processo autenticado pelo agente. O backend compara SID, sessão Windows, integridade e elevação como campos de segurança; o nome de conta do token enriquece a identidade sem ser confundido com o usuário NightOwl. Não se usa texto do formulário como identidade autenticada.
- O histórico é uma projeção paginada/sanitizada de `TerminalSession` e `AuditEvent`, sem AgentJobs artificiais e sem persistir credenciais, tokens, comandos, entrada/saída ou clipboard.
- O terminal fica desacoplado da montagem das abas. Minimizar e restaurar mantém o mesmo WebSocket, ConPTY e estado visual; fechar com X encerra a sessão. Reload e fechamento da página não fazem reconexão automática.
- A alteração do agente em `RemoteTerminalTransport.cs` envia a identidade da conta obtida do token do processo ConPTY. O pacote RC49.5 assinado foi produzido e publicado, mas ainda não foi instalado no piloto; isso não equivale a uma nova homologação humana.

Validação antes da integração: Django direcionado, incluindo navegador real em loopback, **78 passaram e 2 foram ignorados**; testes frontend direcionados passaram; build Windows Release sem avisos/erros; harness ConPTY local real passou. `manage.py check`, `makemigrations --check --dry-run`, plano de migrations e `git diff --check` passaram. A migration aditiva `agents.0082_rc49_terminal_session_continuity_audit`, dependente de `0081_inline_terminal_authorization`, foi aplicada no deploy de 14/12/2026.

Integração/deploy concluídos: PR #118 integrada à main; SHA final `1665115fbf77e1a588df58e8241c1ceceecbc238` (árvore funcional igual ao HEAD aprovado `ccb0feca60afd02470602bb832849c987ee9eca4`). O backend foi atualizado e `agents.0082` aplicada; serviços e relay ficaram saudáveis. A RC49.5 `0.1.1.0-rc49.5` foi assinada com `nightowl-release-2026-02`, publicada no canal `development` e importada/validada: ZIP SHA-256 `8f94894f4cbb0c431138a152461bd8d04aa2586a9881e0c55a9bb572c6743fe0`, manifesto SHA-256 `56a8d369c493d36bab1bf67d2bf5fff942b33e0a1b1aef3d339c78ba57d68df3`, assinatura SHA-256 `d0bd80c4fcb1455eddf603ab1f96c04b47fa780e33a092d332237907df90632a`. A release permanece pausada, rollout `0%` e `mandatory=False`.

A tentativa de disponibilizar a atualização ao piloto foi verificada na interface autenticada. A release RC49.5 aparece como `Pausada (rollout) / bloqueada`, a elegibilidade informa que a release está pausada e o botão **Atualizar agente** fica desabilitado. A regra efetiva do backend impede despacho manual enquanto `rollout_paused=True`; nenhum job RC49.5 foi criado e nenhum endpoint foi atualizado. Para atualizar somente o piloto, é necessária decisão operacional explícita sobre uma liberação temporária (mantendo rollout 0%) ou uma exceção de produto oficialmente suportada; não contornar a pausa por SQL ou criação direta de job. A configuração desejada de release pausada foi preservada.

CI da PR #118: os checks de Django, PostgreSQL, contratos Windows, fluxos visuais e demais suites aplicáveis passaram, mas dois checks do workflow Enrollment Identity falharam. `Windows isolated browser comparison` falhou em `test_real_browser_real_pty_simulated_local_consent_click` com código de saída 1 e conteúdo do subprocesso oculto pelo sanitizador; o log confirma lançamento e limpeza do Chrome isolado, mas não revela a causa interna do smoke. `Windows .NET and terminal E2E` falhou no gate dependente porque `BROWSER_COMPARISON_RESULT=failure`. Esta pendência não foi corrigida neste fechamento operacional. A RC49.5 está publicada, mas a continuidade de sessão e o histórico ainda aguardam atualização do piloto e validação pós-atualização; a homologação humana RC49.4 não foi alterada nem reaberta nesta intervenção.

### Auditoria operacional final — 14/12/2026, 18:00 BRT

Consulta somente leitura do endpoint UUID `c97045f2-35ff-48f1-afa5-095173fbb3dd` / Machine ID `1eca4af2-4950-4a2d-9b9f-fa7010a62464` confirmou a identidade `CS-CVEL-0281`, online, heartbeat recente e agente/updater `0.1.1.0-rc49.3`. A release RC49.5 não foi aplicada ao piloto.

- Sessão assistida mais recente: `4f2bffd0-216c-4f1e-9cff-60ab4b0ba60d`, consentimento do Tray registrado, `ready` com SID autorizado, sessão Windows 2 e integridade Medium; encerrada às 09:45:45 BRT com estado `closed` e motivo `disconnected`.
- Sessão administrativa mais recente: `4ac17910-2a07-45fb-92bd-8d2e3b96eea1`, autenticação Windows aceita, token elevado/integridade High e SID autorizado registrados; encerrada às 15:07:03 BRT com estado `closed` e motivo `disconnected`.
- O banco reporta zero sessões em estados ativos. A porta local do relay não tinha conexões TCP estabelecidas na verificação; `nightowl-terminal.service`, backend, Nginx e PostgreSQL estavam ativos. `agents.0082_rc49_terminal_session_continuity_audit` consta aplicada.
- O registro do grant assistido está expirado desde 10:14:18 BRT. O grant administrativo, válido por desenho após a autenticação da sessão acima, expirou às 15:20:55 BRT. Ambos ainda têm o indicador histórico `enabled=True`, mas suas expirações já passaram; não são autorizações utilizáveis e não foram renovados. Isso não caracteriza grant ativo vazado.
- Os modelos de sessão não armazenam senha, comandos, entrada/saída ou clipboard. Eventos correlacionados registram modalidade, identidade e resultado sanitizado; nenhum conteúdo de terminal foi encontrado na projeção auditada.
- Não há sessão órfã no banco nem conexão abandonada observável no relay. A confirmação de ausência de processo ConPTY residual dentro do Windows permanece limitada: não existe telemetria remota independente para essa inspeção, e nenhuma nova sessão/comando foi aberto para investigá-la.

Resultado: a homologação humana já registrada permanece válida para ambos os modos, e a auditoria final confirmou encerramento no backend e relay. O resíduo de evidência de processo local é explicitamente uma limitação, não uma falha observada. Próxima homologação preparada: Gerenciador de Serviços Windows, começando por consulta somente leitura e conferência de escopo; nenhuma ação de serviço foi executada nesta rodada. A RC49.5 permanece publicada, `development`, pausada, rollout 0%, não obrigatória; nenhum job foi criado e nenhum endpoint foi atualizado.

### Atualização de CI e estado do piloto — 15/12/2026

O smoke browser/PTY da #118 falhava antes da instalação do pacote no piloto. A PR #119 alterou somente os testes: sincronização explícita do início e da saída tardia do comando, verificação de sessão ainda conectada durante a minimização e confirmação da saída após restaurar o xterm. Também registra o método CDP que expira e usa timeout de controle de 20 s; as asserções de comportamento não foram relaxadas. `chrome_not_found`/`chrome_not_configured` são rejeições verificadas em testes negativos; no runner positivo, Chrome 156 inicializou. A CI final `49434377954` passou 5/5, incluindo o browser isolado e o .NET/terminal E2E. A main passou a `2092a757dbab301fe72b9df9540cc3ad8bd64bfd`; o SHA de produção segue `1665115fbf77e1a588df58e8241c1ceceecbc238`, pois a PR não continha código de runtime. Portanto, não foi necessário novo deploy nem reconstrução/publicação do agente.

Consulta operacional read-only em 15/12: migration `agents.0082_rc49_terminal_session_continuity_audit` aplicada; serviços `nightowl.service`, `nightowl-terminal.service`, Nginx e PostgreSQL ativos; nenhuma conexão estabelecida no relay. RC49.5 permanece com assinatura válida e os hashes já registrados acima, sem republicação. O endpoint piloto continua identificado pelo UUID e Machine ID previstos, online com agente/updater RC49.3; heartbeat recente anuncia as três capabilities de terminal. Não há job de atualização RC49.5 nem sessão de terminal iniciada.

O botão de atualização continua bloqueado pelo contrato atual `release_paused`: a release RC49.5 está pausada, rollout 0%, não obrigatória, e a regra bloqueia inclusive a seleção manual explícita. A configuração foi preservada; não houve bypass, criação de job, deploy nem alteração de endpoint. Resultado: CI e artefato **GO**, mas atualização e homologação RC49.5 no piloto **NO-GO** enquanto a release permanecer pausada. Requer decisão de governança para autorizar uma exceção individual auditada sem rollout automático, ou despausar temporariamente mantendo rollout 0%. Nenhuma sessão real foi aberta; a homologação humana funcional já concluída para RC49.4 não é afetada.

## Frente A — Estado read-only das operações básicas (16/12/2026)

Consulta autenticada somente de leitura no backend implantado `0ce501e71a53b9cae2b39b951cc191deb84dc169`; nenhum job foi criado/despachado e nenhuma sondagem WinRM foi iniciada nesta rodada. Piloto confirmado por UUID `c97045f2-35ff-48f1-afa5-095173fbb3dd` e Machine ID `1eca4af2-4950-4a2d-9b9f-fa7010a62464`, hostname `CS-CVEL-0281`, online, agente/updater `0.1.1.0-rc49.5`, heartbeat `2026-12-16T11:56:06Z`.

- **GPUpdate:** capability `operational_action:gpupdate:1`, flag, permissão `agents.refresh_computer_policy` e escopo explícito para operador e endpoint estão confirmados; disponibilidade efetiva pela regra do backend: habilitada. O último job (`8157dde4-c3d8-4d01-8054-19fc760184db`, 08/12/2026 12:58:47Z) terminou `completed`, com `request_accepted=true` e `processing_confirmed=false`. Isso confirma aceitação da solicitação, não aplicação das GPOs.
- **Limpeza DNS:** capability `operational_action:flush_dns:1`, permissão `agents.change_agentmachine` e escopo explícito estão confirmados; disponibilidade efetiva: habilitada. O agente chama a API Windows `DnsFlushResolverCache` e só retorna sucesso se a chamada retornar verdadeiro. O job mais recente (`3ad62d15-d9e7-4251-8c3a-0052e0e59f96`, 15/11/2026 15:18:47Z) terminou `completed` com `success=true`; há outro resultado igual em 06/11. Nenhuma limpeza foi executada nesta rodada.
- **WinRM:** o operador tem acesso de observabilidade e o endpoint está ativo; não depende de capability do agente para a sondagem remota. A implementação exige FQDN associado a computador AD habilitado, SID válido, identidade NightOwl correspondente e IPv4/DNS confirmado antes de sondar TCP 5986 e WS-Man sobre HTTPS/TLS. O último registro (`2026-12-08T12:59:25Z`) terminou na pré-validação com `TARGET_NOT_ALLOWED`; TCP e WS-Man constam `not_checked`. Portanto, não prova falha de WinRM: a sondagem não chegou à rede. O código agregado não permite determinar qual pré-condição falhou; o vínculo AD/FQDN/SID precisa ser validado antes de novo teste. A sondagem não foi repetida.
- **Apresentação dos resultados:** GPUpdate é corretamente descrito nos Jobs e no detalhe como “Solicitação aceita; aplicação da política não confirmada”; o drawer também mantém `request_accepted` e `processing_confirmed`. DNS aparece com status `Concluído` e o drawer mostra o resultado sanitizado `success=true`, mas a linha resumida não identifica “cache DNS limpo”; é uma limitação menor de apresentação, sem perda do dado técnico. WinRM mostra TCP, WS-Man, autenticação, erro e horário no histórico e não sugere que uma pré-validação bloqueada tenha sido um teste de conexão.

**Homologação humana ainda necessária:** executar GPUpdate na página individual e verificar aplicação efetiva por evidência Windows, não pelo status do job; executar limpeza DNS e confirmar o resultado no drawer; validar a associação AD/DNS antes de clicar **Testar WinRM**. Essa sondagem WinRM é somente leitura da rede, mas grava registro de auditoria. **Reativar agente** é recuperação de endpoint offline e não deve ser usado como teste de conectividade. Não houve alteração funcional ou operação nesta rodada.
