# RC49 — Acesso operacional permanente

## Decisão

As funcionalidades manuais homologadas são autorizadas centralmente pelo RBAC `agents.use_homologated_operations`. Os fluxos manuais não dependem de flags Django de piloto, allowlists por endpoint ou grants temporários. Chamadas diretas continuam passando por RBAC, identidade única, estado online, capability real recente, validação de parâmetros, auditoria e proteções do executor.

As flags de automação e campanha continuam separadas e desabilitadas por padrão. Uma autorização manual não habilita rollout, scheduler, política recorrente ou campanha.

## Agente Windows

A migração local de configuração v9 aplica-se a instalações RC49.5+ que executarem o agente atualizado. Ela também corrige instalações que já gravaram a versão 8. O instalador e o início do agente preservam Machine ID, token, URLs, telemetria e propriedades não relacionadas, enquanto habilitam os tipos de job e capabilities homologadas do catálogo fechado (scripts versionados, Windows Update, limpeza, reinício e impressoras incluídos). A configuração de serviços não contém allowlist por nome; backend e agente mantêm a proteção de serviços críticos. GPUpdate permanece uma operação fixa, sem aceitar comandos.

Capabilities de terminal são anunciadas pelo código e pelos modos efetivamente suportados, não por SID ou SessionId cadastrado para um piloto. No modo assistido, o Tray deve aprovar a sessão interativa e o serviço reabre o token WTS correspondente, comparando SID, logon ID, SessionId e fatos de segurança antes de criar ConPTY e durante a sessão. Conta administrativa, SYSTEM, integridade elevada ou privilégios perigosos não podem aprovar o modo assistido. O modo administrativo permanece separado e exige credenciais Windows reais e token administrativo validado.

## Operação e limites

- Agentes RC49.5 antigos não aprendem a migração v9 por heartbeat remoto. Devem receber o pacote compatível pelo fluxo autorizado de atualização/reparação; não existe mutação remota do arquivo de configuração pelo backend. Portanto, um deploy somente do backend não pode habilitar capabilities que o agente ainda não anuncia.
- Um endpoint só fica disponível após heartbeat recente confirmar a capability executável. O backend não fabrica capabilities.
- Operadores sem a permissão central permanecem bloqueados tanto na interface quanto nas APIs.
- A configuração padrão não muda permissões Django, canais, grupos de release, rollout, flags de automação ou estado de distribuição.
- A configuração local continua vinculada à identidade e não pode alterar Machine ID ou token durante upgrade, reparação ou reinstalação.

## Evidência dos pilotos

Na última verificação read-only registrada em `docs/estado-operacional.md`, o endpoint CS-CVEL-0281 anunciava capabilities de terminal e serviços, enquanto o CS-CVEL-0207 não anunciava as capabilities operacionais no heartbeat RC49.5. Assim, o bloqueio do 0207 é compatibilidade/configuração local antiga refletida por ausência de capability; o backend deve continuar recusando despacho até receber heartbeat real atualizado. Não há nesta entrega evidência de que a migração v9 já tenha sido instalada nos pilotos.

## Evidências necessárias na homologação

Após atualização manual de cada endpoint aprovado, confirmar Machine ID e UUID, agente/updater, heartbeat/capabilities, estado dos serviços NightOwl, disponibilidade API/frontend e auditoria. Testes mutáveis de serviço devem conferir o estado inicial e restaurá-lo; terminal assistido continua dependendo do consentimento humano pelo Tray. Não usar comandos ou credenciais sensíveis no histórico.
