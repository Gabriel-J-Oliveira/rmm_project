# RC49-04F — Escopos dinâmicos por Active Directory

## Estado e limites

Este incremento adiciona escopos de computadores AD às Políticas Inteligentes da 04B. O caminho de execução continua sendo o `process_job_automations` existente, com `AutomationDefinition`, `AutomationOccurrence` e `AgentJob`. Não cria scheduler, fila nem executor paralelo. A biblioteca de scripts não faz parte deste incremento.

A descoberta AD permanece desabilitada por padrão (`AD_COMPUTER_DISCOVERY_ENABLED=False`). Nenhuma política ou ação é ativada por esta mudança. A migration `agents.0077_rc49_ad_computer_policy_scopes` depende de `agents.0076_rc49_printer_policy_campaigns`.

## Seletores

Uma revisão de política congela `scope_spec` com inclusões e exclusões por domínio, OU, grupo de computadores e endpoint selecionado manualmente. Sub-OUs e grupos aninhados são opções explícitas, separadas para inclusão e exclusão, e começam desativadas; domínio continua abrangendo seus objetos descendentes. Os grupos são identificados pelo par objectGUID/objectSID. Os endpoints manuais são UUIDs completos. O catálogo não usa `ADGroupMembership` de usuários.

Os seletores são combinados por união dentro de cada lado; exclusões prevalecem sobre qualquer inclusão. Um escopo AD pode ser salvo sem membros atualmente vinculados. Isso representa zero alvos observados, não uma frota vazia em termos absolutos nem cobertura de 100%. O domínio e a OU base configurada continuam disponíveis no catálogo quando o snapshot não contém computadores, permitindo a entrada de membros futuros.

Para usar um objeto AD numa política, um administrador com `agents.manage_adcomputerscopebinding` cria um vínculo auditado entre o par GUID/SID e um endpoint NightOwl. A operação exige o UUID e Machine ID esperados e uma justificativa. Reatribuições e desvínculos preservam os registros anteriores como inativos; hostname/FQDN sozinho nunca estabelece identidade. Antes de resolver um membro, o sistema revalida o vínculo ativo, UUID, Machine ID único, identidade do endpoint, estado do objeto e domínio.

## Snapshots e sincronização

Configurações:

- `AD_COMPUTER_SCOPE_SYNC_INTERVAL_MINUTES=15` por padrão.
- `AD_COMPUTER_SCOPE_MAX_AGE_MINUTES=30` por padrão e limite máximo de 30 minutos.
- O intervalo não pode exceder a validade máxima.
- A descoberta e o transporte LDAP seguro existentes precisam estar habilitados e configurados.

O runner compartilhado sincroniza quando há política ativa com seletor AD e a sincronização está devida. O ciclo enumera computadores e o catálogo de grupos do domínio por paginação, incluindo grupos vazios. Preserva o `primaryGroupID`, associações diretas multivaloradas e a expansão aninhada por objectGUID/objectSID, com detecção de ciclos. A associação primária precisa resolver a um grupo com identidade estável. A resposta AD que usa atributos `memberOf;range=...`, paginação ausente/inválida, limite de resultados antes do fim, falha de consulta, identidade ausente, ciclo ou limite de duração produz estado `incomplete`; nunca é interpretada como ausência de associação, não substitui o último snapshot completo e bloqueia seu uso mutável até uma sincronização completa. Snapshots completos, incluindo computadores e catálogo de grupos, são imutáveis; somente o indicador `active` muda ao publicar um sucessor.

Antes da inclusão, o resolvedor exclui objetos AD desabilitados, servidores, OUs/grupos classificados como laboratório e endpoints piloto. Também exclui endpoints inativos/terminais, em quarentena, associados a grupos locais `servers`, `critical`, `lab`, `laboratory`, `pilot` ou `virtual-machines`, reportados como servidor/VM, ou sem evidência atual e correspondente de `machine_type` workstation/notebook/desktop no heartbeat. A identidade da máquina deve corresponder ao Machine ID atual; classificação ausente ou ambígua falha fechada. A correspondência não usa hostname/FQDN como prova de vínculo.

Uma alteração de configuração LDAP invalida o hash do snapshot e força nova leitura. Grupos são expandidos com limites de consultas e duração, dentro do lease do estado de sincronização. Os grupos precisam aparecer no catálogo completo para serem selecionáveis.

Para diagnóstico inicial sem gravação no banco:

```powershell
python manage.py sync_ad_computer_scopes
```

O comando acima consulta LDAP de forma somente leitura e retorna quantidade e digest das identidades, sem persistir o snapshot. Para bootstrap operacional explícito do snapshot, sob o processo autorizado de mudança:

```powershell
python manage.py sync_ad_computer_scopes --apply
```

`--force` exige `--apply` e ignora o intervalo. A API de catálogo é somente leitura; não dispara LDAP nem altera estado. A revisão/uso de uma política continua falhando fechado se o snapshot estiver vencido ou se a tentativa mais recente tiver sido incompleta.

## Prévia, materialização e despacho

A prévia usa o mesmo resolvedor que cria ocorrências e informa o ID/horário/expiração do snapshot, número de alvos e computadores AD sem vínculo. Ela não cria ocorrências nem jobs.

Na criação da ocorrência, o snapshot contém a revisão, seletores, ação/versão, parâmetros, janela, operador e identidade AD vinculada observada. A campanha não congela uma lista AD como autorização permanente: a ocorrência usa o snapshot completo válido do momento, mas o pull revalida o escopo atual, o mesmo objeto GUID/SID, a identidade do endpoint, permissões originais, ação/capability e demais contratos da 04B. Perda de vínculo, membro removido ou identidade divergente bloqueia o despacho. Um escopo AD incompleto não permite fallback silencioso para a última leitura.

As campanhas de impressão 08E usam o mesmo resolvedor: a coorte, identidade AD e snapshot completos são congelados na janela da ocorrência e vinculados à campanha 08D, mas o gate do pull revalida o GUID/SID, o vínculo ativo e o UUID/Machine ID antes de autorizar a criação/entrega do `AgentJob`. A integração reutiliza o executor e as auditorias de campanha existentes; não cria caminho de despacho paralelo.

Políticas recorrentes com escopo inicialmente sem alvos continuam agendadas. Quando o runner observar membros vinculados e elegíveis numa avaliação posterior, materializa as ocorrências pela definição existente. Idempotência e unicidade seguem as chaves de ocorrência já usadas pelo runner. Endpoints offline e condições não atendidas continuam sujeitos à janela e às configurações da política.

## APIs e interface

- `GET /jobs/automations/policies/scope-catalog/`: catálogo atual de domínios, OUs, grupos e computadores, somente com permissão de visualização de políticas.
- `POST /jobs/automations/policies/scope-bindings/`: vincular ou desvincular identidades; requer autenticação, CSRF, permissão específica, Machine ID, GUID/SID e justificativa.
- A API de políticas aceita `scope_spec`; `endpoint_ids` deve corresponder exatamente aos membros manuais do seletor.

A tela de automações preserva as políticas existentes e inclui seletores AD, opções explícitas de sub-OU/grupo aninhado, exclusões e vínculo auditado. Antes de vincular, o operador confirma em diálogo o GUID/SID do objeto AD, UUID/Machine ID do endpoint, motivo e eventuais vínculos conflitantes a substituir. A API exige confirmação explícita, justificativa, autorização específica e o conjunto exato dos IDs conflitantes; a operação e as identidades substituídas são auditadas e o histórico anterior permanece inativo, não apagado. Snapshot vencido/incompleto desabilita o uso do catálogo AD; políticas manuais sem seleção AD permanecem disponíveis. O usuário recebe motivo de indisponibilidade em vez de fallback de identidade.

## Validação

Testes cobrem GUID/SID, paginação de computadores e grupos, grupos vazios, associações primárias/diretas/aninhadas e multivaloradas, respostas AD incompletas/ranged e ciclos, seleção explícita de OU/sub-OU/grupos aninhados, exclusão de servidores/VMs/laboratório/protegidos/classificação desconhecida, vínculo/unvínculo e reatribuição auditados, confirmação UUID/Machine ID, snapshot imutável, falha de sincronização, validade, escopo inicialmente vazio, inclusão posterior, prévia, política/revisão congelada, revalidação no despacho, RBAC e resolução sintética de mais de 1.000 endpoints com número de queries limitado e sem N+1.

O teste de agregação horária da telemetria usa timestamp UTC fixo para não cruzar a fronteira durante a execução. Há regressão separada que confirma dois buckets horários quando as amostras realmente atravessam uma fronteira. Nenhuma alteração à lógica operacional de telemetria foi necessária.

Nenhuma operação LDAP de produção, mudança operacional, execução de política ou job real foi feita durante o desenvolvimento.
