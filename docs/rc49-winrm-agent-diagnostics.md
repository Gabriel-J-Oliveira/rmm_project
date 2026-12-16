# RC49 — Diagnóstico WinRM de agentes

## Operação

Em Ações rápidas da página do endpoint, **Diagnosticar agente** abre o mesmo diálogo de credenciais administrativas usado pela recuperação WinRM. O diagnóstico é somente leitura e pode ser solicitado para endpoint online ou offline. **Reativar agente** permanece restrito a endpoint offline elegível e exige confirmação explícita antes de reiniciar um serviço que já esteja em execução.

As duas ações são registradas como `RemoteInstallJob` (`agent_diagnostic` ou `offline_recovery`) e usam o runner remoto existente, a admissão exclusiva de operação, descoberta AD, fixação do IP escolhido, validação TLS e verificação da identidade do computador no canal WinRM. As credenciais são enviadas ao runner por pipe, usadas somente em memória durante a operação e não são persistidas no banco ou na auditoria.

## Diagnóstico coletado

O diagnóstico consulta o serviço NightOwlAgentDotNet e verifica o updater como executável sob demanda (não como serviço Windows separado), incluindo processos ativos, versão e integridade do binário. Consulta também a tarefa agendada real do Tray (`NightOwl Agent Tray`). Registra estado, PID, modo de inicialização e exit codes do serviço do agente. Lê versões, SHA-256 e estado Authenticode dos executáveis; valida sintaxe e vínculo de Machine ID da configuração e do arquivo de identidade sem retornar seus conteúdos ou tokens; e testa DNS, HTTPS e validação TLS para a URL pública configurada do backend.

Eventos SCM e .NET e linhas recentes de log do agente/updater são limitados em quantidade e tamanho, sanitizados no Windows e novamente filtrados no servidor. A resposta persistida contém somente campos permitidos, códigos de erro, fatos, hipóteses e recomendações. A interface apresenta esses itens no histórico técnico WinRM do endpoint.

## Acompanhamento da recuperação

O POST de recuperação apenas cria e despacha um job. O acompanhamento consulta o mesmo `RemoteInstallJob`; não executa novamente Start-Service ou Restart-Service. Depois do comando, o runner observa separadamente o estado do serviço e um heartbeat recebido após o início da operação, com prazo `NIGHTOWL_OFFLINE_RECOVERY_TIMEOUT_SECONDS` (padrão 120 segundos, limitado operacionalmente entre 15 e 600). O worker HTTP não permanece aguardando esse prazo.

O histórico distingue comando executado, serviço em execução/parado/pendente, heartbeat confirmado e ausência de confirmação. Uma perda de transporte após possível despacho conserva resultado desconhecido e mantém o slot global, prevenindo repetição cega.

## Limites

O diagnóstico não repara arquivos, não altera configuração, não inicia/reinicia serviços e não executa comandos fornecidos pelo operador. Ele comprova somente o estado observado durante a coleta; causas prováveis são identificadas como hipóteses e devem ser confirmadas antes de qualquer reparo.
