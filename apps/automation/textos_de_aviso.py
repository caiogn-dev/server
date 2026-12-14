"""Texto dos avisos de status do pedido — o mesmo que o dono vê no painel.

Até 19/10/2026 a tela "Modelos de mensagem" do painel mostrava uma lista fixa
do front, e o que saía para o cliente era outra coisa (a AutoMessage da loja,
com o texto padrão antigo). A Maria Vitória, de RETIRADA, recebeu "Em breve
estará a caminho!". Os textos abaixo são os do painel, preenchidos com dado
real do pedido; linha cujo dado falta some inteira.
"""
import re

#: Textos padrão das mensagens automáticas, por evento. Chaves entre chaves simples.
#:
#: No jeito do dono (11/12, estudo de ~11 mil mensagens dele): curto, sem
#: título em negrito, sem linha em branco no meio, sem "Olá cliente" — `{oi}`
#: vira "Oii Ana" ou só "Oii". Negrito só no valor. Emoji afetivo no fim.
TEXTOS_PADRAO = {
    'welcome': "{oi}! Qual seria o pedido hoje? ☺️",
    'menu': "Aqui está nosso cardápio 😋\n{menu_url}\nQualquer dúvida é só me chamar aqui",
    'out_of_hours': (
        "{oi}! No momento estamos fora do horário 😔\n"
        "Mas dá pra agendar seu pedido pelo site: {website_url}\n"
        "Assim que abrirmos eu te respondo 🫶"
    ),
    'cart_abandoned': (
        "{oi}! Vi que seu pedido ficou na sacola\n"
        "Total: *R$ {cart_total}*\n"
        "Vamos finalizar? ☺️"
    ),
    'pix_generated': "Pix de *R$ {amount}* gerado 🫶\nQuer o código aqui ou prefere gerar um novo?",
    'pix_reminder': "{oi}! O Pix de *R$ {amount}* ainda não caiu aqui\nQuer que eu mande o código de novo?",
    'pix_expired': "O código Pix expirou 😔\nQuer que eu gere um novo?",
    'payment_confirmed': "Pagamento recebido! Muito obrigado 🫶\nSeu pedido já vai pra produção",
    'payment_failed': "{oi}! O pagamento não foi identificado 😔\nQuer que eu gere outro Pix ou prefere cartão?",
    'order_confirmed': (
        "{oi}! Recebemos seu pedido 🫶\n"
        "Total: *R$ {total}*\n"
        "Fica pronto em uns {tempo} min"
    ),
    'order_preparing': "{oi}! Seu pedido já está sendo preparado 😋\nFica pronto em uns {tempo} min",
    'order_ready': "{oi}! Seu pedido está pronto 🫶\n{proximo_passo}",
    'order_shipped': "{oi}! Seu pedido foi enviado 🫶\nRastreio: {tracking_code}\nPrevisão: {delivery_estimate}",
    'order_out_for_delivery': "{oi}! Seu pedido saiu pra entrega 🫶\n📍 {endereco}",
    'order_delivered': "Bom apetite! 😋\nRecebeu certinho? Qualquer coisa é só me chamar aqui 🌹",
    'order_cancelled': "{oi}, seu pedido foi cancelado\nSe quiser refazer ou tiver alguma dúvida, é só me chamar aqui 🙏",
    'feedback_request': "{oi}! Recebeu certinho? ☺️\nMe conta o que achou, sua opinião ajuda muito a gente 🫶",
}


def oi(nome: str = '') -> str:
    """"Oii Ana" com o primeiro nome; só "Oii" sem nome — nunca "Olá cliente"."""
    nome = (nome or '').strip()
    if not nome or nome.lower() == 'cliente' or not any(c.isalpha() for c in nome):
        return 'Oii'
    return f'Oii {nome.split()[0].capitalize()}'


_CHAVE = re.compile(r'\{(\w+)\}')


def renderizar_aviso(texto: str, contexto: dict) -> str:
    """Troca `{chave}` pelo valor. Linha com chave conhecida e vazia some.

    Chave que não está no contexto fica como está — o texto é do dono, e
    apagar uma linha que ele escreveu por causa de um nome errado esconderia o
    erro em vez de mostrá-lo.
    """
    linhas = []
    for linha in (texto or '').split('\n'):
        chaves = _CHAVE.findall(linha)
        if any(c in contexto and contexto[c] in (None, '') for c in chaves):
            continue
        linhas.append(_CHAVE.sub(
            lambda m: str(contexto[m.group(1)]) if m.group(1) in contexto else m.group(0),
            linha,
        ))
    resultado = '\n'.join(linhas)
    resultado = re.sub(r'\n{3,}', '\n\n', resultado)
    return resultado.strip()


def _reais(valor) -> str:
    try:
        return f"{float(valor):,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.')
    except (TypeError, ValueError):
        return ''


def _endereco(endereco) -> str:
    if not endereco:
        return ''
    if isinstance(endereco, str):
        return endereco
    if not isinstance(endereco, dict):
        return ''
    if endereco.get('formatted'):
        return str(endereco['formatted'])
    rua = endereco.get('street') or endereco.get('address') or ''
    partes = [
        f"{rua}, {endereco['number']}" if rua and endereco.get('number') else rua,
        endereco.get('complement'),
        endereco.get('neighborhood'),
        endereco.get('city'),
    ]
    return ' - '.join(str(p) for p in partes if p)


def _link_do_pedido(pedido) -> str:
    """Página do pedido no cardápio — onde o cliente vê o entregador (11/12)."""
    token = getattr(pedido, 'access_token', '') or ''
    if not token or not pedido.store_id:
        return ''
    from apps.stores.services.links_da_vitrine import link_da_vitrine
    return link_da_vitrine(pedido.store, f'orders/{token}')


def com_link_para_acompanhar(texto: str, pedido, status: str) -> str:
    """No "saiu para entrega", o link da página do pedido vai junto.

    É por ela que o cliente vê "Saiu com Felipe · 2 entregas antes da sua" e
    o mapa. Se o dono já pôs `{link_do_pedido}` no texto, não repete.
    """
    if status != 'out_for_delivery' or pedido.delivery_method in ('pickup', 'digital'):
        return texto
    link = _link_do_pedido(pedido)
    if not link or link in (texto or ''):
        return texto
    return f'{texto}\nAcompanhe a entrega: {link}'


def variaveis_do_pedido(pedido) -> dict:
    """Variáveis que os avisos de status entendem, com o dado do pedido."""
    eh_retirada = pedido.delivery_method in ('pickup', 'digital')
    nome = (pedido.customer_name or '').strip()
    tempo = pedido.prep_minutes
    if tempo is None:
        tempo = getattr(pedido.store, 'default_prep_minutes', 0) if pedido.store_id else 0
    return {
        'customer_name': nome,
        # Sem nome, "Olá cliente," — sumir com a linha levaria junto o número
        # do pedido ("Olá {primeiro_nome}, recebemos seu pedido #...").
        'primeiro_nome': nome.split()[0].capitalize() if nome else 'cliente',
        'oi': oi(nome),
        'order_number': pedido.order_number,
        'order_total': pedido.total,
        'total': _reais(pedido.total),
        'tempo': tempo or '',
        'endereco': '' if eh_retirada else _endereco(pedido.delivery_address),
        'entregue_ou_retirado': 'retirado' if eh_retirada else 'entregue',
        'proximo_passo': 'Pode vir buscar!' if eh_retirada else 'Já já sai pra entrega!',
        'link_do_pedido': _link_do_pedido(pedido),
    }
