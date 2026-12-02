# RC49-08B — Catálogo de perfis de impressão

## Escopo entregue

O incremento acrescenta à Central de Software uma aba **Perfis de impressão** para registrar configurações desejadas tipadas, versionadas e auditáveis. Um perfil tem UUID estável; cada alteração cria revisão imutável em rascunho com hash SHA-256 canônico. Aprovação e revogação exigem permissão própria e motivo, e preservam autor, aprovador, revogador e horários. A edição de uma revisão nunca reescreve seu conteúdo nem reaproveita a aprovação anterior.

O contrato de configuração v2 oferece fila compartilhada UNC e destino TCP/IP, escopo de máquina ou usuário e três estratégias de driver: gerenciado pelo servidor, pacote MSI/EXE aprovado no NightOwl ou driver compatível já presente no endpoint. Para TCP/IP, o perfil registra endereço, nome técnico da fila e protocolo explícito RAW ou LPR. RAW exige sua porta; LPR exige porta, fila remota e opção booleana de byte counting. O formulário não escolhe silenciosamente o protocolo nem presume nomes, destinos ou parâmetros do FollowMe. Perfis TCP antigos em schema v1 continuam visíveis como histórico, mas exigem uma nova revisão com protocolo e parâmetros explícitos antes de poderem ser resolvidos para uso futuro.

Estratégias `preinstalled` e `approved_package` exigem arquitetura conhecida declarada (`x86`, `x64` ou `arm64`). A declaração do operador não comprova compatibilidade real do driver com o endpoint; essa validação depende do futuro executor. Para driver gerenciado pelo servidor, a arquitetura é informada pelo servidor e não é apresentada como verificada pelo NightOwl. Pacotes são referenciados por UUID e a revisão inclui snapshot de revisão/hash/metadados; o binário continua no armazenamento privado da Central de Software. A aprovação do pacote não substitui a política de confiança do publisher.

Referências INF/CAT são metadados informativos. Não constituem validação de assinatura, confiança, autorização de driver nem instrução de instalação. Revisões são imutáveis também por operações de atualização em QuerySet; a única limpeza de relacionamento permitida é SET_NULL de uma conta removida, preservando o snapshot de nome de operador. Criar uma nova revisão após revogação mantém a revisão revogada e suas evidências intactas. Revisão, aprovação e pacote são bloqueados em ordem consistente (perfil → revisão → pacote) nas operações de perfil; novas referências aprovadas também recalculam o digest canônico antes de retornar a configuração. Este incremento não executa configuração de impressoras, instala drivers, cria jobs ou altera endpoints.

## API e permissões

- `GET /software/printer-profiles/` lista perfis e pacotes de driver aprovados disponíveis para referência.
- `GET /software/printer-profiles/<uuid>/` retorna a configuração e o histórico.
- `POST /software/printer-profiles/create/` cria perfil/revisão inicial.
- `POST /software/printer-profiles/<uuid>/revise/` cria nova revisão com controle otimista `expected_revision`.
- `POST /software/printer-profiles/<uuid>/revisions/<n>/approve/` aprova revisão corrente com motivo.
- `POST /software/printer-profiles/<uuid>/revisions/<n>/revoke/` revoga revisão aprovada com motivo.

Todas as rotas exigem sessão de operador técnico. Leitura, criação, edição, aprovação e revogação usam permissões Django distintas. Mutações são POST autenticadas e protegidas por CSRF. O corpo JSON tem limite de 64 KiB; campos desconhecidos e valores fora do schema fechado são rejeitados. Alterações e seus eventos de auditoria são atômicos: se o evento não for persistido, a mutação é revertida.

## Inventário e GPO

O inventário observado permanece na infraestrutura da RC49-08A. O perfil é apenas estado desejado; a implementação não compara nem corrige automaticamente inventário e configuração. Origem por GPO não é inferida pelo nome de fila ou driver. Conflitos e precedência de GPO precisarão ser tratados no executor futuro, que deve preservar configuração administrada externamente.

## Migrations e coordenação

A migration `0073_rc49_printer_profiles` depende linearmente de `0072_intelligent_execution_policies`. Os ajustes de contrato v2 e validação usam o JSON já persistido; não requerem migration nem modificam a 0073.

## Limites e próximos passos

Ainda não existe capability, executor, job ou política operacional para aplicação dos perfis. Estratégia `approved_package` referencia somente pacote MSI/EXE aprovado; o backend não declara que o pacote contém um driver válido e não instala INF/CAT. Catálogo de grupos/escopos dinâmicos, integração com políticas e AD, detecção de conflito GPO, instalação/reparo/remoção de fila e validação funcional de impressão permanecem futuros incrementos. Não foi realizada homologação em endpoint ou instalação de driver real.
