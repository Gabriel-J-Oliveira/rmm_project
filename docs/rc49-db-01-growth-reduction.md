# RC49 DB-01 — Redução de crescimento desnecessário do PostgreSQL

## Escopo e estado

Este incremento reduz novos registros repetitivos nos produtores de auditoria e acrescenta uma medição diária somente leitura. Não apaga nem altera linhas históricas, não compacta tabelas, não cria índices e não particiona dados. Não há migration.

A `main` de origem após a integração da PR #121 é `e5d2751f5c6296104b1fc0d44e66bb9b298ccbc3`.

## Evidência do volume atual

Coleta somente leitura no PostgreSQL de produção, com agregação limitada a intervalos de tempo e `statement_timeout` local:

- `InventorySnapshot`: aproximadamente 551.608 linhas vivas; 16,68 GiB totais — heap 0,51 GiB, índices 0,07 GiB e TOAST 15,92 GiB.
- `AuditEvent`: aproximadamente 17.768.007 linhas vivas; 8,76 GiB totais — heap 4,63 GiB, índices 4,13 GiB e TOAST residual.
- Os snapshots têm cerca de 95% do tamanho no TOAST. O código de ingestão mantém projeções estruturadas e `raw_payload`, que também preserva proveniência, inventário anterior e campos consumidos por autorização, identidade, políticas e interface. O payload não foi removido.
- Nos 7 dias consultados, abrangendo 8 datas UTC por cruzar meia-noite e incluir o dia corrente parcial, foram contados 1.079.908 eventos de auditoria e 38.200 snapshots.
- Uma consulta adicional de 24 horas, limitada por `statement_timeout` de 8 segundos, contou **140.631 eventos `job.pull_requested`, todos com `jobs_returned=0`**.
- O código de `AgentJobsPullView` é o único produtor de `job.pull_requested`; não foi encontrado consumidor de negócio desse tipo específico. A comunicação/estado online segue sendo observada pelos heartbeats (`AgentMachine.last_seen_at`). Despachos efetivos continuam com auditoria própria.

Os contadores de atividade e I/O do PostgreSQL são cumulativos e não possuem horário de reset conhecido. Não foram usados como taxa atual.

## Correções dos produtores

### Pull de jobs

Agora o pull vazio retorna normalmente, mas não cria um `AuditEvent`. Se houver job entregue, a trilha de `job.pull_requested` continua disponível junto dos eventos de despacho. Permanecem inalterados os eventos de despacho efetivo, início, resultado, falha, ACK, timeout e reconciliação.

O teste confirma que a consulta vazia não cria registro; o pull com job continua gerando os eventos associados. A contagem de produção indica uma redução observável potencial de 140.631 linhas de auditoria por dia, além das entradas de índices. O total real pós-publicação deve ser medido pelo relatório diário; não se presume economia fixa em bytes.

### Atualizações de alertas

O estado atual de `EndpointAlert` continua sendo atualizado. Para o histórico `AlertEvent`/`AuditEvent`, mudanças apenas nos contadores de relógio `age_seconds` e `offline_for_seconds` não criam um novo `alert.updated`. Severidade, título, descrição, limiar, leitura, versão, timestamp de evidência e demais metadados continuam compondo a comparação e gerando histórico quando mudam.

Alertas criados, reabertos, resolvidos, reconhecidos e mudanças materiais continuam auditados. A alteração não muda a decisão de disparo, recuperação, histerese ou severidade.

### Snapshots e eventos de software

Não foi feita deduplicação de `InventorySnapshot`: `raw_payload` é lido por vários consumidores e contém evidência que não existe nas colunas projetadas. Heartbeats leves herdam o inventário anterior e uma lista vazia num heartbeat leve não limpa software válido. Para coletas que trazem estado explícito, resultados `partial`, `failed` ou `unknown` agora preservam a última projeção completa e registram a tentativa/estado; `available` permite que uma lista vazia completa remova os itens anteriores. Coletores antigos sem estado explícito conservam seu comportamento anterior. Isso reduz oscilações causadas por coleta incompleta sem alterar o protocolo Windows. Os eventos `software.installed`/`software.removed` seguem a comparação de inventários aceitos, com `from_snapshot_id` e `to_snapshot_id`; versão tem evento separado. Eles representam diferença observada entre inventários, não confirmação direta de uma instalação.

## Métricas diárias

O comando `manage.py report_database_growth --hours 24` emite uma linha JSON `nightowl.database_growth.v1` contendo:

- volume por categoria e tipo de `AuditEvent`;
- contagem total de snapshots recebidos na janela;
- tamanho total, heap, índices e TOAST, além das estimativas de linhas vivas/mortas para as duas tabelas (quando executado em PostgreSQL).
- duração observada de cada consulta.

Cada SQL fica protegido por `statement_timeout` PostgreSQL, padrão de 5 segundos e intervalo configurável validado de 100 a 30.000 ms. A consulta de snapshots usa somente `received_at` e `COUNT(*)`; não extrai `snapshot_source` nem percorre `raw_payload`, evitando detoast/descompressão JSONB na rotina diária. As queries de eventos usam o índice temporal e agregam por `event_type`. O output mede cada consulta, e a primeira execução manual deve ser observada antes de habilitar a unit diária. Em SQLite, o relatório de tamanho por relação não está disponível.

Foram adicionadas units systemd de serviço e timer diários para encaminhar a linha ao journal. São apenas artefatos versionados: **não foram instalados nem habilitados em produção**. O relatório não lê os payloads completos, não contém identidade de endpoint e usa janela de no máximo sete dias.

## Medição e aceite de desempenho

- A redução de inserts de `job.pull_requested` vazio é determinística no teste e tem baseline de produção de 140.631/dia.
- A deduplicação de auditoria preserva a escrita do estado atual e reduz apenas duas tabelas históricas para diferenças exclusivamente de relógio.
- Os testes direcionados incluem pull vazio/efetivo, heartbeat e software, alertas com apenas idade alterada, mudança de severidade e nova evidência, além do relatório de crescimento.
- A duração da manutenção precisa continuar abaixo de 60 segundos em produção. Este incremento não altera o motor de alertas; o valor pós-publicação deve ser conferido nos ciclos naturais existentes, sem mudar timer, retenção, índices ou dados. O benchmark sintético não substitui essa medição operacional.

## Proposta separada: retenção, compactação e arquivamento

Não implementar nesta PR. As durações exatas dependem de decisão do operador e dos requisitos de auditoria aplicáveis.

1. **Separar classes.** Manter o estado operacional atual e snapshots recentes em armazenamento quente. Manter eventos de segurança, identidade, autorização, lifecycle, mudanças materiais, dispatch e resultado consultáveis como auditoria. Eventos de polling de rotina devem ser agregados como métricas, não expandidos em linhas de auditoria.
2. **Arquivar em lotes imutáveis.** Exportar registros por período para formato fiel e comprimido (`JSONL.zst`), criptografado, com manifesto contendo schema, faixa temporal, contagem, IDs, versão do exportador e SHA-256. O banco conserva metadados e referência ao lote para consulta/restauração.
3. **Validar antes de compactar.** Fazer exportação em dry-run, comparar contagens e hashes, restaurar uma amostra em ambiente isolado, provar leitura pelas telas e serviços históricos e manter cópia redundante. Só depois de aprovar prazos, consumidores e recuperação se avalia retirar payload bruto antigo da tabela quente. A camada arquivada continua disponível.
4. **Inventário.** Preservar a projeção atual necessária à frota e o payload completo para identidade, capacidades, políticas e rastreabilidade. Arquivar o payload de snapshots não atuais depois do prazo quente aprovado, mantendo `endpoint UUID`, `machine_id` observado, timestamps original/recebido, fonte, provenance e digest. Não gerar snapshots por heartbeat sem mudança nem compactar identidades divergentes como se fossem iguais.
5. **Auditoria.** Preservar eventos relevantes e estados de jobs/recibos. Só reduzir detalhes de alta frequência depois de mapear leitores e demonstrar que contadores agregados cobrem consultas operacionais. O archive deve ser pesquisável por endpoint, período, categoria e ID do evento.
6. **Particionamento posterior.** Não particionar agora: `AuditEvent` tem PK, FKs para endpoint/alerta e consultas relacionadas. Particionar requer desenho de chaves, constraints e migração compatível com a aplicação. Arquivamento lógico deve ser ensaiado primeiro.

Critérios para uma etapa posterior: retenção aprovada por classe, exportação íntegra, restauração demonstrada, consultas históricas preservadas, métricas de bytes/dia antes/depois, janela de rollback e aprovação explícita antes de qualquer remoção no banco.
