# UIUX-002 — Kanban board / Motion Design

**Estado:** referência solicitada pelo responsável; aplicação concreta a definir. Complementa [UIUX-001](UIUX-001-endpoint-motion-design.md). Não autoriza implementação.

## Origem e preservação

- Atribuição pelo nome dos arquivos: Nazday; marca visível na demonstração: UI Stacks.
- Título visível: “Kanban board”. Legenda: “Drag a card across and both counts roll”.
- Identificador de publicação extraído do nome: `2129808219367432192`. [Localizador no X](https://x.com/i/status/2129808219367432192) (derivado do identificador; acesso não verificado).
- Arquivo: `Nazday_-_All_four_are_on_part_of_460+_animated_React_components._Paste_the_cod..._1-2129808219367432192.mp4`.
- Segundo arquivo: mesmo nome com sufixo ` (1)`. Ambos têm exatamente 1.449.945 bytes e o mesmo SHA-256: `e628556de6a1b159e9410040d9847050998126a8b6ac91885902c60f45060e75`. São cópias idênticas; manter uma única referência.
- Duração: 8,333 s. Resolução: 2160 × 2700. Codec: H.264.
- O arquivo demonstra apenas o componente número 1; o texto truncado do nome menciona quatro componentes, mas os demais não estão presentes no vídeo enviado.
- MP4 não incluído no repositório público. Preservar original em armazenamento autorizado; não depender exclusivamente do link externo.

## Sequência visual observada

| Tempo aproximado | Comportamento |
|---|---|
| 0–1,4 s | Duas colunas, “In progress” (3) e “Todo” (2), sobre fundo grafite. Cursor se aproxima do terceiro cartão da primeira coluna. |
| 1,4–2,8 s | Cartão “Dark mode check for the Order summary” é elevado, acompanha o cursor com sombra e deixa indicação espacial da posição. É movido à segunda coluna. |
| 2,8–4,2 s | Cartão encaixa no destino; as alturas das colunas se ajustam e os contadores passam de 3/2 para 2/3. |
| 4,2–5,6 s | Movimento reverso: cartão acompanha o cursor de volta, com espaço reservado na região de destino. |
| 5,6–8,33 s | Cartão retorna à posição original; contadores voltam a 3/2 e a composição recupera sua geometria inicial. |

Análise por amostragem de quadros a intervalos de aproximadamente 0,7 s. A legenda anuncia animação de rolagem dos números; o vídeo mostra os valores antes/depois da transferência. Duração exata, easing e biblioteca não verificados. A menção a React no nome do arquivo não estabelece a tecnologia específica de animação.

## Características a preservar

1. **Arraste com continuidade espacial:** manter o mesmo cartão visual durante o deslocamento; elevação discreta e sombra sinalizam o elemento manipulado.
2. **Placeholder e layout animado:** reservar espaço no destino, reorganizar os elementos vizinhos suavemente e animar a altura das colunas.
3. **Contadores sincronizados:** atualizar origem e destino juntos; explorar transição numérica tipo rolling counter com máscara, sem reiniciar todo o cabeçalho.
4. **Reversibilidade:** a operação inversa recupera o estado visual sem salto ou perda de identidade.
5. **Hierarquia:** superfícies grafite, cartões discretos, metadados compactos, ícones e avatares de escala reduzida. Adaptar ao design system do NightOwl; não copiar a interface literalmente.

## Hipóteses para o NightOwl (não aprovadas como implementação)

- **Endpoint:** cartões de ações ou incidentes, histórico operacional, estados de jobs com reorganização animada e contadores sincronizados.
- **Tickets:** Kanban de chamados com drag-and-drop apenas para transições de estado autorizadas; atualização dos contadores por coluna.
- **Campanhas:** cartões representando endpoints e transições de estado recebidas do backend. Não permitir arraste para simular execução, conclusão ou mudança não autorizada de status.
- Reutilizar rolling counters, elevação de cartão e animação de layout como padrões independentes, mesmo sem Kanban completo.

## Critérios técnicos e de avaliação

- Prototipar com dados fictícios; manter identidade estável dos itens, foco, navegação por teclado e alternativa ao arraste para touch/acessibilidade.
- Coordenar placeholders, transformações, contadores e atualização de dados em um único estado consistente; tratar cancelamento, arraste inválido, conflito, falha de persistência e interação rápida.
- Contadores devem refletir dados reais; transições pendentes não podem fingir confirmação de backend. Não associar gestos de apresentação a execução de jobs.
- Avaliar CSS/SVG/Alpine.js e animação FLIP antes de introduzir bibliotecas; React não é requisito. Considerar dependência adicional apenas com benefício demonstrado.
- Respeitar `prefers-reduced-motion`, limitar reflows e preservar desempenho em listas extensas e mobile.
- Revisar em conjunto com as skills de Motion Design, Motion Engineering, Motion Review e design system existentes.

**Decisão em aberto:** qual componente da tela de Endpoint ou outro fluxo receberá essa linguagem de movimento. Não há autorização para alterar código, backend, migrations ou deploy.
