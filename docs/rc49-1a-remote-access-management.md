# RC49.1 — Homologação 01A: gestão remota

## Gestão do terminal assistido

A autorização ConPTY do piloto agora pode ser concedida, renovada e revogada na página individual do endpoint, no painel **Autorização do terminal assistido**. A gestão tem permissão RBAC própria (`agents.manage_conpty_terminal_grant`), exige gestor técnico diferente do beneficiário, UUID e Machine ID fixos, motivo, referência de aprovação e TTL entre 1 e 60 minutos. A concessão mantém `allow_admin_auth=false`; um registro legado com `allow_admin_auth=true` é bloqueado para revisão, nunca normalizado silenciosamente.

A revogação altera apenas `allow_conpty` e encerra sessões ConPTY ativas. Não altera grants administrativos nem os estados de sessão `admin_auth`. Um Machine ID divergente bloqueia nova concessão; a revogação continua vinculada ao UUID fixo e registra identidade observada e divergência. O CLI `terminal_conpty_grant` permanece disponível como alternativa administrativa, sujeito ao `sudoers` existente.

O consentimento visível pelo Tray continua obrigatório em cada sessão assistida. A sessão e seus tickets continuam temporários. O grant do piloto continua limitado a até 60 minutos. **Autorização persistente do técnico não é habilitada nesta entrega**: o modelo ConPTY exige expiração e o painel não oferece concessão sem prazo. A separação recomendada para evolução é uma autorização duradoura operador/endpoint, revogável e auditada, independente de cada sessão; cada sessão ainda deve ter prazo curto, autenticação/autorização vigente e consentimento do Tray. Isso requer contrato e política explícitos antes de alteração de schema.

O botão do terminal passa a explicar o primeiro gate impeditivo detectado: flags do navegador/ConPTY, estado do endpoint, identidade, RBAC, grant e capability recente. A presença real do usuário e do Tray na sessão Windows não é inferida pelo heartbeat e deve ser confirmada pelo operador antes do teste.

## Controle do Spooler

O backend continua restringindo o controle ao UUID piloto, ao operador e ao nome de serviço permitido em cada ação. A API de disponibilidade informa `reason_code` e `required_capability`; quando faltar capability, a mensagem identifica o contrato exato, por exemplo `operational_action:start_service:1`.

O heartbeat RC49.1 observado na homologação não anunciava as capabilities de controle, então os botões devem continuar indisponíveis até a configuração local ser carregada e confirmada por heartbeat. O script existente `scripts/Configure-NightOwlPilotSpoolerControl.ps1` altera somente a configuração local do piloto, preserva as demais propriedades, limita as três operações ao `Spooler` e reinicia o serviço do agente para recarregar a configuração. Ele **não** inicia, para ou reinicia o Spooler e não cria jobs. Executar manualmente na VM com PowerShell 7 elevado e revisar a confirmação do reinício do serviço NightOwl Agent.

Hoje `allowedServiceOperations` é uma autorização local no `agent.config.json`; as flags e o `NIGHTOWL_ADMIN_ACTION_SCOPES` centrais também precisam autorizar a ação. Não há, nesta entrega, mecanismo central versionado para distribuir essa configuração local. Uma evolução deve reutilizar o canal confiável de configuração/release do agente, com assinatura, vínculo UUID/Machine ID, revisão monotônica, allowlists por operação, auditoria de ator/escopo, aplicação atômica e preservação fail-closed das regras locais. Não enviar configurações por job genérico nem inferir autorização a partir de capability anunciada.

## Roteiro manual

1. Um gestor técnico com `manage_conpty_terminal_grant` abre o endpoint piloto e verifica o estado apresentado no painel de autorização assistida.
2. Concede/renova por até 60 minutos com motivo e referência aprovados; confirma que `admin_auth` permanece desligado.
3. O operador abre **Acessar terminal** e aprova no Tray da sessão Windows correta. Validar identidade e encerrar pelo painel.
4. O gestor revoga pelo painel e confirma fechamento da sessão ConPTY. O fluxo não inicia sessões automaticamente.
5. O operador aplica localmente o script Spooler. Aguardar heartbeat novo do UUID e Machine ID do piloto, confirmando as três capabilities de ação.
6. Abrir o Gerenciador de Serviços no endpoint, atualizar os dados e verificar que somente o Spooler aparece nas ações autorizadas. Executar os testes do serviço em janela operacional separada; este documento não autoriza ações reais de serviço.

## Limites desta entrega

- Nenhuma sessão ConPTY ou administrativa foi iniciada.
- Nenhum job de controle ou coleta foi criado.
- O script de configuração não foi executado na VM.
- Não houve alteração em produção ou no agente Windows.
- Os testes autenticados de página usam dados sintéticos locais. O gate Windows isolado captura o painel ConPTY em desktop/mobile; a captura não foi executada localmente porque Playwright não está instalado. Nenhuma produção foi acessada.
