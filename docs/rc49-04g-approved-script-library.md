# RC49-04G — Biblioteca de scripts aprovados

## Estado e escopo

A 04G adiciona uma biblioteca fechada de scripts de diagnóstico versionados. O código é mantido em `agents/approved_scripts/` e embarcado no pacote assinado do agente Windows. O dashboard não aceita upload nem edição de conteúdo. A migration `agents.0078_approved_script_library` registra metadados, governança e auditoria; o catálogo executável continua limitado às definições versionadas no código.

O gate `NIGHTOWL_APPROVED_SCRIPTS_ENABLED` permanece falso por padrão. O agente também exige `approvedScriptsEnabled` e uma entrada explícita `script_id:version` em `allowedScriptVersions`; capabilities só são anunciadas para versões embarcadas e autorizadas localmente. A implementação não habilita flags nem configura endpoints.

## Catálogo inicial

| ID / versão | Conteúdo | Parâmetros | Efeito |
| --- | --- | --- | --- |
| `environment_diagnostic` | Versão do PowerShell e horário UTC | Nenhum | Somente leitura |
| `connectivity_dns` v2 | Resolução DNS consultiva, com falha/indeterminação separadas de ausência confirmada | Hostname validado | Somente leitura |
| `domain_secure_channel` v2 | Associação ao domínio e canal seguro com status de coleta | Nenhum | Somente leitura |
| `printer_spooler` v2 | Estado do Spooler, inicialização e filas com status por consulta | Nenhum | Somente leitura |
| `storage_diagnostic` v2 | Volumes fixos com falha distinta de resultado vazio confirmado | Nenhum | Somente leitura |

As versões v1 desses quatro diagnósticos permanecem no catálogo histórico com seus bytes e hashes originais, mas são semeadas como revogadas: elas não distinguiam de forma confiável uma coleta malsucedida de ausência/zero. `environment_diagnostic` continua em v1. As versões v2 são recursos novos, imutáveis e embarcados; a aprovação de catálogo não habilita por si só a execução no agente.

Em todas as versões v2, o resultado inclui estado explícito de consulta. O backend e o agente validam a coerência entre esse estado e os valores: por exemplo, uma falha na contagem de filas retorna `queue_count: null`, enquanto `queue_count: 0` só é válido quando a consulta de filas concluiu. Falhas não são convertidas em resultados negativos conclusivos.

`NIGHTOWL_REVOKED_SCRIPT_VERSIONS` também é refletida no catálogo efetivo como `status=revoked`, `revoked=true` e `approved=false`, além de bloquear novas resoluções e execuções. Recibos históricos continuam usando a validação da versão congelada para não descartar resultados legítimos após a revogação.

As quatro definições adicionais são diagnósticos que não substituem as ações nativas já existentes. O DNS não recebe comandos, servidores remotos ou opções arbitrárias. Scripts posteriores exigem nova versão imutável e revisão explícita. Uma alteração de bytes muda o SHA-256 e invalida a referência anterior.

Cada execução é limitada pelo timeout e tamanho máximo do respectivo item (até 120 s para o diagnóstico de ambiente; até 60 s para os demais). O agente executa PowerShell 5.1 sem perfil, com ambiente do processo reduzido, sem herança de variáveis de ambiente do processo pai, sem processos filhos e com saída estruturada validada. O envelope de parâmetros é serializado e codificado como dados; nenhum valor é interpolado como comando. Conteúdo de stdout/stderr bruto não é devolvido ao painel.

O formulário aplica uma validação HTML compatível com o padrão `pattern` do navegador para impedir entradas DNS obviamente inválidas. A validação estrita por rótulos DNS continua obrigatória no backend e no agente; a checagem do navegador é somente uma ajuda de UX.

## Confiança e governança

O vínculo de confiança é `signed_agent_release_bundle`: o conteúdo no servidor e o recurso embarcado no agente devem coincidir com o hash aprovado e a versão distribuída pelo mecanismo confiável de release. A API de catálogo expõe metadados e hashes, nunca o conteúdo executável.

Permissões Django separadas:

- `agents.view_approvedscriptversion`: catálogo e histórico sanitizado.
- `agents.approve_approvedscriptversion`: aprovar uma versão pendente com justificativa.
- `agents.execute_approvedscriptversion`: iniciar execução manual autorizada.
- `agents.revoke_approvedscriptversion`: revogar versão aprovada com justificativa.

Aprovação e revogação são transacionais, registram ator, versão, hash e motivo em `AuditEvent`, e não aceitam conteúdo submetido pelo cliente. A revogação bloqueia novos pulls/inícios; recibos históricos legítimos ainda podem ser validados e persistidos. A migração instala somente entradas revisadas deste catálogo fechado e cria eventos de auditoria de seed. `ApprovedScriptVersion` impede edição de metadados de versão já registrados.

## Execução e políticas

A execução usa `run_approved_script` dentro de `AgentJob`/`operational_action`, incluindo a materialização existente, idempotência por endpoint, validação de identidade, capability, permissão e revalidação no pull/início. A API em lote aceita no máximo 50 endpoints por solicitação e mantém um job individual por endpoint; não cria campanha, scheduler ou fila paralelos. A interface central de scripts e o formulário do endpoint usam o mesmo catálogo e renderizador de schema.

O motor 04B pode referenciar apenas versões cujo registro e catálogo autorizam automação, e nesta entrega somente ações classificadas como `read_only` e marcadas `automation_approved`. Uma definição futura mutável não poderá ser executada em política só por existir no catálogo. Política, janela e permissões continuam sujeitas às validações existentes.

O histórico mostra endpoint, versão, estado, duração e resultado validado pelo schema. Resultado incompleto, excessivo ou divergente é rejeitado. A liberação de aprovação não cria jobs automaticamente. A criação do job tampouco significa que a execução foi concluída; a conclusão depende do resultado e ACK do agente.

## Rotas

- Página: `/approved-scripts/`.
- API de catálogo e governança: `GET/POST /api/agent/approved-scripts/`.
- Execução individual existente: endpoint de ação operacional, com `action_id=run_approved_script`.
- Execução limitada em múltiplos endpoints: `POST /api/agent/approved-scripts/execute/`.
- Pesquisa paginada por prefixo/nome do endpoint: `GET /api/agent/approved-scripts/endpoints/?q=...`.
- Histórico paginado: `GET /api/agent/approved-scripts/history/`.

As rotas usam sessão autenticada, RBAC e CSRF para mutações. Não há comando PowerShell livre, upload, caminho fornecido pelo operador, elevação administrativa, execução sob SYSTEM como requisito de autorização, alteração de serviços, limpeza ou instalação de atualizações neste incremento.

## Validação desta entrega

Testes Django cobrem integridade de bytes, schemas fechados, hash, versão, idempotência, RBAC, revogação no pull/início, recibos pós-revogação, ACK, limites de escopo e catálogo. O harness Windows executa os cinco scripts embarcados em PowerShell 5.1 local, com dados locais/sintéticos; isso não é homologação em endpoint NightOwl. A revisão visual desktop/mobile é feita pelos templates e CSS responsivos existentes, sem publicar ou habilitar a feature em produção.

## Limitações

- O conteúdo versionado e embarcado é a fonte executável; não há editor de scripts no dashboard.
- As definições iniciais são de leitura. Aprovação para automação não autoriza scripts futuros ou mutáveis.
- A capability só aparece após o pacote compatível do agente incluir a versão e a configuração local autorizá-la.
- Sem capability, permissão, flag de backend ou aprovação correspondente, a execução permanece indisponível.
- Esta entrega não altera produção, flags, releases, configurações de endpoints, nem executa jobs reais.
