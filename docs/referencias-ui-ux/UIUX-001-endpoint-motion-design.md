# UIUX-001 — Motion Design para a tela de Endpoint

**Prioridade de referência:** alta. **Estado:** intenção aprovada pelo responsável em 07/12/2026; aplicação concreta ainda não decidida. Não iniciar implementação por este registro.

## Fonte e preservação

- Autor atribuído pelo nome do arquivo fornecido: Maxim Kuznetsov, perfil `@disarto_max`.
- Publicação indicada pelo responsável: [X — vídeo 2](https://x.com/disarto_max/status/2129621418497188016/video/2).
- Identificação adicional associada ao nome do arquivo: [2129618739586871296](https://x.com/disarto_max/status/2129618739586871296) (link derivado do identificador do arquivo, não verificado independentemente).
- Arquivo original enviado na conversa: `Maxim_Kuznetsov_-_UI_elements_collection_1-2129618739586871296.mp4`.
- Duração: 25,718 s; resolução: 3024 × 1896; tamanho: 10.086.373 bytes.
- SHA-256: `e1e64cbcd6e1aa76d0b5921e759c79b53e87845840d5c5775a1792b7a4bc0162`.
- O MP4 foi inspecionado localmente por amostragem de quadros, mas **não está incluído nesta PR**: a integração usada não transfere o binário anexado, e o repositório está público. Preservar a cópia original fornecida pelo responsável em armazenamento autorizado; não depender apenas do link externo.

## O que queremos preservar

O componente “Load plan” demonstra ocupação de um contêiner com carga em perspectiva isométrica, lista de grupos, toggles, métricas e feedback. O interesse para o NightOwl está no **comportamento e na coordenação visual**, não na reprodução literal de uma ferramenta logística.

| Tempo aproximado | Evidência visual observada |
|---|---|
| 00–04 s | Hover na representação espacial e tooltip contextual escuro; a linha correspondente recebe destaque laranja. Ocupação inicialmente em 75%. |
| 04–08 s | Destaque seletivo de volumes em laranja e correspondência entre lista e visualização; barras e indicadores preservam o contexto. |
| 08–16 s | Desativação sequencial de grupos; representação, métricas de ocupação/peso, indicadores, controles e mensagens acompanham as mudanças. Estados observados em 54%, 41%, 18% e 0%. |
| 16–24 s | Estado vazio mantém a estrutura do contêiner; reativação progressiva reconstrói a carga e as métricas até 75%. Notificações aparecem abaixo do card. |
| 24–25,7 s | Retorno à composição original e encerramento sem ruptura da estrutura visual. |

Tempos aproximados a partir de amostras a cada dois segundos. A biblioteca, o código, as curvas de easing e as durações de animação originais não foram identificados.

## Direção para a tela de Endpoint

O responsável deseja que a tela de Endpoint explore esse nível de Motion Design. O componente específico, layout e significado dos objetos ainda serão escolhidos. A referência deve ser consultada antes de qualquer proposta de redesign dessa tela.

Princípios a explorar:

1. **Motion funcional:** a animação representa mudança de estado ou relação entre dados, não decoração.
2. **Interação coordenada:** hover, foco e seleção em uma lista realçam a entidade correspondente em uma visualização, e vice-versa.
3. **Continuidade espacial:** entrada, saída, reordenação e estados vazios mantêm uma estrutura reconhecível; não substituir a tela inteira por um flash.
4. **Feedback integrado:** indicadores, contadores, gráficos, estados e notificações acompanham o mesmo evento; distinguir solicitação, execução, resultado confirmado e falha.
5. **Hierarquia visual:** superfície neutra, destaque seletivo, tipografia legível e cor semântica conforme o design system NightOwl; não copiar obrigatoriamente a paleta laranja.
6. **Transições reversíveis e interrompíveis:** interações rápidas não acumulam animações nem deixam estado visual inconsistente.

## Hipóteses de adaptação (não aprovadas como escopo)

- Inventário de hardware e componentes do endpoint: visualização espacial ou esquemática conectada a uma lista de detalhes.
- Armazenamento: distribuição de capacidade, seleção de volumes/categorias e preview de limpeza, com distinção explícita entre estimativa e resultado.
- Serviços, telemetria e processos: realce contextual, mudanças suaves de status, detalhes revelados sob demanda.
- Histórico de ações do agente: transições entre queued, running, success, failure e estados inconclusivos, sem inventar progresso.

Avaliar primeiro CSS/SVG e Alpine.js conforme a arquitetura existente; considerar GSAP ou Three.js somente se o protótipo demonstrar benefício funcional. Não escolher 3D apenas por semelhança com a referência.

## Critérios de avaliação futura

- Protótipo isolado com dados fictícios, mantendo funcionalidades e hierarquia da tela.
- Comparar fluxo atual e proposto; verificar legibilidade, resposta a foco/teclado, touch e `prefers-reduced-motion`.
- Evitar bloquear interação, animar propriedades que provoquem layout repetidamente, ou fazer polling/render redundante; testar estabilidade e desempenho no desktop e mobile.
- Animações nunca devem disparar operações administrativas nem simular confirmação de ações pendentes. Manter backend, RBAC e contratos existentes independentes da apresentação.
- Revisar com o responsável antes de implementar; registrar decisão, componente escolhido e testes visuais.

**Fora de escopo desta referência:** deploy, mudança de flags, execução em endpoints, novas funcionalidades da RC49 e decisão definitiva sobre tecnologia ou layout.
