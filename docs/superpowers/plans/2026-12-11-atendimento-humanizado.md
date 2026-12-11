# Atendimento humanizado — plano

> Execução nativa nesta sessão (o dono disse "go"). Spec:
> `docs/superpowers/specs/2026-12-11-atendimento-humanizado-design.md`.

**Goal:** tudo que sai do WhatsApp da loja soa como o dono; o bot atende como ele.
**Stack:** server2 (Django), dados de produção só leitura, PDF local.

## Restrições globais
- Copy em pt-BR, R$ com vírgula, sem título em negrito com emoji, no máximo uma linha em branco entre blocos.
- Conversas de clientes não saem do servidor; o PDF troca nome e telefone.
- Hot deploy de server2 só pelo script que o dono roda (o classificador bloqueia o meu).

## Foco de revisão
1. Pedido iFood sem "Ligar para" (cliente com telefone real) — a linha do cliente mostra o telefone.
2. Observação que é só texto do cliente ("casa de esquina") — continua no texto do entregador.
3. Pedido a cobrar com troco — o valor a cobrar e o troco continuam (único preço que fica).
4. Conversa em modo humano — nenhuma mensagem nova do bot entra por cima do dono.
5. Cliente pergunta a sério "é robô?" — o bot não nega.

### Tarefa 1 — texto do entregador e da rota
- Modify `apps/stores/services/mensagem_do_entregador.py`: `texto_para_entregador(order) -> str` passa a abrir com o cabeçalho da sacola (marca; no iFood/99 "· iFood #1567" no lugar do número interno), linhas sem linha em branco dentro da parada, CEP só quando real, `_observacao_para_entregador(notas) -> str` tira as partes de sistema do iFood/99 (`(pago online)`, `Cupom R$`, `CPF/CNPJ na nota`, `Código de coleta`, `Este pedido foi gerado automaticamente`) e mantém `Ligar para…`, `Código de entrega…` e o texto livre do cliente; mapa `https://maps.google.com/?q=lat,lng`.
- Modify `apps/entregas/services/fluxo.py:texto_da_rota` para usar o cabeçalho de `texto_para_entregador` (sem duplicar).
- Test: `apps/stores/tests/test_mensagem_do_entregador.py` (+ testes de rota que assertam o texto).

### Tarefa 2 — extração e análise do atendimento
- Script só leitura `scripts/extrair_atendimento.py` (roda dentro do pastita_web): conversas com resposta do dono (painel `whatsapp_inbox_page|whatsapp_inbox_comando` + eco do app Business, identificado pelo `content` do eco), com as mensagens do cliente em volta, nome/telefone trocados por "Cliente N" → JSON local fora do repo (`/home/graco/WORK/backups-dados/atendimento/`).
- Leitura e síntese → `docs/atendimento/` (fora do git se tiver trecho de cliente): guia de tom, frases do dono, perguntas frequentes com a resposta dele, situações (atraso, reclamação, endereço, pagamento, cardápio) → PDF.
- Os melhores pares viram `AgentKnowledgeEntry` manuais (comando de management, idempotente).

### Tarefa 3 — mensagens automáticas do pedido no tom do dono
- Localizar o gerador das mensagens `order_*`, `feedback_request`, `cart_reminder`, `pix_reminder`, `reengagement`; reescrever o texto; testes do texto por evento.

### Tarefa 4 — bot como atendente
- Fallback (`intents/handlers/fallback.py:240`, `unified_service.py:1398`, `_ultimo_recurso`) sem botão "Atendente": texto do dono; interativo só localização e cardápio.
- Persona no prompt do LLM com o guia de tom da tarefa 2 e a regra do robô.
- Raiva forte detectada → modo humano + aviso ao dono; fora disso o bot segue.

### Tarefa 5 — dono testa como cliente
- Caminho de teste (número do dono ou simulador do painel) e roteiro curto.
