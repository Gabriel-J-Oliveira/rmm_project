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

## Estado RC49.7 — 22/12/2026

A PR #130 foi integrada por merge commit normal no SHA `1c867f41a35a580d0f909cec64033812c0530951`, incluindo a otimização backend da PR #129. O pacote `0.1.1.0-rc49.7` foi construído e publicado pelo publisher oficial, canal `development`, com a chave `nightowl-release-2026-02`. O backend importa a release como pausada, não obrigatória e com rollout 0%; não foi criada campanha nem job e nenhum endpoint foi atualizado.

O pacote contém o healthcheck local e preserva a configuração operacional v9. A publicação e o deploy do código não provam que uma instalação de endpoint já recebeu a tarefa: isso depende da instalação/atualização autorizada do pacote no endpoint. Heartbeats autenticados continuam sendo a evidência de saúde remota.

## Estado do deploy

- Backend em `1c867f41a35a580d0f909cec64033812c0530951`; `manage.py check` passou e `migrate --plan` não tinha operações.
- O relatório inicial DB-01 foi executado com sucesso em janela de 24 horas; as três consultas terminaram entre 5,67 ms e 353,22 ms, dentro do statement timeout de 5 s.
- O timer somente de leitura `nightowl-database-growth-report.timer` foi instalado e habilitado depois da amostra manual. A execução diária está agendada; o timer não altera dados nem ativa campanhas.
- `nightowl.service`, `nightowl-terminal.service`, Nginx e PostgreSQL estavam ativos após o deploy. O relay não foi reiniciado. Não havia sessões/conexões de terminal ativas antes do restart do backend.
- O diretório não rastreado `/opt/nightowl/certs/` foi preservado. Nenhum backup integral, migration operacional ou atualização de endpoint foi executado.

O pacote assinado continua disponível para homologação manual. A retomada ou seleção explícita de uma release por endpoint continua sujeita à autorização existente; não foi habilitada distribuição automática.
