# RC49.9 — Correções operacionais

## Scans Windows Update reais

Consulta somente leitura ao histórico de `CS-CVEL-0281` (`c97045f2-35ff-48f1-afa5-095173fbb3dd`, Machine ID `1eca4af2-4950-4a2d-9b9f-fa7010a62464`) encontrou duas scans concluídas: `29080c05-5f3a-42b0-a7ca-5419df3e7a6e`, executada pelo agente RC49.8 em 23/12/2026 13:31 UTC (91,423 s), e `b6abbb19-360c-4aaa-be4f-c1b2a720b451`, pelo agente RC49.1 em 08/12/2026 13:03 UTC (56,455 s). Ambas registram `available_updates_error=windows_update_source_unavailable`; a resposta também contém `available_updates=[]`. Esse erro impede que a lista vazia seja interpretada como “nenhuma atualização disponível” e a prévia de instalação recusa o resultado. A scan mais recente antecede a atualização do piloto para RC49.9.

O backend e o agente anteriores não persistiram estágio, `ResultCode` ou HRESULT. Portanto, os registros provam falha na consulta Windows Update Agent API, mas não distinguem indisponibilidade da origem/WSUS/GPO de falha de COM ou pesquisa. Não há evidência suficiente para atribuir uma causa de origem específica. A correção acrescenta estágio limitado (`session_creation`, `searcher_creation`, `searcher_configuration`, `search`, `result_validation`, `result_enumeration` ou `update_mapping`) e, quando fornecidos pelo WUA/COM, apenas `ResultCode` e HRESULT hexadecimal. Mensagens de exceção, URLs e credenciais não são persistidas. A compatibilidade do código `windows_update_source_unavailable` é mantida.

Para confirmar a causa local da CS-CVEL-0281, será necessário executar uma nova scan com agente instrumentado e ler esses campos no resultado. A mudança no agente exige uma nova versão; nenhuma versão foi publicada nesta tarefa.

## Controle de serviços

O agente recusava executáveis em `%WINDIR%` exceto a combinação literal `Spooler` + `System32\spoolsv.exe`. Isso bloqueava serviços legítimos próprios com binário em `System32` mesmo quando não eram serviços protegidos. A regra agora aceita caminhos canônicos sob `System32` sem exceção nominal. Permanecem: nomes protegidos e serviços NightOwl bloqueados, somente `Win32OwnProcess`, serviço não launch-protected, volume fixo, sem argumentos no `ImagePath`, sem reparse points e igualdade entre caminho configurado e caminho final do handle. Não houve ação de serviço em endpoint real.

## GPUpdate

O executor usava `Process.WaitForExit()` sem o token do job, apesar do limite de job de 600 segundos e de `gpupdate.exe /wait:540`. O cancelamento/timeout podia deixar o processo ativo. Agora GPUpdate usa o executor de processo supervisionado, recebe o token, aguarda e encerra a árvore ao cancelar. Exit code 0 continua sendo evidência de processamento concluído; exit code não zero permanece `processing_confirmed=false`, preserva o número e `gpupdate_nonzero_exit`, e a interface mostra esse código. Nenhum GPUpdate real foi executado.

## Resultados da homologação RC49.9

O operador confirmou GPUpdate (código 0, processamento confirmado), flush DNS, inventário, Windows Update e `connectivity_dns` aprovados na CS-CVEL-0207. O job real de reinício do Spooler `c63213af-e061-44b4-bc17-72de51f5fceb` foi consultado em produção, sem alteração: está `failed`, endpoint `8f18e58b-9abb-4017-bfb1-2fe1bfb9528e`, machine ID `315b643d-6ae6-481e-9f53-5113f5e066cf`, agente RC49.9. O resultado persistido contém apenas `admin_native_outcome_unconfirmed`; não preserva exceção ou etapa nativa. Portanto não é possível afirmar retrospectivamente se falhou na consulta de proteção, validação de caminho, acesso ao serviço, dependências ou start/stop. A alteração acrescenta etapa fechada e código Win32 numérico quando disponível, sem gravar mensagem livre. O próximo teste no Windows real deverá revelar a primeira etapa que falha; nenhuma operação de serviço foi repetida nesta revisão.

## Limpeza e reinicialização na interface

A prévia do disk cleanup chegava como `final.result`, que não inclui o ID do `AgentJob`; a execução tentava ler `preview.job_id` e enviava um identificador vazio. A interface agora conserva separadamente o `created.job_id` retornado pelo POST da prévia e o usa no POST de execução. O teste visual remove o `job_id` artificial do resultado e confirma que a execução envia exatamente o ID retornado pela API. Um teste Django adicional cobre o POST real de execução, entrega do job ao agente de teste e recibo `completed` com a mesma prévia/digest.

A reinicialização estava sendo renderizada em “Manutenção”, e também podia aparecer na lista genérica de ações. Foi movida para “Ações críticas”, mantendo confirmação explícita e a disponibilidade especializada já devolvida pelo catálogo, que valida `windows_restart:1`, elegibilidade do endpoint e autorização; não há allowlist individual nova.

## E2E do Chrome

O check `Windows .NET and terminal E2E` falhou em `Network.setCookie` com `cdp_timeout` durante a inicialização fria do Chrome; o log contém diagnósticos `chrome_not_found` apenas nos controles negativos intencionais. A configuração do Chrome para o teste principal estava presente e a comparação isolada passou. O timeout configurável do cliente CDP foi elevado para 45 s somente no smoke de terminal, mantendo o limite externo e sem alterar comportamento de produção. O check deve ser confirmado no novo HEAD.

Na rodada seguinte, o E2E Windows/terminal passou. Os dois gates restantes de Enrollment Identity falharam porque testes estáticos ainda esperavam o botão de reboot na categoria Manutenção e o payload de `operationalActions` anterior ao catálogo nativo. As expectativas foram alinhadas à renderização atual em Ações críticas e ao contrato `nativeActions`; ambas as regressões passaram localmente.

## Validação

- `dotnet run --project NightOwl.Agent.Windows.Tests -c Release`: passou.
- Regressões .NET focadas de diagnóstico Windows Update e ações administrativas: passaram.
- `scripts/Invoke-NightOwlValidation.ps1` com `agents.test_administrative_actions`: 10 testes passaram; `check` e `makemigrations --check --dry-run` passaram.
- Mesmo runner com `agents.test_windows_update`: 9 testes passaram; `check` e `makemigrations --check --dry-run` passaram.
- Testes frontend `test_gpupdate_result.cjs`, `test_endpoint_detail_jobs_static.js` e `test_endpoint_operational_actions.cjs`: passaram.
- `git diff --check`: passou.

Sem migrations, deploy, execução de ações em endpoint ou publicação de agente. A homologação visual/funcional da RC49.9 segue em andamento; qualquer próxima release aguarda seus resultados.
