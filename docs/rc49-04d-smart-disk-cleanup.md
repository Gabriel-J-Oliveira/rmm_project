# RC49-04D — Limpeza de disco inteligente

## Escopo do incremento

Este incremento adiciona a ação nativa `disk_cleanup:1`, usando `AgentJob` e o executor de ações operacionais existente. Não cria fila, scheduler, modelo ou migration. As flags ficam fechadas por padrão e a allowlist nasce vazia.

Categorias implementadas, limitadas a raízes conhecidas do Windows:

- `windows_temp`: arquivos dentro de `%WINDIR%\Temp`.
- `user_temp`: `AppData\Local\Temp` de perfis registrados em `ProfileList`, somente sob a raiz canônica `Users` do volume.
- `wer_reports`: `ReportArchive` e `ReportQueue` do Windows Error Reporting.
- `crash_dumps`: arquivos em `Windows\Minidump` e `Windows\MEMORY.DMP`.

Delivery Optimization e Lixeira não são anunciados: a implementação atual não tem mecanismo confiável que produza manifesto por item com idade, limite, identidade e revalidação exata antes da exclusão. Também ficam fora do escopo Downloads, documentos, dados de aplicativos, WinSxS, pontos de restauração e cache do Windows Update.

## Contrato e proteção

Parâmetros: categorias fechadas, idade mínima de 1 a 3650 dias (padrão 15), limite de 1 byte a 10 GiB (padrão 1 GiB) e letra de volume fixa. Não são aceitos caminhos nem comandos.

A prévia é um `AgentJob` sem mutação. Seu manifesto de até 200 itens registra identificador de arquivo derivado do handle, categoria, tamanho e `LastWriteTime`; o digest vincula endpoint/machine ID, job, parâmetros e itens. A prévia vence em 30 minutos e pertence ao mesmo endpoint e operador. O botão de execução exige confirmação explícita e `agents.change_agentmachine`.

O agente converte todos os FILETIME por `DateTime.FromFileTimeUtc`; arquivos exatamente no limite de idade são elegíveis. Antes e durante a descoberta, valida cada componente do caminho desde a raiz do volume com `OPEN_REPARSE_POINT`. Perfis precisam ser filhos diretos de `Users`; junctions/reparse points intermediários e destinos fora da raiz confiável são rejeitados. Arquivos com hard links são ignorados.

Imediatamente antes da exclusão, o agente reabre o objeto sem compartilhar escrita/exclusão e revalida volume/serial, identidade, tamanho, idade e caminho final. A remoção é feita pelo handle; arquivos alterados, em uso, inacessíveis ou fora do escopo são registrados como ignorados, sem alteração de ACL nem tentativa de tomar propriedade. A API recalcula o digest, limita os bytes totais, valida categorias e confere coerência dos totais, estados e resultados de política.

Prévia e resultado distinguem `discovery_status` completo/incompleto e o estado por categoria: elegível, sem arquivos elegíveis, indisponível, raiz inacessível, descoberta incompleta ou limite atingido. Falta de raiz não é apresentada como prova de ausência de arquivos. Limites de leitura e quantidade são reportados como estimativa parcial, nunca como inventário completo.

Uma operação manual ou por política bloqueia novas mutações de limpeza enquanto existe job ativo ou resultado sem reconciliação válida/conflitante. `bytes_removed` mede o tamanho lógico dos arquivos cuja exclusão foi confirmada; `free_space_delta_bytes` mede separadamente a mudança de espaço livre e pode diferir por atividade concorrente.

Políticas usam somente `IntelligentExecutionPolicy` e o scheduler existente. O agente revalida as condições locais antes de começar e antes de cada arquivo. Se a condição mudar antes de qualquer remoção, a ocorrência segue o tratamento configurado de espera/ignorar. Após remoção parcial, o resultado parcial é preservado e não é convertido em uma ocorrência de espera que esconderia a mutação. Se timeout/cancelamento ocorrer após uma ou mais exclusões, o agente retorna um resultado `partial` com `execution_state=cancelled_after_partial`, itens removidos e itens ainda não processados; o executor mantém a propriedade da execução até esse resultado tardio e a barreira de reconciliação continua ativa.

## Configuração futura

```dotenv
NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=false
NIGHTOWL_DISK_CLEANUP_ENABLED=false
NIGHTOWL_DISK_CLEANUP_ALLOWED_ENDPOINT_IDS=
```

Para qualquer habilitação futura, a allowlist deve conter apenas UUIDs explicitamente autorizados, e o heartbeat precisa anunciar `disk_cleanup:1`. Operadores precisam de permissão de leitura/job para prévia e `agents.change_agentmachine` para confirmar exclusões. Não há autorização de produção nesta PR.

## Reconciliação

Falha, timeout, interrupção, expiração, cancelamento ou recibo conflitante após despacho bloqueiam a próxima mutação até reconciliação. Jobs e recibos históricos não são apagados. Resultado `result_unknown` é evidência válida de incerteza, mas não resolve a barreira. Nenhum retry automático de limpeza é implementado.

## Validação prevista

- Testes Django: esquema fechado, flags/allowlist/capability, ownership e validade da prévia, digest/manifests, confirmação, idempotência e bloqueio de resultado inconclusivo.
- PostgreSQL: mesma solicitação concorrente produz um único job.
- Windows: arquivos sintéticos recentes, antigos e exatamente no limite; lock/escrita concorrente, substituição e alteração de idade após prévia, junction intermediária, hard link, destino fora da raiz autorizada, caminho arbitrário rejeitado, capability e timeout/cancelamento com evidência parcial.
- Navegador: prévia, confirmação, resultado, escaping, viewport desktop/mobile e captura visual.

Os testes utilizam somente dados sintéticos locais/CI. A PR não remove arquivos de endpoints, ativa flags, modifica produção nem publica agente.
