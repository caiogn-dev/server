# Atendimento humanizado — desenho curto (11/12/2026)

## Por quê
O dono quer que tudo que sai do WhatsApp da loja pareça escrito por ele. Hoje
as mensagens são de sistema (título em negrito com emoji, "Olá Ana," sozinho,
linha em branco entre tudo, "R$ 59.37", "Entrega: Entrega"), a rota do
entregador leva a observação inteira do iFood (PIX, cupom, CEP 00000000) e,
quando o bot não entende, manda "Como posso te ajudar? 👇 [Cardápio] [Atendente]"
(192 vezes até 11/12).

## O que muda (ordem aprovada pelo dono 11/12)
1. **Rota e texto do entregador**: sem preço (só o valor a cobrar na porta),
   iFood/99 com a sacola no cabeçalho ("Agrião · iFood #1567"), observação do
   iFood limpa (fica só "Ligar: 0800…, código …"), sem CEP 00000000, link do
   mapa curto.
2. **Análise do atendimento do dono**: mensagens dele pelo painel
   (`whatsapp_inbox_page`/`whatsapp_inbox_comando`) E pelo celular (eco do app
   Business, COEX), com o que o cliente disse antes. Sai um PDF LOCAL (nomes e
   telefones trocados, não publicar) com tom, frases, perguntas frequentes e
   como ele respondeu; os melhores pares viram `AgentKnowledgeEntry` manuais
   (a mini RAG que o prompt já injeta — "Ensinar o bot", set/28).
3. **Mensagens automáticas do pedido** reescritas no tom medido em 2: curtas,
   sem título, uma ou duas linhas, R$ com vírgula.
4. **Bot como atendente**: some a saudação/fallback com botão "Atendente";
   botões interativos só de **localização** e **cardápio**; quando não sabe,
   responde como o dono ("deixa eu ver aqui e já te falo"). Passa para o dono
   (modo humano + aviso no painel) **só quando o cliente está muito bravo**.

## Limites
- O bot fala como o dono e não se anuncia como robô; se o cliente perguntar a
  sério se é robô, não nega (atendimento automático da loja, o dono entra se
  precisar).
- Conversas de clientes não saem do servidor (PDF local; LLM continua NVIDIA NIM).
- Sem template novo da Meta: dentro da janela de 24 h tudo é texto/interativo.

## Pronto quando
- Testes de cada parte verdes; deploy pelo script do dono (server2).
- O dono consegue testar como cliente (número dele ou simulador do painel).
