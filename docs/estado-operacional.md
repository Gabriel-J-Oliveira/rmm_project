# NightOwl — estado operacional vigente

**Referência operacional atualizada em 22/12/2026**, com base na main `1c867f41a35a580d0f909cec64033812c0530951` e em verificações de deploy/publicação feitas nesta data. A homologação humana do terminal permanece encerrada em 16/12/2026; REC-02 ainda aguarda homologação em endpoint após atualização autorizada. Para ações futuras, confirme o estado no destino e aplique a decisão explícita mais recente do responsável.

## Prioridade e estado registrado

- **RC49:** RC49.7 está publicada para homologação manual. A distribuição Stable e campanhas automáticas continuam desabilitadas; não houve atualização de endpoints nesta entrega.
- **Terminal remoto:** homologação humana do piloto encerrada em 16/12 para os modos assistido e administrativo, incluindo consentimento aplicável, autenticação, continuidade, clipboard, PiP administrativo, expiração da autorização e histórico em Jobs. O registro da atualização RC49.5 informa que a release voltou ao estado pausado, com rollout automático em 0% e escopo exclusivo do piloto. [Registro do piloto e do encerramento](rc49-handoff-contexto-20261212.md)
- **Operações básicas:** a consulta read-only de serviços é o ponto de partida da próxima homologação de Serviços. GPUpdate ainda exige comprovação de aplicação no Windows, e a limpeza DNS tem sucesso técnico registrado, com verificação funcional pendente. Antes de homologar a sondagem WinRM, confirme a associação do endpoint autorizado. [Evidências e próximos testes registrados](rc49-handoff-contexto-20261212.md#frente-a--encerramento-documental-e-operações-básicas-16122026)
- **Recuperação de agentes offline:** REC-01 fornece diagnóstico/reparo limitado por WinRM; REC-02 acrescenta healthcheck local no instalador. A proposta REC-03/04 descreve a recuperação independente por WinRM e bootstrap local via GPO para máquinas que retornem à rede corporativa, sem depender de jobs NightOwl nem ignorar a política de release. [Desenho REC-03/04](rec03-04-offline-agent-recovery.md)
- **Demais frentes:** diagnósticos, manutenção, software, impressão, políticas, NOC, patrimônio e cobertura Stable têm verificações operacionais pendentes ou parciais. Consulte a evidência da frente quando trabalhar nela e valide somente o escopo requerido.

## Estado verificado em 22/12/2026

- **Backend:** produção implantada no merge commit `1c867f41a35a580d0f909cec64033812c0530951` (inclui PRs #129 e #130). `manage.py check` passou, `migrate --plan` vazio. `nightowl.service`, `nightowl-terminal.service`, Nginx e PostgreSQL estavam ativos; zero sessões e conexões do relay antes do restart do backend. O relay não foi reiniciado. O único item local não rastreado confirmado no checkout foi `/opt/nightowl/certs/`, preservado.
- **Medição DB-01:** o comando somente leitura `report_database_growth --hours 24 --statement-timeout-ms 5000` concluiu; as consultas terminaram em 353,22 ms (auditoria), 84,54 ms (snapshots) e 5,67 ms (tamanhos de relações). O timer diário correspondente foi instalado e está `active/enabled`, com próxima execução indicada para 23/12/2026 às 00:10 -03.
- **RC49.7:** versão `0.1.1.0-rc49.7`, canal `development`, `status=paused`, `rollout_paused=true`, `rollout_percentage=0`, `mandatory=false`, assinatura válida e key ID `nightowl-release-2026-02`. ZIP SHA-256 `aaeffc818c92d2ffaafb176bae63dbc85915ec619dfbb4fbd8a7541883c1c3d0`; manifesto SHA-256 `697e8d67e41461a8a6c324e9f5a403b308507332d3f4fb4f09a6fadd10026d37`. Não há campanha ou job associado à nova release.
- **Agentes/configuração:** nenhum endpoint foi atualizado. A publicação não alterou a configuração operacional v9, nem iniciou distribuição automática. A release está disponível para a seleção manual autorizada existente.
- **Assets:** os JS do terminal responderam HTTP 200 com TLS válido; três arquivos estáticos órfãos das telas removidas foram excluídos. O diretório local `certs/` foi preservado.
- **Limitação de diagnóstico:** a execução ampla de `diagnose_rc49_runtime` não concluiu; os checks Django, plano de migrations, consultas específicas de permissão/jobs/sessões, flags e estado de serviços concluíram. Isso não equivale a uma auditoria ampla do inventário.

## Limites operacionais

- Promoção, deploy, publicação de agente, alterações em produção e operação mutável em endpoints reais exigem autorização para o escopo e o alvo. A atualização de um piloto vale para a coorte autorizada.
- Preserve configurações e capacidades homologadas na troca de versão ou restart. Verifique escopo, permissões, grants, consentimento e estado antes e depois, conforme o [gate de continuidade operacional](deploy-RC49.md#regra-obrigatória--continuidade-operacional-entre-releases).
- Na [homologação operacional](operational-homologation.md), confirme o efeito esperado com evidência real e mantenha a intervenção humana para consentimento, inspeção visual ou interação que realmente a exija. Diferencie integração de código, CI, deploy e homologação funcional.

O [roadmap](nightowl-visao-produto-roadmap-rc49.md), o [planejamento de release](deploy-RC49.md) e os [handoffs](rc49-handoff-contexto-20261212.md) preservam decisões datadas, hipóteses e evidências. Use esta página para consultar o estado consolidado e atualize-a quando uma nova decisão ou evidência o alterar.
