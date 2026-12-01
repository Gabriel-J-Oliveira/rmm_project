# RC49-08B — Catálogo de perfis de impressão

## Escopo entregue

O incremento acrescenta à Central de Software uma aba **Perfis de impressão** para registrar configurações desejadas tipadas, versionadas e auditáveis. Um perfil tem UUID estável; cada alteração cria revisão imutável em rascunho com hash SHA-256 canônico. Aprovação e revogação exigem permissão própria e motivo, e preservam autor, aprovador, revogador e horários. A edição de uma revisão nunca reescreve seu conteúdo nem reaproveita a aprovação anterior.

O esquema v1 oferece fila compartilhada UNC e destino TCP/IP com endereço/porta, escopo de máquina ou usuário, nome amigável separado dos identificadores técnicos e três estratégias de driver: gerenciado pelo servidor, pacote MSI/EXE aprovado no NightOwl ou driver compatível já presente no endpoint. Pacotes são referenciados por UUID e a revisão inclui snapshot de revisão/hash/metadados; o binário continua no armazenamento privado da Central de Software. A aprovação do pacote não substitui a política de confiança do publisher.

Referências INF/CAT são metadados informativos. Não constituem validação de assinatura, confiança, autorização de driver nem instrução de instalação. Este incremento não executa configuração de impressoras, instala drivers, cria jobs ou altera endpoints.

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

A PR #94 permanece responsável pela migration `0072_intelligent_execution_policies`. A migration deste incremento deve usar o próximo número linear, `0073_rc49_printer_profiles`, dependente de `agents.0072_intelligent_execution_policies`, após a integração da #94. Não foi criado um ramo de migration concorrente nem se deve editar migration integrada. Antes de publicar a migration, sincronizar esta branch com a main que contém a #94, gerar/verificar o grafo e executar `makemigrations --check --dry-run`.

## Limites e próximos passos

Ainda não existe capability, executor, job ou política operacional para aplicação dos perfis. Estratégia `approved_package` referencia somente pacote MSI/EXE aprovado; o backend não declara que o pacote contém um driver válido e não instala INF/CAT. Catálogo de grupos/escopos dinâmicos, integração com políticas e AD, detecção de conflito GPO, instalação/reparo/remoção de fila e validação funcional de impressão permanecem futuros incrementos. Não foi realizada homologação em endpoint ou instalação de driver real.
