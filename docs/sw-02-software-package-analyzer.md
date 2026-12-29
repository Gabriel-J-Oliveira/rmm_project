# SW-02 / SW-04 — Análise estática e perfis assistidos

## Escopo

O upload e a ação **Reanalisar arquivo atual** inspecionam o artefato privado sem iniciar processos. O resultado versionado fica em `SoftwarePackageRecord.metadata.analysis`, vinculado ao SHA-256 e à revisão do binário. Uma reanálise confere novamente tamanho e hash antes de guardar resultados e registra operador, revisão, hash e status na auditoria. Ela não altera aprovações do pacote ou do perfil.

Cada campo mantém valor, estado (`detected` ou `unknown`), origem e interpretação. Dados não encontrados continuam desconhecidos. Versões extraídas descrevem o pacote/arquivo, nunca comprovam a versão presente num endpoint.

## Fontes e sugestões

- MSI: `ProductName`, `Manufacturer`, `ProductVersion`, `ProductCode` e `UpgradeCode` vêm da tabela `Property`; arquitetura vem do campo de plataforma do resumo MSI. A versão é apresentada como candidata para revisão.
- EXE: arquitetura vem do cabeçalho PE; nome, fabricante, versões e demais itens disponíveis vêm de `VERSIONINFO`. Reconhecimento Inno Setup/NSIS usa marcadores estáticos e é heurístico.
- Certificados: o analisador pode mostrar certificados candidatos extraídos da tabela MSI ou do diretório de certificados PE. Isso não valida o digest Authenticode, cadeia, timestamp, revogação nem publisher. O estado continua `not_performed` e não aprova pacote, publisher ou perfil.
- MSI: sugestões de operações e detecção dependem de ProductCode. EXE: só são sugeridos argumentos de instalação para marcadores Inno Setup/NSIS reconhecidos. São rascunhos para revisão; argumentos e regras de detecção variam por fornecedor. Não há comandos universais nem uso de `UninstallString`.
- Perfis v3 podem combinar de uma a quatro evidências exatas (`all`): ProductCode MSI, chave/valor de Registro, entrada de desinstalação, versão de arquivo ou serviço conforme o tipo de pacote. Software sem versão pode ser configurado com identidade/presença e `expected_version` vazio; atualização exige um alvo de versão quando o contrato precisa verificá-la. A edição de perfis legados os converte no formulário v3 para revisão explícita; salvar cria rascunho e invalida a aprovação anterior.
- A sugestão MSI de versão conserva o valor bruto e mostra uma forma normalizada compatível com a equivalência do contrato v3 (componentes numéricos sem zeros à esquerda/finais e sufixo preservado exatamente). Nenhum valor sugerido comprova a instalação real.

## Reconciliação de operação inconclusiva

O drawer do pacote apresenta o job original, incluindo estado, erro e código de saída, junto aos registros separados de reconciliação. Para um job falho com `SOFTWARE_INSTALLED_STATE_UNCONFIRMED`, operador com acesso homologado pode solicitar reconciliação por botão. O backend aceita somente evidência autenticada, completa, posterior à tentativa e vinculada à identidade congelada. Cada evidência é auditada; o job/result original não é reescrito e nenhuma nova instalação é despachada.

No drawer, o operador pode adotar o nome detectado e copiar sugestões para o formulário de perfil. A cópia não salva nem aprova o perfil. Campos sem evidência são deixados para configuração manual. Nome amigável e versão cadastrada são informações editoriais manuais, distintas dos metadados detectados.

## Limites

`pefile==2024.8.26` e `pymsi==0.0.0rc1` são usados apenas como leitores estáticos. O EXE acima de 256 MiB mantém análise explícita como parcial, sem leitura de seus recursos; tabelas MSI e extrações de certificados também têm limites. Erros de parser retornam campos desconhecidos e aviso sanitizado. O parser MSI está em versão de pré-lançamento; fixtures locais cobrem campos e falhas, mas ainda não há um instalador MSI real incluído no repositório para validar todas as variações de vendor.

Esta análise não faz sandboxing dinâmico, verificação antimalware, validação Authenticode nem prova de compatibilidade/instalação. Essas decisões permanecem no fluxo de aprovação e nos validadores já existentes.
