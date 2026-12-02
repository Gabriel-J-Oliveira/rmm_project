# RC49-04C — Windows Update

## Escopo

Este incremento adiciona instalação tipada de atualizações Windows ao catálogo da 04A, reutilizando `AgentJob`, o catálogo de ações, o executor nativo do agente e o scheduler/ocorrências de políticas da 04B. Não cria fila nem scheduler paralelo e não altera a configuração Windows Update, WSUS ou GPO.

O executor usa Windows Update Agent API com `ServerSelection=ssDefault`, pesquisa software não instalado e não oculto, não aceita EULA, não inicia reboot e exclui drivers, upgrades, previews e updates não selecionados automaticamente. As categorias autorizáveis são segurança, crítica e qualidade. A prévia manual expõe identificadores/revisões; a instalação reconsulta a origem e exige correspondência exata antes de baixar.

## Gates e autorização

`NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED` e `NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED` permanecem `false` por padrão. A allowlist `NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS` começa vazia e aceita somente UUIDs. O endpoint deve anunciar `windows_update_install:1`; a instalação também exige `agents.add_agentjob`, `agents.change_agentmachine`, identidade única, heartbeat/capability recente, confirmação explícita e uma prévia recente pertencente ao mesmo operador e endpoint. O catálogo limita a ação a quatro horas; ações operacionais existentes continuam limitadas a 15 segundos.

Jobs manuais usam `operational_action` e idempotência pelo request ID. Políticas inteligentes congelam revisão, parâmetros, condições, operador e janela no payload/ocorrência; as condições são reavaliadas no agente imediatamente antes de qualquer download. Sinais locais ausentes/expirados são indeterminados e não autorizam execução. O resultado da ocorrência distingue `already_current` de uma instalação executada.

## Resultado e interrupção

Cada update retorna estado individual: disponível, download concluído, instalado e verificado, reboot pendente, falha recuperável/permanente, resultado desconhecido ou já instalado. O agente verifica a instalação pelo WUA após a fase de instalação. Não aceita EULAs em nome do operador; uma EULA não aceita é reportada como falha permanente por update antes de qualquer download. Interrupção/timeout não causa repetição automática; antes de qualquer repetição, o operador deve reconciliar o resultado. O reboot é apenas reportado. Uma instalação que já entrou na API do Windows não é cancelada abruptamente pelo fechamento da janela da política.

Antes de `Install()`, uma política reavalia condições locais e validade da janela depois do download e imediatamente antes da chamada mutável. Se a evidência deixou de satisfazer a política, o agente reporta `download_completed` e não inicia a instalação. Depois que a chamada síncrona WUA começa, o timeout não libera a propriedade exclusiva do executor: ele aguarda a conclusão COM, preserva o resultado tardio e não inicia uma segunda instalação concorrente.

Pesquisas WUA só são consideradas completas com `ResultCode=2` e HRESULT de sucesso. Resultados parciais/inconclusivos falham fechados. Download e instalação também validam o resultado geral e o resultado por atualização; somente uma lista fechada de HRESULTs transitórios conhecidos pode ser classificada como recuperável. A seleção autorizada mantém categoria, UpdateID e revisão originais e os três campos são comparados novamente na seleção definitiva.

Um job de instalação ativo ou com resultado inconclusivo sem reconciliação bloqueia novas instalações para o endpoint, tanto manuais quanto materializadas por políticas. Recibos conflitantes não removem o bloqueio. Um ACK final legítimo pode reconciliar o mesmo job após expiração da janela ou revogação das flags: a validação histórica confere identidade, seleção e envelope sem reautorizar uma nova execução. O envelope de condição expirada inclui o operador da composição. O resultado permanece distinto de uma falha recuperável; nenhum retry automático é introduzido por este incremento.

## Interface

O painel do endpoint solicita primeiro uma prévia read-only, mostra categoria, título, KB e identidade da atualização, exige seleção e confirmação separadas e exibe o resultado e reboot pendente. O formulário dinâmico da 04A oferece categorias fechadas para políticas; não aceita comandos PowerShell. O layout é testado em desktop e mobile com dados sintéticos.

## Banco e configuração

Não há migration nesta entrega. O estado operacional não foi alterado; nenhuma flag foi habilitada, nenhum update real foi pesquisado/instalado via endpoint e nenhum job de frota foi criado. A restauração do banco de produção e qualquer homologação em VM permanecem fora deste incremento.

## Validação

Testes Django cobrem gates, permissões, allowlist, freshness/ownership da prévia, binding de identidade e revisão (inclusive reconciliação após instalação longa), validação fechada de parâmetros e resultados, idempotência, materialização/reconciliação de política, ACK após janela/flags, bloqueio de instalação inconclusiva e não-instalação quando condições locais não estão comprovadas. A suíte PostgreSQL exercita concorrência de duas submissões com o mesmo request ID. O harness .NET cobre exclusões de categoria, revalidação local de condições, envelope expirado, códigos gerais e por item do WUA, identidade/categoria/revisão exatas, retenção de propriedade durante operação síncrona e compatibilidade legada. O Playwright usa respostas sintéticas e inspeciona a interface desktop/mobile; não substitui a homologação Windows com GPO/WSUS real.

## Homologação pendente

Antes de qualquer ativação operacional, aprovar endpoint(s) em allowlist, verificar capability real num heartbeat recente, permissões e política local, validar origem WSUS/GPO em VM descartável e testar uma instalação de atualização aprovada. Não usar automaticamente a máquina piloto nem reiniciar endpoints.
