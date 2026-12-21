# NightOwl — estado operacional vigente

**Referência operacional atualizada em 21/12/2026**, com base na main `50dcdc3b9729b8b2275e0909da8e8c4bddcc10ea` e em verificações read-only feitas após a implantação. A última homologação humana registrada é de 16/12/2026. Para operar, confirme a situação efetiva no destino autorizado e aplique a decisão explícita mais recente do responsável.

## Prioridade e estado registrado

- **RC49:** concluir a homologação funcional, corrigindo defeitos concretos do fluxo em validação e preservando funcionalidades já homologadas. Distribuição Stable permanece pendente de homologação e autorização de promoção.
- **Terminal remoto:** homologação humana do piloto encerrada em 16/12 para os modos assistido e administrativo, incluindo consentimento aplicável, autenticação, continuidade, clipboard, PiP administrativo, expiração da autorização e histórico em Jobs. O registro da atualização RC49.5 informa que a release voltou ao estado pausado, com rollout automático em 0% e escopo exclusivo do piloto. [Registro do piloto e do encerramento](rc49-handoff-contexto-20261212.md)
- **Operações básicas:** a consulta read-only de serviços é o ponto de partida da próxima homologação de Serviços. GPUpdate ainda exige comprovação de aplicação no Windows, e a limpeza DNS tem sucesso técnico registrado, com verificação funcional pendente. Antes de homologar a sondagem WinRM, confirme a associação do endpoint autorizado. [Evidências e próximos testes registrados](rc49-handoff-contexto-20261212.md#frente-a--encerramento-documental-e-operações-básicas-16122026)
- **Demais frentes:** diagnósticos, manutenção, software, impressão, políticas, NOC, patrimônio e cobertura Stable têm verificações operacionais pendentes ou parciais. Consulte a evidência da frente quando trabalhar nela e valide somente o escopo requerido.

## Estado verificado em 21/12/2026

- **Backend:** produção em `50dcdc3b9729b8b2275e0909da8e8c4bddcc10ea`. Migrations `agents.0083` a `0085` aplicadas; `manage.py check` sem problemas e `migrate --plan` vazio. O usuário `gabriel.oliveira` possui `agents.use_homologated_operations`. Os serviços NightOwl, relay, Nginx e PostgreSQL, e o timer de manutenção, estavam ativos após o deploy. Não foram criados jobs ou sessões.
- **Distribuição manual:** a autorização persistente permite selecionar uma release assinada e compatível por solicitação manual, sem alterar canal, grupo, pausa ou rollout automático. Rollout Stable e campanhas automáticas permanecem desabilitados. As flags globais operacionais verificadas permaneceram iguais antes e depois do deploy.
- **Pilotos:** `CS-CVEL-0281` está online em RC49.5 e seu heartbeat recente confirma identidade e capabilities de terminal assistido/admin, serviços, ações homologadas, scripts, Windows Update, limpeza e impressoras. `CS-CVEL-0207` está offline; o último heartbeat, embora de RC49.5 e com identidade correspondente, não anuncia as capabilities operacionais. Não presumir disponibilidade local até a estação voltar a comunicar e ser verificada.
- **Assets:** os JS do terminal responderam HTTP 200 com TLS válido; três arquivos estáticos órfãos das telas removidas foram excluídos. O diretório local `certs/` foi preservado.
- **Limitação de diagnóstico:** a execução ampla de `diagnose_rc49_runtime` não concluiu; os checks Django, plano de migrations, consultas específicas de permissão/jobs/sessões, flags e estado de serviços concluíram. Isso não equivale a uma auditoria ampla do inventário.

## Limites operacionais

- Promoção, deploy, publicação de agente, alterações em produção e operação mutável em endpoints reais exigem autorização para o escopo e o alvo. A atualização de um piloto vale para a coorte autorizada.
- Preserve configurações e capacidades homologadas na troca de versão ou restart. Verifique escopo, permissões, grants, consentimento e estado antes e depois, conforme o [gate de continuidade operacional](deploy-RC49.md#regra-obrigatória--continuidade-operacional-entre-releases).
- Na [homologação operacional](operational-homologation.md), confirme o efeito esperado com evidência real e mantenha a intervenção humana para consentimento, inspeção visual ou interação que realmente a exija. Diferencie integração de código, CI, deploy e homologação funcional.

O [roadmap](nightowl-visao-produto-roadmap-rc49.md), o [planejamento de release](deploy-RC49.md) e os [handoffs](rc49-handoff-contexto-20261212.md) preservam decisões datadas, hipóteses e evidências. Use esta página para consultar o estado consolidado e atualize-a quando uma nova decisão ou evidência o alterar.
