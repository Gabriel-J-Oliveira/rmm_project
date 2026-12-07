# RC49-07B-4 — Painel de Cobertura Stable

## Escopo e origem dos dados

O painel é uma aba de `/agent-rollouts/`; a visão convencional de campanhas e seus controles permanecem disponíveis. A projeção é somente leitura e usa os snapshots de campanhas/rodadas e os targets/tentativas persistidos. Não consulta o parque inteiro como inventário em tempo real e não executa discovery, reconciliação, despacho ou criação de jobs.

Para cada UUID de endpoint e release, um target com elegibilidade aprovada tem precedência. Na ausência dele, prevalece a observação mais recente das rodadas (`evaluated_at`, sequência e ID). Snapshots não são somados. Targets aprovados entram uma vez no denominador, mesmo se posteriormente ficarem offline. `already_current` só é apresentado como atendido quando foi persistido como resultado reconciliado; a cobertura não atribui essa instalação à campanha.

Exclusões ficam fora do denominador e permanecem visíveis com o motivo. Se não houver endpoints elegíveis observados, o indicador é “Sem elegíveis”, não 100%. O heartbeat é uma condição atual independente do estado histórico de cobertura.

## APIs de leitura

- `GET /api/agent/stable-coverage/`: release, resumo, escopo observado e página de endpoints. Filtros: `release`, `page`, `page_size` (máximo 100), `q`, `state`, `reason`, `version` e `heartbeat`.
- `GET /api/agent/stable-coverage/<release>/rounds/`: rodadas complementares paginadas, hashes e campanha executora vinculada.
- `GET /api/agent/stable-coverage/<release>/targets/<target>/attempts/`: até quatro tentativas do target aprovado. Apenas códigos e evidências tipadas são retornados; payload, stdout, stderr, tickets e credenciais não são incluídos.

As APIs usam `agents.view_agentrolloutcampaign`, apenas GET e respostas sem cache. Não há migration nesta entrega.

## Ações administrativas

O painel não oferece retry manual, reabertura nem despacho direto. “Campanha” leva à aba convencional e seleciona a campanha/onda executora exata; pausa, retomada e aborto continuam usando o endpoint existente, que valida RBAC, CSRF, motivo, estado esperado, auditoria e conflitos 409. A confirmação identifica campanha e onda.

## Verificação

`dashboard.test_stable_coverage` testa autorização, escopo vazio, filtros/paginação, sanitização do histórico e projeção com 1.000 endpoints criados por fluxos sintéticos válidos. O teste de navegador verifica a aba, filtros, drawer, navegação até campanha e viewport desktop/mobile com APIs interceptadas. Nenhuma ação de rollout real é executada.
