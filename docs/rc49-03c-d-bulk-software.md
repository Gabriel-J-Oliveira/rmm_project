# RC49-03C-D — Distribuição de software em massa

## Escopo

Este incremento acrescenta campanhas de software sobre o contrato de operação v2 existente. A campanha congela pacote, operação, seleção e identidade dos endpoints, aprovação, perfil, publisher, parâmetros de execução, operador e agenda. Ela não introduz outro executor, protocolo de transporte ou scheduler. Os jobs individuais continuam sendo `install_software` e usam o pull, ACK, download privado e journal já existentes.

A interface fica na aba **Distribuição** da Central de Software. A campanha só pode ser registrada depois de uma pré-validação assinada pelo servidor e confirmação explícita do operador. Os alvos são exibidos por páginas com elegibilidade individual; campanhas, tentativas, motivos e resultados são consultados com paginação. Não são inventados percentuais nem etapas de progresso que o agente não reporte.

## Persistência e contratos

A migration `agents.0071_rc49_software_deployment_campaigns` depende de `0070_rc49_publisher_policy_reconcile_cursor` e cria:

- `SoftwareDeploymentCampaign`: parâmetros imutáveis, snapshot do pacote, operador, autorização, seleção, horário, limites e estado administrativo.
- `SoftwareDeploymentTarget`: UUID e `machine_id` congelados, endpoint opcional, elegibilidade inicial, estado, tentativas e job corrente.
- `SoftwareDeploymentAttempt`: request ID, job e resultado de cada tentativa, sem sobrescrever o histórico anterior.
- `SoftwareDeploymentSchedulerState`: lock singleton do scheduler da frota.

A interface tipada `SoftwareCampaignRequest` e o serviço `create_authorized_software_campaign()` são a fronteira para a Central e para futura integração com Políticas de Execução. A criação exige a autorização já existente `agents.execute_softwarepackageoperation`; não exige um segundo aprovador. O serviço revalida a permissão mesmo em replays de request ID.

## Agendamento, limites e estados

Os limites configuráveis ficam em `config/settings.py` e são validados antes do processamento:

- Concorrência padrão por campanha: 5; mínimo 1 para piloto.
- Concorrência global máxima configurável: 25.
- Admissão máxima por rodada: 25.
- Prazo de espera offline: 7 dias.
- Até três retries adicionais, apenas para falha de download comprovadamente anterior à execução, com intervalos de 15 minutos, 1 hora e 4 horas.
- Fuso padrão: `America/Sao_Paulo`; os timestamps são persistidos com timezone em UTC.

A hora agendada ainda não vencida não materializa jobs. Endpoints offline não ocupam slots. A capacidade global contabiliza todos os `install_software` ativos, inclusive operações individuais, e o contrato existente impede um segundo job ativo no mesmo endpoint. Cada rodada usa o lock singleton; a seleção de campanhas considera `last_processed_at` para rodízio sob carga.

Pausa impede novos despachos e retira somente jobs ainda `queued` e nunca despachados. Um job materializado que não chegou ao agente permanece no histórico, mas não consome tentativa de execução. A contagem de execução aumenta somente quando um despacho efetivo é reconciliado. Se um retry materializado for retirado pela pausa, o timestamp do backoff comprovado é restaurado; a retomada não o antecipa. Cancelamento impede novas admissões, cancela jobs queued quando seguro e mantém jobs enviados/em execução sob acompanhamento até a confirmação terminal. O cancelamento solicitado pelo operador é distinguido de revogação de autorização. O cancelamento não encerra processos de instalação. Um job já enviado mantém a campanha em `cancel_requested` até ser reconciliado.

O token curto de pré-validação vincula também um hash canônico da prévia (alvos, identidades, elegibilidade, pacote e publishers); uma mudança entre prévia e confirmação exige nova confirmação. Endpoints inicialmente offline preservam os pins de publisher aprovados no escopo original e aguardam uma política assinada válida antes do despacho. Renovações sem remoção dos pins originalmente autorizados não invalidam a campanha; novos pins não passam a fazer parte da operação congelada.

O pull autenticado marca o `AgentJob` como enviado antes de a rodada do scheduler atualizar o alvo para `sent`. Perfil e artefato podem ser acessados nesse intervalo somente pelo mesmo job efetivamente despachado, com identidade, pacote, perfil, publisher e autorização revalidados. Uma pausa ou cancelamento posterior, ou o desligamento das flags de despacho, não revoga o acesso necessário ao job já enviado; essas flags bloqueiam novos despachos. Nenhum novo job pode ser despachado após a pausa, o cancelamento ou o desligamento das flags.

Retries são limitados a falha de download confirmada como anterior à execução e exigem recibo único, sem conflito, vinculado ao job, endpoint/machine_id, snapshot, hash e request ID. Essa prova é relida sob lock imediatamente antes de uma nova tentativa. Prova ausente, inconsistente ou conflitante exige intervenção; timeout, interrupção, perda de ACK e resultado ambíguo não são repetidos automaticamente. Sucesso exige evidência verificada pelo executor. Reboot pendente é terminal e apenas reportado. Reconciliação posterior de estado desejado usa apenas heartbeat de inventário fresco cuja identidade corresponde ao `machine_id` atual; atualmente isso é suportado para ProductCode MSI. A implementação não presume evidência equivalente para EXE, portanto mantém esses casos inconclusivos para intervenção.

## Scheduler e configuração segura

O comando `process_software_deployment_campaigns` foi acrescentado à rotina existente `run_maintenance_tasks`; nenhum serviço, cron ou timer paralelo foi criado. A inclusão permite que o invocador de manutenção existente avalie campanhas quando habilitado deliberadamente. O procedimento operacional real e a frequência do timer continuam sujeitos às units efetivas do ambiente.

Padrões fail-closed:

```text
NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=False
NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=False
NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=True
NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=False (valor existente preservado)
```

Dry-run lê e apresenta uma previsão limitada, sem escrita em campanha, alvos, tentativas ou jobs. Habilitar somente a flag de campanhas não habilita despacho. O pull e a validação imediatamente antes do envio revalidam flags, estado da campanha, endpoint/`machine_id`, pacote, perfil e publisher.

## Endpoints de operador

- `GET /software/campaigns/endpoints/`: endpoints ativos, pesquisa por hostname ou `machine_id`, páginas de 50; hostname serve só para apresentação/pesquisa, nunca para vincular identidade.
- `POST /software/campaigns/preview/`: pré-valida pacote/ação/alvos e retorna estado e motivo por endpoint, além de token assinado com validade curta.
- `POST /software/campaigns/create/`: exige token correspondente, confirmação explícita, request ID e motivo auditável; cria snapshots, mas não cria jobs.
- `GET /software/campaigns/`: campanhas paginadas.
- `GET /software/campaigns/<uuid>/`: alvos e tentativas paginados.
- `POST /software/campaigns/<uuid>/{pause,resume,cancel}/`: ações administrativas com motivo auditável.

Todas as rotas exigem sessão autenticada, usuário técnico ativo e permissão existente; mutações exigem CSRF. IDs não autorizados não expõem caminhos, URLs de artefato ou credenciais.

## Testes e evidências

Os testes cobrem flags desabilitadas e dry-run sem efeitos, preview assinado e mudança de elegibilidade antes da confirmação, replay idempotente, endpoint offline, limites de concorrência/admissão, ciclo completo campanha → scheduler → pull → perfil/artefato → ACK para MSI e EXE, retry limitado a recibo válido, revalidação do recibo antes do retry, preservação de backoff em pause/resume, timeout inconclusivo, identidade de inventário, revogação, cancelamento distinguido de pausa e múltiplas rodadas em coorte sintética de 1.000 endpoints. O gate PostgreSQL exercita concorrência entre pull, controles da campanha e scheduler, além da admissão com dois workers. A suíte existente de MSI, EXE e protocolo v1 permanece como regressão.

## Limitações e homologação

- O agente atual não oferece percentuais genéricos de progresso; a UI mostra estados e evidências realmente persistidos.
- Nenhum job real foi despachado. A habilitação depende de revisão, configuração controlada e homologação separada.
- Comportamento offline prolongado, reboot reportado e reconciliação operacional precisam ser observados em laboratório antes da ativação.
- O scheduler usa o invocador de manutenção existente; sua frequência e execução efetiva em cada ambiente devem ser confirmadas nas units reais.
- Não há segunda aprovação obrigatória nem distribuição por grupos organizacionais nesta fase.
- EXE/MSI, instalação/desinstalação e publishers continuam sujeitos aos contratos e aprovações individuais já existentes.
