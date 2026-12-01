# RC49-03C-P — Publishers Authenticode confiáveis

## Estado e escopo

Este incremento acrescenta à Central de Software a administração auditada de certificados públicos de publishers e a distribuição de políticas de confiança assinadas por endpoint. Ele prepara a autorização comum a operações MSI e EXE; sincronizar uma política **não** ativa, despacha nem aprova operações de software. A fase não distribui pacotes, não faz rollout e não publica agente.

A interface mantém as abas existentes e acrescenta **Publishers confiáveis**. Certificados cadastrados ficam em rascunho; aprovação do certificado, concessão de escopo e aprovação da concessão são atos explícitos, separados e auditados. O escopo é global ou uma seleção limitada a 100 endpoints, sempre fixada por UUID e `machine_id`. Não há correspondência por hostname, grupos genéricos ou grupos Stable.

## Persistência e migrations

- `SoftwarePublisherRecord` mantém o certificado público, fingerprint SHA-256, subject, issuer, serial, validade, estado, substituição e atores/horários.
- `SoftwarePublisherGrant` mantém publisher, escopo, operações MSI/EXE autorizadas, snapshots de identidade e histórico de aprovação/revogação.
- `SoftwarePublisherPolicyRevision` mantém envelope, assinatura, hash, sequência, validade, estado de aplicação e referência ao job. O conteúdo assinado é imutável; alterações de estado operacional permanecem registradas.
- Migration `0068_rc49_software_publisher_trust` depende da `0067_stable_target_already_current` da PR #87. Migration `0069_rc49_publisher_job_permission` acrescenta o tipo/permissionamento do job de sincronização e depende da 0068. A migration `0070_rc49_publisher_policy_reconcile_cursor` adiciona o cursor durável round-robin, depende da 0069 e evita starvation entre rodadas limitadas. Preservar a cadeia 0064–0070 ao sincronizar com a main.

## Certificado e política assinada

O cadastro aceita certificado público PEM/DER. O servidor exige EKU Code Signing e chave RSA de pelo menos 2048 bits ou curva elíptica de pelo menos 256 bits, e calcula o fingerprint; certificados e fingerprints duplicados são rejeitados. Isto identifica o certificado, mas não valida a assinatura Authenticode de um instalador. A chave de assinatura da política continua sendo RSA-PSS e é independente da chave pública do publisher.

A extração de certificados da tabela de certificados PE é apenas descoberta de candidatos, limitada em tamanho e quantidade. Ela não valida digest Authenticode, cadeia, timestamp, revogação ou confiança. O candidato aparece como não verificado e só pode iniciar cadastro em rascunho. MSI não tem extração de candidato implementada nesta fase. Nunca são armazenadas chaves privadas dos publishers.

O envelope usa JSON canônico, finalidade e domínio próprios (`nightowl.software-publisher-trust-policy`), hash SHA-256 e RSA-PSS-SHA256. A assinatura usa chave privada do backend identificada por configuração; a chave pública confiável do agente é separada das trust roots de releases NightOwl. A chave pública de política é provisionada pelo mecanismo confiável de uma release assinada do agente. O recurso embarcado atualmente está vazio, deliberadamente: nenhum root é inventado nem embutido neste incremento. Sem root confiável o agente não anuncia `software_publisher_policy_sync:1` e não pode aplicar a política.

### Provisionamento futuro das chaves de política

Antes de habilitar a sincronização, o administrador deve guardar a chave privada do backend em cofre de segredos aprovado, atribuir um `KEY_ID` estável, restringir leitura ao processo NightOwl e configurar `NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SIGNING_KEY_ID` e `NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM` no ambiente protegido. Em ambiente isolado, deve comprovar que a chave pública correspondente valida uma política sintética. A chave privada nunca deve entrar no repositório, pacote do agente, logs, tickets ou chat. Backup e rotação seguem o processo de chaves operacionais, mantendo compatibilidade de verificação até a nova âncora estar provisionada.

A âncora pública dedicada é incorporada ao recurso de trust roots por uma release Windows assinada pelo mecanismo oficial já confiado pelo updater. O pacote contém apenas chave pública e Key ID e deve passar verificações de assinatura, hash, upgrade e rollback. Não reutilizar trust roots das releases NightOwl nem pins locais de publishers. Provisionar a chave no servidor e distribuir a âncora ao agente são etapas coordenadas e separadas; somente após ambas podem ser avaliados heartbeat/capability e um piloto explicitamente escopado. Esta PR não gera chaves, altera a âncora nem publica agente.

Cada política inclui finalidade, UUID e `machine_id`, sequência monotônica, emissão/expiração, pins e operações exatas. A validade padrão é 24 horas e a renovação ocorre a cada 6 horas desde a emissão, deixando 18 horas de margem antes da expiração. As configurações canônicas `NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_VALIDITY_HOURS` e `NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_RENEWAL_HOURS` são limitadas (validade 1–24h, renovação 1–12h e menor que a validade). Os nomes anteriores sem `ITY`/`AL` continuam aceitos como fallback. Uma renovação sem mudança material não invalida operações pendentes enquanto a política já aplicada permanecer vigente e os pins continuarem autorizados.

## Sincronização e compatibilidade

O job interno tipado `sync_software_publisher_policy` corre pelo fluxo de AgentJob v2, autenticação/pull/ACK existente, com capability independente de MSI/EXE. A reconciliação usa `run_maintenance_tasks`, limitada por rodada pelo limite de endpoints examinado e jobs materializados; o cursor UUID persistente round-robin permite que endpoints após uma faixa offline, já sincronizada ou bloqueada sejam alcançados em rodadas seguintes. A recuperação de estados terminais de AgentJob também é limitada por rodada. Não cria timer ou scheduler paralelo. A tarefa existente de manutenção invoca o comando normalmente sem `--dry-run`; `run_maintenance_tasks --dry-run` encaminha o modo de simulação e não grava cursor, jobs ou revisões. A feature flag `NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED` é `False` por padrão. Aprovar ou revogar publisher/escopo não habilita a flag nem operação; revogação bloqueia novos despachos no backend imediatamente e marca a sincronização como pendente até heartbeat autenticado confirmar estado `current`, identidade, capability, sequência, hash e expiração da revisão exata.

Offline, heartbeat com identidade divergente, policy expirada/inválida, sequência/hash não correspondente ou alteração de escopo bloqueiam operação central. Uma identidade que tenha histórico de escopo central aprovado ou revogado não retorna silenciosamente ao fallback local, mesmo se nunca recebeu a primeira sincronização. Agentes antigos sem gestão central mantêm os pins locais legados até serem atribuídos/gerenciados centralmente; depois da atribuição, falha ou ausência da policy central é fail-closed.

O agente grava estado e watermark de sequência em arquivos distintos no diretório de configuração protegido, valida assinatura, finalidade, hash, identidade e expiração após reinício e rejeita replay/downgrade. A escrita falha fechada se houver corrupção ou estado incompleto. Heartbeats informam identidade, estado, sequência, hash e expiração efetivamente aplicados; só um heartbeat recente, autenticado pelo endpoint, com capability e versão compatíveis e estado explicitamente `current` pode reparar um ACK perdido. Cancelamento no pull, timeout, expiração ou falha terminal convergem o estado da revisão para cancelled/expired/failed, sem registrar aplicação presumida. Supersessão de um job ainda queued cancela tanto o job quanto a revisão; revisões sent continuam auditadas e qualquer ACK/heartbeat é reconciliado contra sua identidade e sequência exatas. O sistema não mata instaladores já iniciados por revogação; registra a alteração e reconcilia seus resultados.

O backend revalida status, identidade, capabilities, aprovação do pacote/perfil e grants na materialização, pull e acesso ao perfil/artefato. A resolução de pins é compartilhada entre MSI e EXE. Sincronização não concede capability de operação. Os contratos MSI v2, EXE v2 e jobs legados v1 permanecem separados; não há fallback local silencioso depois de o endpoint entrar no gerenciamento central.

## Controles operacionais

- Flag e chave de assinatura do backend não recebem valores ativadores no código. O operador deve provisionar a chave privada do backend em segredo protegido e a chave pública correspondente no agente assinado por mecanismo de confiança existente; não gerar ou rotacionar chaves automaticamente.
- A operação de sincronização manual é auditada e continua bloqueada pela flag/capability. A rotina recorrente existente só a executará se habilitada deliberadamente.
- Começar com grant explícito para endpoints de teste, validar heartbeat aplicado e revogação antes de considerar escopo global. Não incluir IDs de produção no código.
- Sincronizar a branch desta PR com a integração da PR #87 antes de integrar; validar as migrations desde 0064 em PostgreSQL isolado.
- A aprovação do certificado não é aprovação do pacote ou perfil e não demonstra análise antimalware. A integração Bitdefender e escopos dinâmicos/AD permanecem incrementos posteriores (incluindo RC49-04F).

## Verificações e limitações

Os testes cobrem contratos canônicos e assinatura, escopo/identidade, sequência/replay, expiração, revogação e ausência de fallback, endpoints/API/CSRF/permissões, extração de candidato PE sem alegar validação Authenticode, persistência do agente, concorrência PostgreSQL, fairness após 1.000+ endpoints bloqueados em rodadas limitadas, renovação no intervalo desde a emissão, ACK perdido reconciliado por heartbeat e transições terminais de jobs. A validação operacional requer release assinada do agente com root provisionado, configuração segura da chave de assinatura do servidor, PostgreSQL com cadeia 0064–0070 e homologação isolada. Nenhuma dessas condições significa autorização de ativar sincronização ou despacho em produção.

Fora do escopo: escopos AD/grupos, distribuição em massa, gerenciamento central de roots, extração de signer MSI, validação Authenticode efetiva no upload, intervenção em instalador em execução e ativação MSI/EXE.
