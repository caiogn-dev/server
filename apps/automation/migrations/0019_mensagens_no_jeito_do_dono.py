"""Mensagens automáticas no jeito do dono (11/12/2026).

Dono: "melhorar mensagens automáticas do pedido, a formatação 'oi cliente',
<br> <br> está ruim, feia". Sai título em negrito, linha em branco no meio e
"Olá cliente"; entra o cumprimento dele ({oi} = "Oii Ana" / "Oii").

Só troca o texto padrão antigo — mensagem que o dono editou fica como está.
Textos copiados aqui (não importados): a migração não muda de comportamento
se `textos_de_aviso` mudar depois. Boas-vindas, cardápio e fora do horário
tinham o nome/link da loja gravados no texto; casam por padrão.
"""
import re

from django.db import migrations

ANTIGOS = {
    'cart_abandoned': 'Oi {customer_name}! 🛒\n\nPercebi que você deixou alguns itens no carrinho.\nTotal: *R$ {cart_total}*.\n\nDeseja finalizar agora com um cupom especial?',
    'pix_generated': '💰 *PIX Gerado!*\n\nPedido: #{order_number}\nValor: *R$ {amount}*.\n\nVocê quer receber o código aqui ou gerar um novo?',
    'pix_reminder': '⏰ O pagamento PIX ainda não foi confirmado.\n\nValor: *R$ {amount}*.\nQuer que eu envie o código de novo?',
    'pix_expired': '⚠️ O código PIX expirou.\n\nDeseja gerar um novo pagamento agora?',
    'payment_confirmed': '✅ Pagamento confirmado!\n\nPedido: #{order_number}\nValor: R$ {amount}.\n\nSeu pedido já está sendo preparado.',
    'payment_failed': '❌ O pagamento não foi identificado.\n\nDeseja gerar outro PIX ou pagar por cartão?',
    'order_confirmed': '✅ *Pedido Confirmado!*\n\nOlá {primeiro_nome}, recebemos seu pedido #{order_number}.\n\n💰 *Total:* R$ {total}\n⏱️ *Tempo:* {tempo} min\n\nVamos preparar com carinho!',
    'order_preparing': '👨\u200d🍳 *Seu pedido está sendo preparado!*\n\nOlá {primeiro_nome},\n\nPedido #{order_number} em preparação.\n⏱️ Falta aproximadamente {tempo} minutos!',
    'order_ready': '⏱️ Pedido #{order_number} está pronto!\n\n{proximo_passo}',
    'order_shipped': '🚚 Pedido #{order_number} saiu para entrega!\n\nRastreio: {tracking_code}.\nPrevisão: {delivery_estimate}.',
    'order_out_for_delivery': '🛵 *Seu pedido saiu para entrega!*\n\nOlá {primeiro_nome},\n\nPedido #{order_number} a caminho!\n📍 {endereco}',
    'order_delivered': '✨ *Pedido {entregue_ou_retirado}!*\n\nOlá {primeiro_nome},\n\nSeu pedido #{order_number} foi {entregue_ou_retirado}! 🎉\n\nEsperamos que aproveite!',
    'order_cancelled': '🛑 Pedido #{order_number} foi cancelado.\n\nSe precisar de ajuda, fale conosco aqui.',
    'feedback_request': '💬 Oi {customer_name}, gostaríamos de saber como foi.\n\nVocê pode responder esta mensagem com sua avaliação?',
}

#: Os que tinham o nome da loja / link do cardápio colados no texto.
ANTIGOS_COM_LOJA = {
    'welcome': re.compile(r"Olá \{customer_name\}! 👋\n\nBem-vindo\(a\) à \*[^\n]*\*!\nComo posso ajudar você hoje\?"),
    'menu': re.compile(r"📋 Aqui está nosso cardápio/catálogo:\n[^\n]*\n\nQualquer dúvida, basta responder aqui\."),
    'out_of_hours': re.compile(
        r"Obrigado por entrar em contato com a \*[^\n]*\*\.\n\n"
        r"No momento estamos fora do horário de atendimento\.\nResponderemos o mais breve possível!"
    ),
}

NOVOS = {
    'cart_abandoned': '{oi}! Vi que seu pedido ficou na sacola\nTotal: *R$ {cart_total}*\nVamos finalizar? ☺️',
    'pix_generated': 'Pix de *R$ {amount}* gerado 🫶\nQuer o código aqui ou prefere gerar um novo?',
    'pix_reminder': '{oi}! O Pix de *R$ {amount}* ainda não caiu aqui\nQuer que eu mande o código de novo?',
    'pix_expired': 'O código Pix expirou 😔\nQuer que eu gere um novo?',
    'payment_confirmed': 'Pagamento recebido! Muito obrigado 🫶\nSeu pedido já vai pra produção',
    'payment_failed': '{oi}! O pagamento não foi identificado 😔\nQuer que eu gere outro Pix ou prefere cartão?',
    'order_confirmed': '{oi}! Recebemos seu pedido 🫶\nTotal: *R$ {total}*\nFica pronto em uns {tempo} min',
    'order_preparing': '{oi}! Seu pedido já está sendo preparado 😋\nFica pronto em uns {tempo} min',
    'order_ready': '{oi}! Seu pedido está pronto 🫶\n{proximo_passo}',
    'order_shipped': '{oi}! Seu pedido foi enviado 🫶\nRastreio: {tracking_code}\nPrevisão: {delivery_estimate}',
    'order_out_for_delivery': '{oi}! Seu pedido saiu pra entrega 🫶\n📍 {endereco}',
    'order_delivered': 'Bom apetite! 😋\nRecebeu certinho? Qualquer coisa é só me chamar aqui 🌹',
    'order_cancelled': '{oi}, seu pedido foi cancelado\nSe quiser refazer ou tiver alguma dúvida, é só me chamar aqui 🙏',
    'feedback_request': '{oi}! Recebeu certinho? ☺️\nMe conta o que achou, sua opinião ajuda muito a gente 🫶',
    'welcome': '{oi}! Qual seria o pedido hoje? ☺️',
    'menu': 'Aqui está nosso cardápio 😋\n{menu_url}\nQualquer dúvida é só me chamar aqui',
    'out_of_hours': '{oi}! No momento estamos fora do horário 😔\nMas dá pra agendar seu pedido pelo site: {website_url}\nAssim que abrirmos eu te respondo 🫶',
}


def trocar(apps, schema_editor):
    AutoMessage = apps.get_model('automation', 'AutoMessage')
    for evento, antigo in ANTIGOS.items():
        AutoMessage.objects.filter(event_type=evento, message_text=antigo).update(message_text=NOVOS[evento])
    for evento, padrao in ANTIGOS_COM_LOJA.items():
        for mensagem in AutoMessage.objects.filter(event_type=evento).only('id', 'message_text'):
            if padrao.fullmatch(mensagem.message_text or ''):
                AutoMessage.objects.filter(pk=mensagem.pk).update(message_text=NOVOS[evento])


def desfazer(apps, schema_editor):
    """Volta os de texto fixo. Os que tinham o nome da loja ficam no novo."""
    AutoMessage = apps.get_model('automation', 'AutoMessage')
    for evento, antigo in ANTIGOS.items():
        AutoMessage.objects.filter(event_type=evento, message_text=NOVOS[evento]).update(message_text=antigo)


class Migration(migrations.Migration):
    dependencies = [('automation', '0018_avisos_de_status_texto_do_painel')]
    operations = [migrations.RunPython(trocar, desfazer)]
