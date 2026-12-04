# RC49-04F — Escopos dinâmicos por Active Directory

## Estado e limites

Este incremento adiciona escopos de computadores AD às Políticas Inteligentes da 04B. O caminho de execução continua sendo o `process_job_automations` existente, com `AutomationDefinition`, `AutomationOccurrence` e `AgentJob`. Não cria scheduler, fila nem executor paralelo. A biblioteca de scripts não faz parte deste incremento.

A descoberta AD permanece desabilitada por padrão (`AD_COMPUTER_DISCOVERY_ENABLED=False`). Nenhuma política ou ação é ativada por esta mudança. A migration da feature é `agents.0077_rc49_ad_computer_policy_scopes`; a `0076` está reservada a outra frente e a dependência precisa ser revalidada se ela for integrada antes desta PR.

## Seletores

Uma revisão de política congela `scope_spec` com inclusões e exclusões por domínio, OU/sub-OU, grupo de computadores e endpoint selecionado manualmente. Os grupos são identificados pelo par objectGUID/objectSID. Os endpoints manuais são UUIDs completos. O catálogo não usa `ADGroupMembership` de usuários.

Os seletores são combinados por união dentro de cada lado; exclusões prevalecem sobre qualquer inclusão. Um escopo AD pode ser salvo sem membros atualmente vinculados. Isso representa zero alvos observados, não uma frota vazia em termos absolutos nem cobertura de 100%. O domínio e a OU base configurada continuam disponíveis no catálogo quando o snapshot não contém computadores, permitindo a entrada de membros futuros.

Para usar um objeto AD numa política, um administrador com `agents.manage_adcomputerscopebinding` cria um vínculo auditado entre o par GUID/SID e um endpoint NightOwl. A operação exige o UUID e Machine ID esperados e uma justificativa. Reatribuições e desvínculos preservam os registros anteriores como inativos; hostname/FQDN sozinho nunca estabelece identidade. Antes de resolver um membro, o sistema revalida o vínculo ativo, UUID, Machine ID único, identidade do endpoint, estado do objeto e domínio.

## Snapshots e sincronização

Configurações:

- `AD_COMPUTER_SCOPE_SYNC_INTERVAL_MINUTES=15` por padrão.
- `AD_COMPUTER_SCOPE_MAX_AGE_MINUTES=30` por padrão e limite máximo de 30 minutos.
- O intervalo não pode exceder a validade máxima.
- A descoberta e o transporte LDAP seguro existentes precisam estar habilitados e configurados.

O runner compartilhado sincroniza quando há política ativa com seletor AD e a sincronização está devida. O ciclo enumera computadores por paginação e expande grupos de computadores selecionados e seus ancestrais. Leituras incompletas, limite de resultados atingido antes do fim da paginação, falha de consulta, identidade ausente, ciclo ou limite de duração produzem estado `incomplete`; não substituem o último snapshot completo e bloqueiam o seu uso mutável até uma sincronização completa. Snapshots completos são imutáveis; somente o indicador `active` muda ao publicar um sucessor.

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

Políticas recorrentes com escopo inicialmente sem alvos continuam agendadas. Quando o runner observar membros vinculados e elegíveis numa avaliação posterior, materializa as ocorrências pela definição existente. Idempotência e unicidade seguem as chaves de ocorrência já usadas pelo runner. Endpoints offline e condições não atendidas continuam sujeitos à janela e às configurações da política.

## APIs e interface

- `GET /jobs/automations/policies/scope-catalog/`: catálogo atual de domínios, OUs, grupos e computadores, somente com permissão de visualização de políticas.
- `POST /jobs/automations/policies/scope-bindings/`: vincular ou desvincular identidades; requer autenticação, CSRF, permissão específica, Machine ID, GUID/SID e justificativa.
- A API de políticas aceita `scope_spec`; `endpoint_ids` deve corresponder exatamente aos membros manuais do seletor.

A tela de automações preserva as políticas existentes e inclui seletores AD, exclusões e vínculo auditado. Snapshot vencido/incompleto desabilita o uso do catálogo AD; políticas manuais sem seleção AD permanecem disponíveis. O usuário recebe motivo de indisponibilidade em vez de fallback de identidade.

## Validação

Testes cobrem GUID/SID, paginação completa, grupos aninhados e ciclos, OU/sub-OU, exclusões, vínculo/unvínculo auditados, associação UUID/Machine ID, snapshot imutável, falha de sincronização, validade, escopo inicialmente vazio, inclusão posterior, prévia, política/revisão congelada, revalidação no despacho e RBAC.

Nenhuma operação LDAP de produção, mudança operacional, execução de política ou job real foi feita durante o desenvolvimento.
