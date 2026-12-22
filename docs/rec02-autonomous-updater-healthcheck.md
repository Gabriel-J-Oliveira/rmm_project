# REC-02 — Updater autônomo e autorrecuperação

## Escopo

REC-02 adiciona autorrecuperação local limitada para o serviço do agente e recuperação conservadora do arquivo de estado de runtime. A configuração operacional RC49.6 (migração v9) e sua identidade permanecem inalteradas.

## Arquivo de estado

Na inicialização, somente JSON sintaticamente inválido em `agent.state.json` é recuperável. O arquivo original é movido byte a byte para uma quarentena com nome único; o log estruturado registra motivo, tamanho e SHA-256, nunca conteúdo. Um estado mínimo é inicializado usando o Machine ID já lido da configuração. Falhas de I/O, falta de identidade e divergência de Machine ID falham fechadas e não movem o arquivo.

## Healthcheck local

O instalador/upgrade/reparo em modo serviço mantém a tarefa `NightOwl Agent Healthcheck`: executa como SYSTEM após o boot e a cada cinco minutos, com instâncias concorrentes ignoradas. O comando do Updater verifica o estado local, o registro e o caminho do executável do serviço. Se o serviço estiver parado, inicia-o uma vez e aguarda até 45 segundos; não altera um serviço desabilitado, não inicia binário com vínculo inesperado e não concorre com uma atualização protegida pelo lock existente.

Este healthcheck não prova nem envia heartbeat, não modifica configuração e não instala release. A confirmação remota continua sendo feita pelo heartbeat autenticado do agente; distribuição e atualização permanecem sob autorização e jobs existentes. Uma falha local é registrada com código sanitizado para diagnóstico.

O uninstall remove apenas as duas tarefas NightOwl conhecidas (Tray e Healthcheck), sem procurar ou apagar tarefas de terceiros.

## Validação e rollout

Cobertura automatizada inclui JSON corrompido, preservação byte a byte, repetição idempotente, divergência de identidade, estados do serviço, update ativo, serviço desabilitado, binding inesperado, timeout e contrato XML da tarefa. Os testes não registram tarefa nem contatam produção.

A mudança está sendo preparada para RC49.7. Não foi publicada, assinada ou implantada nesta etapa; não foi executada em endpoints reais. Configuração v9 permanece intacta. Antes da distribuição, validar o instalador em ambiente de teste e observar separadamente `healthcheck.periodic.completed` e heartbeats recebidos.
