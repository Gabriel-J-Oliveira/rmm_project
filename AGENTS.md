# NightOwl — instruções de engenharia

## Entrega

Use a `main` do checkout de integração como ponto de partida. Confira `origin/main` e mantenha alterações de outras frentes nos respectivos checkouts.

Consulte [o estado operacional vigente](docs/estado-operacional.md) ao trabalhar em homologação, releases ou continuidade operacional. Roadmaps, prompts de retomada, handoffs e runbooks de RCs anteriores servem de contexto histórico e técnico. Use as decisões vigentes e a autorização operacional aplicável.

## Particularidades técnicas

- Mantenha regras de domínio nos apps e serviços Django responsáveis. Em UI, reutilize templates, JavaScript, CSS e componentes existentes. Para motion, consulte [o perfil do projeto](.agents/motion-profile.md).
- Coordene contratos do backend, capacidades reportadas pelos agentes Windows .NET e comportamento do instalador e updater. Preserve autenticação, autorização, identidade, auditoria, idempotência, consentimento e compatibilidade com agentes em circulação.
- Para alterações de schema, confira o grafo de migrations e coordene dependências com frentes concorrentes. Preserve migrations já integradas.
- Use dados isolados ou sintéticos nos testes. Acesso a produção, operação em endpoints reais, deploy, publicação, alterações de flags ou rollout e operações em dados persistentes de produção exigem autorização para o destino e o escopo. Siga [o procedimento de homologação operacional](docs/operational-homologation.md).

## Validação

Use o ambiente existente e o `requirements.txt`, conforme [DEV_SETUP.md](DEV_SETUP.md). O runner local aceita validação focada: `pwsh scripts/Invoke-NightOwlValidation.ps1 -TestLabel agents.test_module`. Para alterações Django pertinentes, rode `check`, `makemigrations --check --dry-run` e os testes focados. Valide concorrência em PostgreSQL. Para UI, reutilize os testes Node de `tests/frontend/` e a validação visual aplicável. Para mudanças no agente, rode os testes .NET e os gates Windows correspondentes. O modo local `-Mode full` não substitui os workflows de CI nem os testes PostgreSQL e frontend dedicados. Registre o que foi verificado, com evidência proporcional ao impacto.
