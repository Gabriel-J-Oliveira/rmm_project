# RC49 — Preparação da primeira publicação piloto

Data da revisão: 07/12/2026
Main de código avaliada: `fe6b1ac918a049428e43052fa26d16025bf366f6` (inclui o merge Harness Engineering #106).
Este documento é um plano e um registro de evidências. **Não autoriza deploy, migration operacional, alteração de flags, publicação/rollout de agente ou operação em endpoint.**

## Conclusão executiva

**NO-GO para a publicação piloto nesta coleta.** A versão exata do backend e dos agentes atualmente instalados não foi verificada em runtime. A versão candidata do agente precisa de consulta read-only ao catálogo Django. O environment protegido do GitHub não tem os cinco secrets usados pelo workflow e não tem as variáveis SSH_HOST/SSH_USER; esta estação também não tem configuração local do publisher. Portanto não executei `ValidateOnly` nem `DryRun`.

A regra operacional é preservar todas as funcionalidades já homologadas. Em particular, não desligar nem redefinir `NIGHTOWL_TERMINAL_ENABLED`, ConPTY/browser, `NIGHTOWL_SERVICE_COLLECTION_ENABLED` ou a allowlist UUID de consulta de serviços. Os defaults `False` no código são defaults para instalações novas, não instrução para sobrescrever o ambiente existente. O deploy deverá capturar os valores efetivos por processo antes e confirmar os mesmos após o corte; nenhum `.env` será substituído pelo `.env.example`.

## 1. Estado do código, backend e agente

- SHA candidato do backend/código: `fe6b1ac918a049428e43052fa26d16025bf366f6`.
- O merge #106 preservou as alterações de Harness Engineering: 21 arquivos adicionados/modificados no merge, incluindo `AGENTS.md`, `.agents/`, workflow/documentação e ajustes em testes. Nenhuma dessas alterações foi revertida.
- O último handoff canônico disponível registrava runtime RC48/48.1, mas é datado de 27/11 e não fornece SHA efetivamente carregado por processo. Não houve consulta ao host nesta preparação. **Backend atualmente implantado: SHA desconhecido; RC48/48.1 é apenas o último estado informado, não comprovação atual.**
- O catálogo público contém artefatos `0.1.1.0-rc48` e `0.1.1.0-rc49`, ambos em `development`, assinados pelo identificador `nightowl-release-2026-02`. Os manifestos publicados declaram, respectivamente, os commits `3afda56812f27f1a9bff47a0ac474326a24a1202` e `a6cc50a26356e52d48d7e969a8a037d18d69e1d8`. As assinaturas dos manifestos foram verificadas com a chave pública correspondente ao bundle público publicado; isso não comprova instalação em endpoint nem substitui a validação de confiança do runner.
- Comparado ao commit-fonte do artefato RC49 (`a6cc50a`), a main atual inclui mudanças posteriores no agente e no instalador, incluindo ações nativas aprovadas, Windows Update, limpeza de disco, reinício, inventário/operações de impressão, sincronização de publishers e biblioteca de scripts. Assim, o artefato RC49 existente não é o pacote completo do código atual. A próxima versão **candidata** é `0.1.1.0-rc50`; o endpoint público `/releases/0.1.1.0-rc50/version.json` retorna 404, porém isso não prova ausência no catálogo `AgentRelease`. Consultar o catálogo Django somente para leitura antes de usar esse identificador; não sobrescrever versão registrada.
- Versão de agente instalada no piloto/frota: **não verificada**. Manifesto público não é evidência de versão instalada. Obter relatório de heartbeat/inventário por UUID e machine_id e confirmar no endpoint antes de atualizar.

## 2. PR #86 e documentação

A PR #86 estava aberta e baseada em `97a5f61518edf9d686f21dc84a23488f7dcb4770`, com conflitos contra a main atual em `docs/deploy-RC49.md`, `docs/nightowl-visao-produto-roadmap-rc49.md` e `docs/rc49-07-stable-desktop-rollout.md`. A reconciliação preserva a versão atual desses documentos da main; os handoffs de 27/11 permanecem snapshots históricos. Este plano passa a ser a referência operacional atual para a primeira publicação piloto e não reescreve os registros históricos.

## 3. Migrations e backend

A main tem a migration `agents.0078_approved_script_library`, dependente de `agents.0077_rc49_ad_computer_policy_scopes`. O código contém a cadeia até 0078; **não foi possível confirmar quais migrations estão aplicadas em produção**, pois nenhum diagnóstico foi executado no host. O plano não presume que todas estejam pendentes nem que todas estejam aplicadas.

Na janela autorizada, primeiro executar o diagnóstico read-only no contexto efetivo do backend e comparar `showmigrations`/`migrate --plan`. Aplicar somente migrations realmente pendentes, em ordem, após backup/proteção normal e confirmação de compatibilidade. Não fazer downgrade automático no rollback: restaurar código/estáticos anteriores mantendo schema avançado, salvo decisão específica do responsável pelo banco.

Comando read-only já implementado para a futura janela:

```bash
sudo -u nightowl /opt/nightowl/.venv/bin/python3.13 manage.py diagnose_rc49_runtime
sudo -u nightowl /opt/nightowl/.venv/bin/python3.13 manage.py showmigrations
sudo -u nightowl /opt/nightowl/.venv/bin/python3.13 manage.py migrate --plan
sudo -u nightowl /opt/nightowl/.venv/bin/python3.13 manage.py check
```

O diagnóstico de flags representa somente o processo em que o comando roda. Repetir em contextos autorizados para HTTP, ASGI e timer, sem ler `.env`, secrets, `systemctl show Environment` ou `/proc/*/environ`.

### Sequência proposta, somente após autorização de deploy

1. Congelar `fe6b1ac...` como candidato de código e identificar o SHA realmente ativo no host. Preservar `/opt/nightowl/certs/`, venv, mídia, logs e arquivos locais não rastreados; não usar `git clean`/reset destrutivo.
2. Capturar status, versions, units, flags efetivas, allowlists, jobs ativos, sessões ConPTY e estado do timer. Preservar as configurações atuais integralmente.
3. Usar o procedimento normal de backup já existente e registrar validação/checksum/localização protegida; a aplicação de migrations continua condicionada ao estado encontrado e à autorização da janela.
4. Preparar checkout e `collectstatic` em staging. Promover templates/CSS/JS como conjunto consistente, sem misturar versões. Não usar `collectstatic --clear`, `chown -R` ou `chmod -R`; observar especialmente `staticfiles/vendor/xterm`. O inventário de hashes e escrita efetiva em staging são obrigatórios.
5. Planejar migrações após `migrate --plan`, sem executar até autorização. Rodar `check` e verificar schema compatível.
6. Coordenar um corte HTTP/ASGI: verificar sessões ConPTY e jobs ativos, combinar o timer de manutenção com o responsável sem parar/alterar timer sem autorização, parar/reiniciar somente os componentes necessários em sequência coordenada, preservar a unit do terminal remoto habilitada e restaurá-la imediatamente. A configuração funcional não será desabilitada; pode haver a interrupção breve inevitável da sessão durante restart, que requer janela e aviso.
7. Promover código e estáticos integralmente, iniciar os serviços com configuração anterior preservada e validar health/auth, páginas/API, static hashes/cache, WebSocket do terminal assistido e consulta autorizada de serviços Windows.
8. Comparar flags pós-deploy por processo às capturas pré-deploy. Qualquer diferença em recursos já homologados é abortar/recuperar antes de abrir o tráfego operacional.

### Smoke e critérios objetivos de abortar

- Backend: `manage.py check`, health HTTP autenticado, login/RBAC e APIs esperadas.
- Banco: migrações no estado planejado, consultas básicas e ausência de erros de integridade.
- Estáticos: recursos completos do SHA candidato, HTTP 200/MIME/hash/cache; sem mistura de manifestos ou sidecars.
- Terminal: configuração efetiva preservada, sessão ConPTY/browser pode abrir/fechar em homologação autorizada e relay sem erro. Sem desabilitar terminal para facilitar o deploy.
- Serviços Windows: flag e allowlist existentes preservadas; heartbeat/capability atual confirmados. Não ampliar allowlist nem disparar consulta sem autorização operacional.
- Abort imediato: perda de health, migration inesperada, diferença de flags/grants, falha de static write/hash, terminal indisponível após restart, comportamento de API incompatível, job em estado ambíguo ou identidade piloto não resolvida.

## 4. Assinatura e distribuição do agente

Workflow oficial: `.github/workflows/nightowl-agent-release.yml`, runner `windows-2025`, environment protegido `nightowl-release`. O fluxo correto é primeiro `ValidateOnly=true`, `DryRun=false`, `SkipTests=false`; só após passar e confirmar versão no catálogo, repetir com `ValidateOnly=false`, `DryRun=true`, `SkipTests=false`, canal `development`. O segundo fluxo constrói/testa/assina/valida localmente no runner e, por ser DryRun, não deve fazer upload SSH nem importar release no Django. O fluxo normal de publicação não será usado.

### Estado verificado sem ler valores secretos

- Environment existe; possui regra de aprovação obrigatória e branch policy customizada. O revisor configurado é o proprietário, então a aprovação de environment precisa ocorrer na execução autorizada.
- Variables presentes: `NIGHTOWL_RELEASE_SIGNING_KEY_ID`, `NIGHTOWL_RELEASE_SSH_PORT`, `NIGHTOWL_RELEASE_REMOTE_PROJECT_PATH`, `NIGHTOWL_RELEASE_PUBLIC_BASE_URL`. O Key ID registrado coincide com `nightowl-release-2026-02`; porta e caminho/base URL correspondem aos valores documentados.
- Variables ausentes: `NIGHTOWL_RELEASE_SSH_HOST`, `NIGHTOWL_RELEASE_SSH_USER`.
- Nenhum dos cinco Environment Secrets requeridos está cadastrado: `NIGHTOWL_RELEASE_SIGNING_KEY_XML_B64`, `NIGHTOWL_RELEASE_TRUSTED_PUBLIC_KEYS_JSON_B64`, `NIGHTOWL_RELEASE_TRUST_ROOTS_JSON_B64`, `NIGHTOWL_RELEASE_SSH_PRIVATE_KEY_B64`, `NIGHTOWL_RELEASE_SSH_KNOWN_HOSTS_B64`.
- Esta estação não tem `%USERPROFILE%\.nightowl\release-publisher.json` nem as variáveis locais de caminho da chave/bundles. Não procurei ou exportei material privado.
- O bundle público e os manifestos RC48/RC49 estão disponíveis, e ambos os manifestos validam criptograficamente com `nightowl-release-2026-02`. O endpoint público direto para `release-trust-roots.json` retornou 404; não foi possível verificar independentemente a cadeia root→bundle nessa superfície pública. O histórico informa que a chave original e o DryRun RC48 foram validados anteriormente em `218526a8`; isso é evidência histórica e não substitui a configuração atual do environment.

**Bloqueio:** faltam todos os secrets do environment e SSH host/user, e a estação não oferece publisher local. Administrador precisa provisionar, no environment protegido, os artefatos originais já existentes e autorizados, conferir a cadeia com a chave raiz confiável, preencher host/user a partir da configuração operacional real e preservar a aprovação do environment. Não enviar segredos no chat, não criar/rotacionar chave e não enfraquecer aprovação. Após isso, repetir apenas a checagem de presença/metadados e solicitar autorização de execução do ValidateOnly/DryRun.

## 5. Piloto de endpoint e continuidade de funcionalidades

A preparação não muda configurações. O endpoint anteriormente indicado como `CS-CVEL-0281` possui histórico de registros homônimos com identidades diferentes; os valores antigos `c97045f2-35ff-48f1-afa5-095173fbb3dd` e `1eca4af2-4950-4a2d-9b9f-fa7010a62464` não foram revalidados neste turno. Não selecionar por hostname. Antes de habilitar qualquer função nova, operador deve confirmar um único UUID + machine_id e reconciliar a ambiguidade por evidência atual.

Para uma habilitação futura de piloto, registrar uma matriz por módulo: flag específica, UUID allowlist de um único endpoint, capability recente, permissão/RBAC, identidade e procedimento de revogação. A allowlist de `collect_services_paged:2` permanece a existente; não zerar, ampliar, nem recriar sem captura prévia. Manter terminal remoto assistido e consulta de serviços Windows conforme o estado operacional homologado, sem reaplicar os defaults `False` do código. Novos despachos/software, publishers, impressoras, Windows Update, limpeza, reinício, políticas e scripts são avaliados cada qual com sua autorização, não por uma ativação global.

## 6. Checklist de homologação e recuperação

1. Conferir UUID, machine_id, versão e capabilities do endpoint no heartbeat atual; bloquear se ambíguo, offline ou divergente.
2. Verificar canal `development`, assinatura válida, updater compatível e configuração local preservada. Não atualizar nessa etapa.
3. Após autorização de release, validar o pacote RC50 em VM isolada: update in-place, preservação de config, capabilities, logs, rollback do agente e reinício do serviço; sem comandos/instalação até etapa operacional autorizada.
4. Confirmar regressão do terminal assistido (sem habilitar admin auth), consulta de serviços paginada, telemetria e inventário; testar cada nova operação separadamente com allowlist e escopo piloto.
5. Exercitar as funções novas somente em laboratório: scripts aprovados, políticas, campanha, Windows Update, limpeza, reboot intent, software MSI/EXE e impressão; conferir auditoria, idempotência, rejeição offline/identidade inválida e revogação.
6. Observar logs/health e eventos sem enviar telemetria real a providers externos; interromper novas admissões em caso de erro sistêmico, sem encerrar cegamente instaladores já iniciados.
7. Recuperação backend: código e assets anteriores como uma unidade, mantendo as migrations aplicadas e as flags/grants anteriores. Não restaurar backup ou fazer downgrade do schema automaticamente.
8. Recuperação do agente piloto: usar updater/rollback assinado e suportado, preservando config. Não reverter para artefato cuja confiança não esteja válida.

## GO / NO-GO atual

| Frente | Estado | Bloqueio / próximo passo |
|---|---|---|
| Código backend | Preparação possível | `fe6b1ac...` identificado; SHA implantado e migrations aplicadas não verificados em runtime |
| Agente Windows | NO-GO para build DryRun atual | Workflow sem secrets de assinatura/trust/SSH e sem SSH host/user; versão RC50 ainda requer consulta ao catálogo |
| Piloto | NO-GO operacional | Identidade CS-CVEL-0281 precisa reconciliação atual; nenhuma configuração/capability de runtime foi consultada |
| Continuidade | Obrigatória | Preservar terminal remoto e consulta de serviços Windows conforme valores homologados; não alterar flags, grants ou allowlists existentes |
| Produção | NO-GO para execução neste documento | Nenhum deploy, migration, alteração de configuração ou endpoint foi tocado |

Referências: [deploy-RC49](deploy-RC49.md), [Estabilização pré-publicação](rc49-estabilizacao-pre-publicacao.md), [roadmap RC49](nightowl-visao-produto-roadmap-rc49.md), [publicação do agente](nightowl_agent_release_publishing.md), [CI de releases](nightowl_agent_release_ci.md), [confiança de release](nightowl_agent_release_trust.md).


### Comandos de conferência adicionais para a janela autorizada

Confirmar o registro da versão, sem alterar o catálogo:

```bash
sudo -u nightowl /opt/nightowl/.venv/bin/python3.13 manage.py shell -c "from agents.models import AgentRelease; print(list(AgentRelease.objects.filter(version='0.1.1.0-rc50').values('version','channel','status')))"
```

Somente se o catálogo confirmar ausência, o SHA `main` continuar sendo o alvo autorizado e o environment estiver completo, o operador poderá disparar manualmente o workflow oficial. Estes comandos **não foram executados**:

```powershell
gh workflow run .github/workflows/nightowl-agent-release.yml --ref main `
  -f version=0.1.1.0-rc50 -f channel=development `
  -f validate_only=true -f dry_run=false -f skip_tests=false
# Após ValidateOnly aprovado e aprovação do environment:
gh workflow run .github/workflows/nightowl-agent-release.yml --ref main `
  -f version=0.1.1.0-rc50 -f channel=development `
  -f validate_only=false -f dry_run=true -f skip_tests=false
```

Para a janela backend, os comandos de leitura acima precedem qualquer ação. A execução efetiva de `migrate` e `collectstatic` deve usar o checkout, settings, usuário, storage e caminho de staging validados; o comando de produção não deve ser improvisado a partir deste documento. Depois de confirmar as units e a topologia reais, a reinicialização coordenada prevista é de `nightowl.service` e `nightowl-terminal.service`. Reiniciar pode desconectar uma sessão durante o corte, portanto drenar/avisar primeiro; não desabilitar persistentemente a funcionalidade nem alterar seu estado configurado.

### Flags e escopo de um endpoint

A tabela abaixo descreve nomes e defaults de código, não valores atuais dos processos. Esses valores efetivos não foram lidos no servidor. Na janela, capturar antes e depois, sem mostrar segredos:

| Área | Configuração do código | Preparação do piloto |
|---|---|---|
| Terminal remoto assistido | `NIGHTOWL_TERMINAL_ENABLED`, `NIGHTOWL_TERMINAL_CONPTY_ENABLED`, `NIGHTOWL_TERMINAL_BROWSER_ENABLED` (defaults `False`) | Preservar exatamente os valores homologados e grants. Não desligar como efeito colateral de deploy. `NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED` é independente e não deve ser ligado por esta publicação. |
| Consulta de serviços | `NIGHTOWL_SERVICE_COLLECTION_ENABLED` (`False`) + `NIGHTOWL_SERVICE_COLLECTION_ALLOWED_ENDPOINT_IDS` (lista vazia) | Manter o valor homologado e a allowlist atual sem zerar nem ampliar. Capability `collect_services_paged:2`, UUID/machine_id e RBAC devem continuar validados. |
| Patrimônio automático | `NIGHTOWL_AUTOMATIC_ASSETS_ENABLED` (`True`) | Preservar o valor efetivo já aprovado; não editar nem fazer cadastro em massa manualmente nesta janela. |
| Ações novas por endpoint | `NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED` + allowlist; `NIGHTOWL_DISK_CLEANUP_ENABLED` + allowlist; `NIGHTOWL_WINDOWS_RESTART_ENABLED` + allowlist | Defaults são `False` e allowlists vazias. Se homologadas, incluir somente UUID revalidado; manter cada ação isolada e autorizada. Não ativar funções fora do roteiro aprovado. |
| Impressoras | `NIGHTOWL_PRINTER_INVENTORY_ENABLED`, `NIGHTOWL_PRINTER_OPERATIONS_ENABLED` + allowlist; flags separadas de campanhas/políticas | Defaults `False`; piloto único por UUID e permissões existentes. Não confundir leitura com mutação. |
| Software e scripts | `NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED`, flags de campanhas/sync de publisher e `NIGHTOWL_APPROVED_SCRIPTS_ENABLED` | Defaults de despacho/sync `False`; não ativar globalmente. Exigir pacote/perfil/publisher aprovado, capability e alvo explícito. |
| Políticas e Stable | `NIGHTOWL_JOB_AUTOMATIONS_ENABLED`, flags de rollout/Stable | Defaults `False`; manter valores atuais e não iniciar campanhas em massa como parte da atualização. |

A estação piloto histórica não é elegível até resolver a ambiguidade por identidade atual; não preencher allowlist usando nome de host. Para qualquer módulo cuja autorização por endpoint não esteja demonstrada no backend, a decisão segura é deixá-lo fora do piloto, sem mexer nos módulos já homologados.

### Comandos operacionais que permanecem condicionados

Estes são exemplos de passos **somente para uma janela aprovada**, não foram executados. Primeiro revisar a saída real de `migrate --plan` e o backup/proteção normal; então aplicar somente se houver migrations pendentes e autorização:

```bash
sudo -u nightowl /opt/nightowl/.venv/bin/python3.13 manage.py migrate --noinput
sudo -u nightowl /opt/nightowl/.venv/bin/python3.13 manage.py collectstatic --noinput
sudo systemctl restart nightowl.service
sudo systemctl restart nightowl-terminal.service
```

`collectstatic` acima só é aceitável após validar o plano de staging/promoção de assets e o espaço/ACL efetivos. As units devem ser confirmadas com `systemctl cat/status` e processos/cgroups antes de usar esses nomes. Não habilitar a unit/timer `nightowl-job-automation` nesta publicação sem autorização separada; a integração do código não provisiona sua execução em produção.

