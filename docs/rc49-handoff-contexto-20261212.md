# NightOwl — Handoff RC49.2 (12/12/2026)

> Ponto de entrada atual para novos chats e Codex. Substitui como fotografia de andamento os handoffs de 27/11, que permanecem históricos. Não é autorização automática para alterações operacionais.
> GitHub verificado em 12/12/2026: main funcional `b7f28df39d3eb8cf309abbfba2f1af3ef9763326`, merge da #114. Commits documentais posteriores não significam deploy. Estado operacional abaixo provém dos retornos do Codex e dos testes humanos; não foi inspecionado diretamente nesta atualização.

## 1. Objetivo, decisões e forma de trabalho

NightOwl RMM é a central de monitoramento, inventário, proteção, gestão remota, manutenção, distribuição e histórico do parque Windows da Controlsul. Django/PostgreSQL, templates/JS/CSS, agentes .NET Windows, AgentJob/pull/ACK, relay ConPTY, Nginx/Gunicorn e systemd. Reutilizar serviços, protocolos e scheduler existentes. Leia [AGENTS.md](../AGENTS.md), [visão de produto](nightowl-visao-produto-roadmap-rc49.md), [deploy RC49](deploy-RC49.md) e [homologação operacional](operational-homologation.md); suas fotografias antigas de status não prevalecem sobre este handoff.

**Prioridade decidida:** congelar novas funcionalidades. Limpeza já concluída; agora homologar o que existe de ponta a ponta, por tema, corrigindo defeitos concretos e simplificando usabilidade. Depois preparar distribuição Stable. Não iniciar outra Central de Configuração, protocolo, scheduler, grande refatoração ou frente de desenvolvimento por antecipação. Não confundir CI, capability, job concluído e funcionamento real.

Gabriel prefere respostas diretas, em português, prompts acionáveis, pragmatismo e decisões fundamentadas. Não repetir investigações já encerradas; verificar GitHub e ambiente atual quando necessário. Evitar burocracia e backups integrais para alterações pequenas sem impacto relevante no banco. Preservar funcionalidades homologadas e configurações em deploys/updates; backup/checkpoint proporcional ao impacto real, especialmente migrations amplas. Não apagar migrations históricas, dados ou compatibilidade de agentes em circulação. Preservar autorização, autenticação, identidade, auditoria, integridade, consentimento aplicável e escopos; não relaxar esses controles para fazer um teste passar. Mocks só em testes; sem dados ou operações fictícias no produto.

Terminal: um botão **Acessar terminal**, seleção de assistido/administrativo, duração 15/30/60 min, autorização inline. Assistido exige consentimento individual no Tray. Administrativo exige credenciais Windows válidas, identidade administrativa e política Windows respeitada; não persistir senha ou executar o terminal como SYSTEM. Grants internos automáticos, revogação/consulta em área administrativa secundária, sem etapas manuais repetitivas. Modos independentes. Não alterar UAC/GPO para contornar rejeição.

Provisionamento: piloto recebeu um perfil consolidado local; para futura frota avaliar instalador/GPO e gestão de configuração suportada, sem criar Central agora. Capabilities devem refletir estado real do agente, nunca ser forjadas. Identidades de piloto são restrições temporárias; futura expansão exige escopo configurável e autorização deliberada.

Patrimônio dentro da aba Registros do Endpoint; identidade patrimonial distinta da instalação do agente e usuário observado. Stable objetiva alcançar desktops físicos Windows elegíveis, excluindo servidores/VMs/lab/protegidos conforme contrato. FollowMe respeita filas reais, GPO e Point and Print; não presumir topologia. Bitdefender como referência futura de proteção, não antimalware já integrado. A PR #108 guarda referências de motion design para tela Endpoint; deixar intacta e adiar UI ampla.

## 2. GitHub e marcos

Repositório: Gabriel-J-Oliveira/rmm_project. Main funcional verificada: `b7f28df39d3eb8cf309abbfba2f1af3ef9763326`. PR #114 merged, HEAD `9ece20464014e08a148335eb038935e41fea3bc8`. 17 jobs aprovados, workflows [Enrollment Identity](https://github.com/Gabriel-J-Oliveira/rmm_project/actions/runs/48864324710), [04E](https://github.com/Gabriel-J-Oliveira/rmm_project/actions/runs/48864324939), [04D](https://github.com/Gabriel-J-Oliveira/rmm_project/actions/runs/48864324863), [04C](https://github.com/Gabriel-J-Oliveira/rmm_project/actions/runs/48864324814). Única PR aberta na consulta: [#108 — acervo UI/UX](https://github.com/Gabriel-J-Oliveira/rmm_project/pull/108), HEAD `f8ed2764b277a4d165efe9eb97ff45f013d7c59e`.

| Entrega | Referência / estado |
| --- | --- |
| Patrimônio, ciclo de vida e NOC | 01A/01B/02, integrados; homologação parcial |
| Stable, cobertura e retries | 07A/07B, #83/#87/#90, integrados; distribuição não autorizada |
| Central de Software, uploads, perfis, MSI/EXE, publishers e campanhas | 03A–03C, #88/#89/#91 entre as integrações; operação real pendente |
| Ações nativas, políticas, WU, limpeza, reboot | #92/#94/#96/#97/#99 |
| Impressoras: inventário, perfis, operações, campanhas, políticas | #93/#95/#98/#100/#101 (08A–08E) |
| Escopos AD e biblioteca de scripts | #102/#104 (04F/04G) |
| Auditoria e estabilização | #103/#105, scheduler systemd 30s, diagnóstico read-only, desempate heartbeat |
| Handoff original e prontidão | #86 integrada, histórica |
| Publicação RC49.1 e preservação de allowlists v6→v7 | #107, backend `2e72ae7`, 28 migrations aplicadas |
| Grants, autorização inline e motivos de disponibilidade | #109/#110/#111, migrations 0079–0081 conforme histórico |
| Limpeza de código | #112, merge/deploy `4f086666955bc15509472979c09beeba4400f478` |
| Seletor de terminal fora das abas dinâmicas | #113, merge/deploy `05643ba32ad5108d4f292cdaacb176af960f8394` |
| Correção token administrativo Windows | #114, merge `b7f28df39d3eb8cf309abbfba2f1af3ef9763326`, agente RC49.2 publicado e atualizado no piloto |
| RC49.3 handshake administrativo | Diagnóstico da sessão `4546fbb1-e4f5-449d-bfcd-cdc10c79e19a` confirmou incompatibilidade: o agente validava credenciais/token e enviava `process_ready` sem o `windows_auth_result: accepted` exigido pelo relay. PR #115 implementa a confirmação antes do ConPTY, espera o `ready` do relay, preserva erros no frontend e inclui E2E com agente real/LocalSystem. O HEAD `f5c0476` passou 17/17; a asserção anti-eco no HEAD `8e0f588` revelou que o teste podia enviar o comando antes de observar o prompt e, portanto, não comprovava sua execução. HEAD `916e1bb` sincroniza o teste com o prompt do PowerShell e acumula fragmentos até observar a saída; validação integrada desse HEAD em andamento. Sem merge/deploy/publicação neste registro; homologação humana no piloto permanece pendente. PR #108 preservada. |

#112: 37 arquivos, 717 inserções, 7.105 remoções, saldo -6.388 linhas, 26 checks verdes. Remoção de mocks e assets obsoletos Capacity, correção de timestamp de limpeza, consolidação de disponibilidade Terminal/Serviços, grants em página secundária. Não reabrir auditoria geral. #113: 23 checks, seletor único comprovado no navegador autenticado, popup administrativo abriu; não houve sessão real. #114: corrigiu a obtenção do token vinculado e passou nos testes Windows CI. A tentativa real pós-RC49.2 foi correlacionada à sessão `4546fbb1-e4f5-449d-bfcd-cdc10c79e19a`; o agente não emitia a confirmação `windows_auth_result: accepted` antes de `process_ready`, que o relay exige. Na #115, o HEAD `f5c0476` teve 17 gates verdes, inclusive E2E Windows real sob LocalSystem. O anti-eco foi acrescentado; sua primeira execução mostrou que `ready` do relay precede o prompt do PowerShell e não prova que o comando foi executado. O HEAD `916e1bb` aguarda o prompt e valida a saída acumulada do ConPTY; a validação integrada está em andamento.

## 3. Estado operacional informado pelo Codex (não confundido com GitHub)

- Backend em produção no último deploy informado: `05643ba32ad5108d4f292cdaacb176af960f8394` (#113); #114 não fez deploy de backend. Servidor CS-HOST-INFRA, Debian, /opt/nightowl, serviço nightowl.service (Gunicorn), relay nightowl-terminal.service, Nginx/PostgreSQL. Relay ativo/habilitado no último diagnóstico, listener local 127.0.0.1:8765. Timer de manutenção ativo; timer de automações desabilitado. Confirmar estado atual quando relevante. Migrations até 0081 esperadas pelo histórico, sem novas na #112–114; último plano vazio relatado. Não reaplicar migrations sem verificar.
- Primeiro deploy RC49.1: migrations agents.0052–0078 e dashboard.0006; dump validado de ~7,9 GB; restauração isolada não executada. Checkpoint posterior #109 (~8,1 GB) em /opt/nightowl/backups/rc49-1a-predeploy-20261208T163032Z/; checksum validado, sem afirmar restore. Alterações pequenas posteriores não exigiram novo dump.
- Publisher oficial recuperado na estação/perfil original; chave release `nightowl-release-2026-02`; não expor credenciais, tokens, cookies, conteúdo de chaves ou configurações secretas.
- RC49.1 publicada em development, usada anteriormente no piloto. RC49.2 (`0.1.1.0-rc49.2`) publicada em development, assinada RSA-PSS/SHA-256, rollout 0%, pausada e não obrigatória ao final. ZIP SHA256 `a7c202b9aa7a0e304f44afb0bed522343c11d32403380f6260fd95705f22b493`; manifesto SHA256 `740aaf175b78fa738e3c7a379eeb7f85472ac23232ea297c21a70bdbe560c06c`. Fonte: último retorno Codex. Durante atualização individual a release não tinha grupos-alvo restritivos; despausá-la pode tornar outros endpoints elegíveis manualmente. Não despausar ou ampliar escopo sem decisão explícita.
- Piloto CS-CVEL-0281, UUID `c97045f2-35ff-48f1-afa5-095173fbb3dd`, Machine ID `1eca4af2-4950-4a2d-9b9f-fa7010a62464`, operador gabriel.oliveira. Há registro homônimo histórico; sempre verificar ambos identificadores. Job de atualização `ddf7e4e9-da5f-495d-bf8e-ef520a07d4da`: sucesso, ACK e health check; agente/updater RC49.2, identidade preservada, heartbeat manteve remote_terminal_admin_auth:1, remote_terminal_conpty:1 e transporte. Nenhum outro endpoint atualizado. Nenhuma sessão aberta nesta tarefa.
- Perfil consolidado `Configure-NightOwlPilotRC49.ps1` foi executado pelo usuário em PowerShell 7 elevado após WhatIf; serviço Running. Script fornecido localmente pelo Codex, não assumir arquivo versionado ou redistribuí-lo com Machine ID fixo. Configuração aplicada na RC49.1 e capacidades anteriores preservadas no upgrade informado. MSI local permaneceu fechado por falta de pin de publisher.
- Backend configurado para operações manuais do piloto: terminal, controle de Spooler, Windows Update, limpeza e impressoras. Não presumir todas as capabilities específicas sem verificar heartbeat/UI. Rollout automático, automações recorrentes, campanhas, despacho de software e sincronização de publishers desligados no último provisionamento relatado. Sem chave de política de publishers, grants, pacotes ou perfis reais de impressão cadastrados naquela inspeção.
- Storage privado provisionado em /opt/nightowl/backups/nightowl-software-packages, fora de media/staticfiles, proprietário nightowl, modo 750, limite 1 GiB. Upload real ainda não homologado.

## 4. Homologação por tema — estado e próximo trabalho

| Tema | Evidência / pendência |
| --- | --- |
| Terminal administrativo | O teste inicial pós-RC49.2 foi interrompido pelo relay com `unsupported_control`: o agente omitiu `windows_auth_result: accepted`. A #115 corrige o handshake, diferencia falhas no frontend e passou E2E real com conta temporária, LocalSystem, token High, comando benigno, falha de inicialização, usuário não admin e credenciais inválidas; o teste anti-eco da saída foi acrescentado na revisão final. Após CI/revisão final e publicação autorizada, falta a homologação humana na VM piloto. Não alterar UAC/GPO nem grants para esta correção. |
| Terminal assistido | Autorização inline e capability confirmadas, seletor abre; consentimento Tray e sessão real ainda pendentes nesta rodada. Testar independentemente e fechar sessão. |
| Serviços | Consulta popup funcionou manualmente; controle Spooler escopado, testar após confirmar capabilities. Verificar estado antes/depois e ACK; retornar serviço ao estado inicial. |
| GPUpdate / DNS / WinRM | GPUpdate anterior concluído com request_accepted=true e processing_confirmed=false, não comprova GPO aplicada; validar gpresult/logs. DNS e WinRM ainda pendentes; WinRM não respondeu nas tentativas de acesso de infraestrutura, não confundir isso com homologação pelo produto. |
| Diagnósticos | Ambiente Windows v1 disponível antes do script; outros quatro scripts v2 indisponíveis, allowlist de versões preservada; conferir agora. Logs: job retornou sucesso, usuário não encontrou onde consultar resultado. Validar inventário, coleta de segurança, exibição de evidência real; houve dois botões Coletar Segurança observados. |
| Manutenção Windows | Consulta WU retornou sucesso, mas gestão/resultados não estavam claros. Limpeza botão não fazia nada antes dos ajustes; verificar prévia, depois execução autorizada. Reboot exige teste em endpoint elegível, possível necessidade de físico pelas exclusões de VM; respeitar políticas e não inferir reinício. |
| Software | Storage pronto, publishers/pins/pacote/chave de política pendentes. Explicar cada etapa na hora de homologar. MSI/EXE com detecção real e assinatura; campanhas só depois de operação individual. UI de campanhas tinha contraste ruim no dark theme. |
| Impressoras | Inventário, perfil aprovado, instalação/reparo/remoção, campanha e política integrados; testar em recurso autorizado. UNC não comprova efetividade na sessão interativa; preservar filas/driver/portas compartilhados e GPO. |
| Políticas / AD / automações | Integrados até 04G/08E; scheduler instalado porém desabilitado, flag off. Validar prévia, identidade GUID/SID, snapshots completos, coorte, idempotência e execução manual antes de recorrência. Não ativar timer automaticamente. |
| NOC / patrimônio / Stable | Usuário confirmou NOC e modo TV funcionando em grande parte, patrimônio manual associado. Pendências de UI NOC: espaçamento cards/alertas, modo TV sem scroll. Testar histórico patrimonial, lifecycle e estabilidade em endpoint físico elegível; não iniciar distribuição ampla antes de fechar homologação. |

Critério: começar pelo gerenciamento remoto e terminar cada tema antes de avançar. Relatar estado como implementado, tecnicamente validado, homologado real, bloqueado ou pendente, com evidência. Não marcar toda RC49 homologada com CI ou heartbeat. Deixar defeitos de layout menores para o tema pertinente; PR #108 fica como referência futura.

## 5. Pendências transversais sem bloquear o teste atual

- Intermitência Chrome/CDP observada em CI; reruns passaram, causa não comprovada. Repair Runner teve orçamento de harness ampliado para 60s (não timeout de produção), testes passaram. WU heartbeat empatado corrigido na #105. Não reabrir sem falha nova.
- Jobs antigos queued/timed_out e duas divergências de identidade offline relatados no pré-deploy; não foram reconciliados. Confirmar dados atuais antes de tratar. Medir retenção e carga PostgreSQL (software e impressão limites independentes) antes de escala; não criar expurgo sem decisão.
- Auditoria de runtime e diagnóstico `diagnose_rc49_runtime` disponíveis; flags do comando podem não equivaler ao ambiente de serviços. Restauração isolada do dump ainda não demonstrada. Homologação completa e Stable permanecem pendentes.
- Nenhuma autorização implícita para merge, deploy, release, mudança de flags, execução real ou distribuição. O presente handoff é exclusivamente documental.

## 6. Índice por frente

- [01A](rc49-01a-registros-endpoint.md), [01B](rc49-01b-identidade-ciclo-de-vida.md), [02 NOC](rc49-02-noc-operacional.md)
- [03A software](rc49-03a-central-software.md), [03B upload](rc49-03b-upload-gerenciamento-instaladores.md), [perfis](rc49-03c-a-perfis-execucao.md), [operações](rc49-03c-b1-software-operations.md), [MSI](rc49-03c-b2-msi-executor.md), [EXE](rc49-03c-c-exe-executor.md), [publishers](rc49-03c-p-trusted-publishers.md), [campanhas](rc49-03c-d-bulk-software.md)
- [04A](rc49-04a-native-actions.md), [04B](rc49-04b-intelligent-execution-policies.md), [04C](rc49-04c-windows-update.md), [04D](rc49-04d-smart-disk-cleanup.md), [04E](rc49-04e-restart-management.md), [04F](rc49-04f-active-directory-policy-scopes.md), [04G](rc49-04g-approved-script-library.md)
- [07 Stable](rc49-07-stable-desktop-rollout.md), [07B4 cobertura](rc49-07b4-stable-coverage-panel.md)
- [08A](rc49-08a-inventario-impressoras.md), [08B](rc49-08b-perfis-impressao.md), [08C](rc49-08c-operacoes-impressao.md), [08D](rc49-08d-campanhas-impressoras.md), [08E](rc49-08e-politicas-impressao.md)
- [Continuidade](rc49-10-runtime-continuity.md), [estabilização](rc49-estabilizacao-pre-publicacao.md), [prontidão inicial](rc49-primeira-publicacao-piloto.md), [grants](rc49-1a-remote-access-management.md), [homologação](operational-homologation.md)
- [Handoff de 27/11 (histórico)](rc49-handoff-contexto-20261127.md). Leia as PRs recentes para detalhes de alterações que sucederam documentos antigos.
