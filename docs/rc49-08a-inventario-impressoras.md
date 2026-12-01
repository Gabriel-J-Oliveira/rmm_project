# RC49-08A — Inventário de impressoras

## Escopo

O incremento adiciona coleta tipada, somente leitura, de filas de impressão Windows pela fila de `AgentJob` existente. Não instala, remove, repara nem altera impressoras, drivers, portas, GPO ou Spooler; também não consulta documentos ou histórico de impressão e não envia páginas de teste.

## Contrato

- Job interno: `collect_printers`, schema 1, payload fechado `{schema_version, endpoint_machine_id}`.
- Capability: `collect_printer_inventory:1`, anunciada pelo agente somente se o tipo permanecer em `allowedJobTypes`.
- O pull exige jobs protocol v2, flag do backend, identidade atual única, endpoint ativo/online, capability recente e ausência de job conflitante.
- A atualização manual usa sessão autenticada, CSRF, permissões técnicas `view_agentmachine`, `view_agentjob` e `add_agentjob`, `request_id` idempotente e auditoria de criação.
- O resultado mantém `machine_id`, timestamp UTC, status de coleta, contexto, estado do Spooler e filas tipadas. O backend valida schema, identidade, unicidade, limites e campos antes de persistir.
- Limite inicial: até 200 filas e 48 KiB no agente; overflow é marcado como `partial` com `PRINTER_LIMIT_REACHED`, nunca apresentado como inventário completo.
- Persistência: `InventorySnapshot.raw_payload.collections.printer_inventory`; não é necessária migration. A associação segue o FK do snapshot e o `machine_id` é verificado no ACK e na leitura. Se a identidade atual divergir, a evidência anterior não é apresentada como atual.

## Estados e limites de contexto

`available`, `not_present`, `unavailable`, `partial` e `failed` são distintos. Falta de fila só é `not_present` após consulta bem-sucedida. Dados de driver/porta ausentes permanecem nulos com status próprio. O serviço roda em contexto de máquina: impressora padrão interativa fica `unavailable`, e origem GPO permanece `unknown` quando não comprovada. O coletor não infere servidor, fabricante ou origem pelo nome da fila.

## Ativação futura

`NIGHTOWL_PRINTER_INVENTORY_ENABLED` é `False` por padrão. Não há migration operacional, configuração de produção ou endpoint autorizado neste incremento. Agentes antigos sem `collect_printer_inventory:1` permanecem incompatíveis apenas com a consulta; não recebem job e continuam funcionando nos contratos anteriores. A coleta real exigirá uma release Windows assinada que contenha o executor.

## Próxima fase

08B poderá definir catálogo de perfis e escopo FollowMe com base em inventário observado. Endereços, fabricantes, servidores e topologia não são inferidos neste incremento. Nenhuma ação de instalação ou modificação de filas está incluída.
