# NightOwl — estado operacional vigente

**Referência consolidada em 20/12/2026** com base nos registros integrados até `c968c0a`. A última homologação humana registrada é de 16/12/2026. Para operar, confirme a situação efetiva no destino autorizado e aplique a decisão explícita mais recente do responsável.

## Prioridade e estado registrado

- **RC49:** concluir a homologação funcional, corrigindo defeitos concretos do fluxo em validação e preservando funcionalidades já homologadas. Distribuição Stable permanece pendente de homologação e autorização de promoção.
- **Terminal remoto:** homologação humana do piloto encerrada em 16/12 para os modos assistido e administrativo, incluindo consentimento aplicável, autenticação, continuidade, clipboard, PiP administrativo, expiração da autorização e histórico em Jobs. O registro da atualização RC49.5 informa que a release voltou ao estado pausado, com rollout automático em 0% e escopo exclusivo do piloto. [Registro do piloto e do encerramento](rc49-handoff-contexto-20261212.md)
- **Operações básicas:** a consulta read-only de serviços é o ponto de partida da próxima homologação de Serviços. GPUpdate ainda exige comprovação de aplicação no Windows, e a limpeza DNS tem sucesso técnico registrado, com verificação funcional pendente. Antes de homologar a sondagem WinRM, confirme a associação do endpoint autorizado. [Evidências e próximos testes registrados](rc49-handoff-contexto-20261212.md#frente-a--encerramento-documental-e-operações-básicas-16122026)
- **Demais frentes:** diagnósticos, manutenção, software, impressão, políticas, NOC, patrimônio e cobertura Stable têm verificações operacionais pendentes ou parciais. Consulte a evidência da frente quando trabalhar nela e valide somente o escopo requerido.

## Limites operacionais

- Promoção, deploy, publicação de agente, alterações em produção e operação mutável em endpoints reais exigem autorização para o escopo e o alvo. A atualização de um piloto vale para a coorte autorizada.
- Preserve configurações e capacidades homologadas na troca de versão ou restart. Verifique escopo, permissões, grants, consentimento e estado antes e depois, conforme o [gate de continuidade operacional](deploy-RC49.md#regra-obrigatória--continuidade-operacional-entre-releases).
- Na [homologação operacional](operational-homologation.md), confirme o efeito esperado com evidência real e mantenha a intervenção humana para consentimento, inspeção visual ou interação que realmente a exija. Diferencie integração de código, CI, deploy e homologação funcional.

O [roadmap](nightowl-visao-produto-roadmap-rc49.md), o [planejamento de release](deploy-RC49.md) e os [handoffs](rc49-handoff-contexto-20261212.md) preservam decisões datadas, hipóteses e evidências. Use esta página para consultar o estado consolidado e atualize-a quando uma nova decisão ou evidência o alterar.
