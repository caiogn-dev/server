"""
MercadoPago Orders API (Checkout Transparente via Orders).
Monta um payload RICO a partir do pedido real (itens, pagador, endereço,
statement_descriptor) — melhora a aprovação e a nota de qualidade do MP.

POST https://api.mercadopago.com/v1/orders  (a SDK 2.x não expõe orders → REST).
Single-seller: usa o access_token do gateway da loja (sem OAuth por enquanto).
"""
import logging
import re
from decimal import Decimal, ROUND_DOWN
import unicodedata
import uuid
import requests

logger = logging.getLogger(__name__)

ORDERS_URL = 'https://api.mercadopago.com/v1/orders'


def split_name(full_name):
    """Primeiro nome e sobrenome para o payer do Mercado Pago.

    O sobrenome NUNCA volta vazio. A Orders API recusa o payload inteiro com
    400 `'$.payer.last_name' - length must be >= 1, but got 0`, e como PIX
    recusado cai no link de pagamento, quem digitava só "Ana" era jogado no
    checkout do Mercado Pago em vez de receber o copia-e-cola — e o cartão
    nem chegava a ser consultado. Sem sobrenome, repetimos o primeiro nome:
    é o único valor que a validação aceita sem inventar um dado falso.
    """
    parts = (full_name or '').strip().split()
    if not parts:
        return 'Cliente', 'Cliente'
    if len(parts) == 1:
        return parts[0], parts[0]
    return parts[0], ' '.join(parts[1:])


def phone_parts(phone):
    """(DDD, número) de um telefone brasileiro, ou ('', '') quando não dá.

    O MP RECUSA o pagamento inteiro com DDD vazio (`payer.phone.area_code -
    length must be >= 1`) — e telefone é opcional para ele. Então o que não
    separa em DDD + 8/9 dígitos fica de fora, e a venda segue (PIX recusado da
    Cê, CE-2612084130, 08/12).

    O "55" do começo só é DDI quando sobra um número nacional inteiro (12 ou 13
    dígitos): "55991234567" é DDD 55 (Santa Maria/RS), não DDI.
    """
    bruto = str(phone or '').strip()
    if bruto.startswith('+') and not bruto.startswith('+55'):
        return '', ''  # telefone estrangeiro (+34, +1…): o MP só quer DDD brasileiro
    digits = re.sub(r'\D', '', bruto)
    if len(digits) in (12, 13) and digits.startswith('55'):
        digits = digits[2:]
    if len(digits) in (10, 11) and digits[0] != '0' and digits[1] != '0':
        return digits[:2], digits[2:]
    return '', ''


def statement_descriptor(store):
    # Nome na fatura do cartão. Usa o descriptor da plataforma (config), não o
    # nome da loja — o lojista quer "Cardapidex". O MP só honra isto se a conta
    # também tiver "Nome para extratos" configurado.
    from django.conf import settings
    name = getattr(settings, 'MERCADO_PAGO_STATEMENT_DESCRIPTOR', '') or 'CARDAPIDEX'
    name = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode('ascii')
    name = re.sub(r'[^A-Za-z0-9 ]', '', name).upper().strip()[:13]
    return name or 'CARDAPIDEX'


def _soma_dos_itens(items):
    return sum(
        (Decimal(str(i['unit_price'])) * int(i['quantity']) for i in items),
        Decimal('0.00'),
    ).quantize(Decimal('0.01'))


def _external_code(it):
    """Código do item para a Orders API: NUNCA vazio, no máximo 30 chars.

    O MP recusa a order INTEIRA (PIX e cartão) com 400 property_value se o
    external_code vier vazio ou passar de 30 chars. Combo do PDV não tem
    product nem sku (CE-2611176730, 17/nov) — cai no id do próprio item.
    """
    sku = str(getattr(it, 'sku', '') or '').strip()[:30]
    if sku:
        return sku
    for cand in (getattr(it, 'product_id', None), getattr(it, 'id', None)):
        code = str(cand or '').replace('-', '')[:30]
        if code:
            return code
    return 'item'


def build_items(order, total=None):
    items = []
    for it in order.items.all():
        external_code = _external_code(it)
        items.append({
            'title': (it.product_name or 'Item')[:256],
            'unit_price': str(it.unit_price),
            'quantity': int(it.quantity or 1),
            'external_code': external_code,
            'category_id': 'food',
            'description': (it.product_name or '')[:256],
        })
    if not items:  # fallback: 1 item com o total
        return [{'title': f'Pedido {order.order_number}',
                 'unit_price': str(total if total is not None else order.total),
                 'quantity': 1, 'category_id': 'food'}]

    # A Orders API recusa a order INTEIRA com 400
    # `order_items_total_amount_mismatch` quando sum(items) != total_amount, e
    # total_amount é o order.total — que carrega frete e desconto. Os produtos
    # sozinhos nunca fecham a conta num pedido de delivery.
    frete = Decimal(str(getattr(order, 'delivery_fee', 0) or 0))
    if frete > Decimal('0.00'):
        items.append({
            'title': 'Taxa de entrega',
            'unit_price': str(frete.quantize(Decimal('0.01'))),
            'quantity': 1,
            'category_id': 'food',
        })

    total = Decimal(str(total if total is not None else order.total)).quantize(Decimal('0.01'))
    if _soma_dos_itens(items) != total:
        # Desconto (cupom/fidelidade) não tem item negativo na Orders API.
        # Item único consolidado: perde granularidade, mas fecha a conta —
        # e uma order recusada não tem granularidade nenhuma.
        return [{'title': f'Pedido {order.order_number}', 'unit_price': str(total),
                 'quantity': 1, 'category_id': 'food'}]
    return items


def email_aceito_pelo_mp(email):
    """O e-mail limpo, se o Mercado Pago aceitaria; senão None.

    17/set: o formulário do cartão mandou um e-mail inválido e a Orders API
    recusou a compra inteira com `invalid_payer_email` — com o e-mail válido do
    pedido ali do lado. Domínio interno de placeholder e `.local/.test/.invalid`
    também são recusados pelo MP.
    """
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    limpo = (email or '').strip()
    if not limpo:
        return None
    try:
        validate_email(limpo)
    except ValidationError:
        return None
    dominio = limpo.rsplit('@', 1)[-1].lower()
    if dominio.endswith(('.local', '.test', '.invalid')):
        return None
    from apps.stores.services.checkout_service import is_placeholder_email
    if is_placeholder_email(limpo):
        return None
    return limpo


def build_payer(order, payer_email, payer_data=None):
    payer_data = payer_data or {}
    first, last = split_name(order.customer_name)
    # O e-mail do formulário do cartão tem prioridade — mas só se o MP aceitar.
    # Senão vale o do pedido: um e-mail ruim digitado no cartão não pode custar
    # a venda de quem já tem e-mail válido na conta.
    email = email_aceito_pelo_mp(payer_email) or email_aceito_pelo_mp(order.customer_email)
    if email is None:
        email = payer_email or order.customer_email
    if (payer_email or '').strip() and email != (payer_email or '').strip():
        logger.info(
            '[mp_orders] e-mail do formulário recusado; usando o do pedido %s',
            getattr(order, 'order_number', ''),
        )
    payer = {'email': email, 'first_name': first, 'last_name': last}

    id_type = payer_data.get('identification_type') or payer_data.get('identificationType')
    id_num = payer_data.get('identification_number') or payer_data.get('identificationNumber')
    if id_type and id_num:
        payer['identification'] = {'type': id_type, 'number': re.sub(r'\D', '', str(id_num))}

    area, num = phone_parts(order.customer_phone)
    if num:
        payer['phone'] = {'area_code': area, 'number': num}

    address = _order_address(order)
    if address:
        payer['address'] = address
    # Cartão salvo: o MP exige o cliente dono do cartão. Só o servidor põe
    # este campo (ver StoreCheckoutView._build_payment_payload).
    # Com cliente, o MP já tem e-mail/nome/documento e RECUSA os dois juntos:
    # "'$.payer' - properties combination 'customer_id' and 'email' not
    # allowed" (24/11, toda compra com cartão salvo caía aí).
    if payer_data.get('customer_id'):
        return {'customer_id': str(payer_data['customer_id'])}
    return payer


def clean_document(document):
    digits = re.sub(r'\D', '', str(document or ''))
    return digits or None


def build_preference_items(order):
    """Itens no formato da preference (Checkout Pro): unit_price numérico +
    currency_id. A preference cobra a SOMA dos itens — o chamador é quem decide
    cair pro item único quando a soma diverge do valor cobrado (taxa/desconto)."""
    items = []
    for it in order.items.all():
        items.append({
            'title': (it.product_name or 'Item')[:256],
            'quantity': int(it.quantity or 1),
            'unit_price': float(it.unit_price),
            'currency_id': 'BRL',
            'category_id': 'food',
        })
    return items


#: A Orders API recusa o payload inteiro acima disto (não trunca sozinha).
LIMITE_STREET_NUMBER = 10


def numero_do_endereco(valor) -> str:
    """Número da rua no formato que a Orders API aceita.

    11/ago/2026: "Lt 11 casa 2" (12 caracteres) devolveu 400 e derrubou uma
    venda de R$ 270,37 no cartão — o MP valida `street_number` em 10 e recusa
    a ordem inteira, não o campo. Em Palmas quadra/lote/casa é o padrão do
    endereço, então isto acontece o tempo todo.

    Prefere o primeiro número (é o que serve ao antifraude); se não houver
    número nenhum, corta no limite. O endereço de entrega de verdade continua
    inteiro no pedido — isto aqui é só o que vai para o Mercado Pago.
    """
    texto = str(valor or '').strip()
    if len(texto) <= LIMITE_STREET_NUMBER:
        return texto

    encontrado = re.search(r'\d+', texto)
    if encontrado and len(encontrado.group()) <= LIMITE_STREET_NUMBER:
        return encontrado.group()

    return texto[:LIMITE_STREET_NUMBER].strip()


#: Nome por extenso → sigla. A Orders API recusa a order INTEIRA com 400
#: property_value quando payer.address.state tem mais de 2 caracteres, e o
#: storefront grava ora "TO", ora "Tocantins" (foi o que matou o CE-2608197996).
_UFS = {
    'acre': 'AC', 'alagoas': 'AL', 'amapa': 'AP', 'amazonas': 'AM',
    'bahia': 'BA', 'ceara': 'CE', 'distrito federal': 'DF',
    'espirito santo': 'ES', 'goias': 'GO', 'maranhao': 'MA',
    'mato grosso': 'MT', 'mato grosso do sul': 'MS', 'minas gerais': 'MG',
    'para': 'PA', 'paraiba': 'PB', 'parana': 'PR', 'pernambuco': 'PE',
    'piaui': 'PI', 'rio de janeiro': 'RJ', 'rio grande do norte': 'RN',
    'rio grande do sul': 'RS', 'rondonia': 'RO', 'roraima': 'RR',
    'santa catarina': 'SC', 'sao paulo': 'SP', 'sergipe': 'SE',
    'tocantins': 'TO',
}


def sigla_do_estado(valor):
    """UF de 2 letras a partir de sigla ou nome por extenso. None se não souber.

    Devolver None de propósito quando não reconhece: omitir o campo custa um
    ponto de qualidade no MP, mandar 9 caracteres custa a venda inteira.
    """
    if not valor:
        return None
    texto = str(valor).strip()
    if not texto:
        return None
    if len(texto) == 2 and texto.isalpha():
        return texto.upper()
    sem_acento = unicodedata.normalize('NFKD', texto).encode('ascii', 'ignore').decode()
    return _UFS.get(' '.join(sem_acento.lower().split()))


def _order_address(order):
    addr = order.delivery_address if isinstance(order.delivery_address, dict) else {}
    zip_code = addr.get('zip_code') or addr.get('cep') or addr.get('zip')
    street = addr.get('street_name') or addr.get('street') or addr.get('address') or addr.get('logradouro')
    number = addr.get('street_number') or addr.get('number') or addr.get('numero')
    city = addr.get('city') or addr.get('cidade')
    state = addr.get('state') or addr.get('uf') or addr.get('estado')
    address = {}
    if zip_code:
        address['zip_code'] = re.sub(r'\D', '', str(zip_code))
    if street:
        # 100 é o teto da Orders API: acima disso ela recusa o payload INTEIRO
        # com 400 `property_value` e o PIX cai no fallback de link (o pedido
        # CE-2609098839 tinha 147 caracteres). O corte antigo, em 256, passava
        # pela nossa peneira e só quebrava lá no MP.
        address['street_name'] = str(street)[:100]
    if number:
        address['street_number'] = numero_do_endereco(number)
    if city:
        address['city'] = str(city)
    uf = sigla_do_estado(state)
    if uf:
        address['state'] = uf
    return address


def build_preference_payer(order, payer_email, document=None):
    """Payer no formato da preference (name/surname, não first/last_name).
    Quanto mais dado real do comprador, melhor o score antifraude do MP."""
    first, last = split_name(order.customer_name)
    payer = {'email': payer_email or order.customer_email, 'name': first, 'surname': last}
    doc = clean_document(document)
    if doc:
        payer['identification'] = {'type': 'CPF', 'number': doc}
    area, num = phone_parts(order.customer_phone)
    if num:
        payer['phone'] = {'area_code': area, 'number': num}
    address = _order_address(order)
    if address:
        payer['address'] = address
    return payer


def _iso_ms(dt):
    return dt.isoformat(timespec='milliseconds')


def build_additional_info(order):
    """Industry data (quality score do MP): additional_info com chaves ACHATADAS
    ("payer.registration_date", "shipment.local_pickup", ...) — formato da
    Orders API, diferente do aninhado da Payments API antiga.

    Histórico do comprador por telefone: no delivery o guest checkout nem sempre
    tem email/usuário, mas o telefone é obrigatório e estável.
    """
    from apps.stores.models import StoreOrder

    history = StoreOrder.objects.filter(
        store=order.store, customer_phone=order.customer_phone,
    ).exclude(id=order.id)

    first_seen = history.order_by('created_at').values_list('created_at', flat=True).first()
    last_paid = (
        history.filter(payment_status=StoreOrder.PaymentStatus.PAID)
        .order_by('-created_at').values_list('created_at', flat=True).first()
    )

    info = {
        'shipment.local_pickup': order.delivery_method == StoreOrder.DeliveryMethod.PICKUP,
        'shipment.express': False,
        'payer.registration_date': _iso_ms(first_seen or order.created_at),
        'payer.is_first_purchase_online': first_seen is None,
        'payer.authentication_type': 'WEB',
    }
    if last_paid:
        info['payer.last_purchase'] = _iso_ms(last_paid)
    return info


def comissao_da_plataforma(store, valor):
    """Comissão do Cardapidex sobre o pagamento, ou None para não enviar nada.

    ONDE E COMO O MERCADO PAGO ACEITA (sondado com token real em 01/set)

    Na RAIZ do payload e como STRING. Dentro de `transactions.payments[]` tanto
    `marketplace_fee` quanto `application_fee` voltam `unsupported_properties`;
    na raiz, um número devolve `'$.marketplace_fee' - expected string, but got
    number` — e o MP só reclama de tipo em propriedade que ele conhece.

    SÓ COBRA DE QUEM CONECTOU POR OAUTH

    No gateway manual a loja colou a própria credencial e não há vínculo de
    marketplace com o nosso app. Na conta da PLATAFORMA o dinheiro já é nosso —
    cobrar comissão de si mesmo faz o MP recusar o pagamento INTEIRO, o que
    derrubaria o checkout das lojas do dono num deploy que só queria ligar a
    comissão de um cliente.

    ARREDONDA PARA BAIXO

    1% de R$ 35,99 é R$ 0,3599. Para cima seriam R$ 0,36 — cobrar acima do
    combinado é o erro caro num contrato de comissão. E comissão que arredonda
    para R$ 0,00 não vira campo: mandar '0.00' é oferecer ao MP um motivo de
    recusa por um campo que não queria dizer nada.
    """
    from django.conf import settings

    from apps.stores.models import StorePaymentGateway

    percentual = Decimal(str(getattr(settings, 'PLATFORM_APPLICATION_FEE_PERCENT', 0) or 0))
    if percentual <= 0:
        return None

    if getattr(store, 'usa_gateway_da_plataforma', False):
        return None

    conectada = StorePaymentGateway.objects.filter(
        store=store,
        gateway_type=StorePaymentGateway.GatewayType.MERCADOPAGO,
        connection_type=StorePaymentGateway.ConnectionType.OAUTH,
        is_enabled=True,
    ).exists()
    if not conectada:
        return None

    comissao = (Decimal(str(valor)) * percentual / Decimal('100')).quantize(
        Decimal('0.01'), rounding=ROUND_DOWN,
    )
    if comissao <= 0:
        return None
    return str(comissao)


def comissao_para_preferencia(store, valor):
    """A mesma comissão, no dialeto do Checkout Pro.

    As duas APIs do Mercado Pago discordam do TIPO e cada uma recusa o da
    outra — medido com o token real da Agrião em 01/set:

        POST /checkout/preferences  com '0.10'  → 400 invalid_field_type
        POST /v1/orders             com  0.10   → 400 expected string

    Por isso são duas funções e não uma com `str()` no fim: um único tipo
    quebraria metade dos pagamentos, e o erro só apareceria no caminho menos
    usado (o link de pagamento), muito depois do deploy.
    """
    comissao = comissao_da_plataforma(store, valor)
    return float(comissao) if comissao else None


def tipo_do_cartao(payment_method, payment_payload):
    """'debit_card' ou 'credit_card' para a Orders API.

    A view do checkout troca debit_card por 'card' antes de chegar aqui, então
    o tipo vem do payload do cartão (`payment_type`, ou o form_data do Brick);
    o método bruto 'debit_card' ainda vale para quem chama o serviço direto.
    """
    payload = payment_payload if isinstance(payment_payload, dict) else {}
    form = payload.get('form_data') or payload.get('formData') or {}
    candidatos = [
        payment_method,
        payload.get('payment_type'),
        payload.get('paymentType'),
        form.get('payment_type') if isinstance(form, dict) else None,
        form.get('paymentType') if isinstance(form, dict) else None,
    ]
    return 'debit_card' if 'debit_card' in candidatos else 'credit_card'


def _com_comissao(payload, store, valor):
    """Acrescenta a comissão ao payload só quando ela existe."""
    comissao = comissao_da_plataforma(store, valor)
    if comissao:
        payload['marketplace_fee'] = comissao
    return payload


def build_order_payload(order, *, card_token, payment_method_id, installments,
                        payer_email, payer_data=None, payment_type='credit_card'):
    payload = {
        'additional_info': build_additional_info(order),
        'type': 'online',
        'processing_mode': 'automatic',
        'total_amount': str(order.total),
        'external_reference': str(order.id),  # sem PII
        'description': f'Pedido {order.order_number} - {order.store.name}'[:256],
        'payer': build_payer(order, payer_email, payer_data),
        'items': build_items(order),
        'transactions': {
            'payments': [{
                'amount': str(order.total),
                'payment_method': {
                    'id': payment_method_id,
                    'type': payment_type,
                    'token': card_token,
                    'installments': max(1, int(installments or 1)),
                    'statement_descriptor': statement_descriptor(order.store),
                },
            }],
        },
    }
    return _com_comissao(payload, order.store, order.total)


def build_pix_order_payload(order, payer_email, payer_data=None, amount=None):
    """Payload de PIX para a Orders API.

    Espelha o build_order_payload do cartão: mesmo envelope, mesmo payer rico
    (com endereço — requisito de qualidade do MP e insumo do antifraude), só
    troca o método.

    NÃO envie `expiration_time` dentro de payment_method: a Orders API recusa
    o payload INTEIRO com 400 `unsupported_properties`. O vencimento vem
    pronto na resposta, em `date_of_expiration`.
    """
    valor = str(amount if amount is not None else order.total)
    payload = {
        'additional_info': build_additional_info(order),
        'type': 'online',
        'processing_mode': 'automatic',
        'total_amount': valor,
        'external_reference': str(order.id),  # sem PII
        'description': f'Pedido {order.order_number} - {order.store.name}'[:256],
        'payer': build_payer(order, payer_email, payer_data),
        # Itens reconciliados contra o valor COBRADO, não contra order.total:
        # cobrança parcial ou pedido editado fazem os dois divergirem, e aí a
        # Orders API recusa tudo com order_items_total_amount_mismatch.
        'items': build_items(order, total=valor),
        'transactions': {
            'payments': [{
                'amount': valor,
                'payment_method': {
                    'id': 'pix',
                    'type': 'bank_transfer',
                },
            }],
        },
    }
    # A comissão segue o valor COBRADO, não order.total: numa cobrança parcial
    # os dois divergem, e 1% do total seria comissão sobre dinheiro não recebido.
    return _com_comissao(payload, order.store, valor)


# Vocabulário do Mercado Pago → o nosso (`StorePayment.PaymentMethod`).
#
# O MP tem dois campos: `payment_type_id` (a família) e `payment_method_id` (a
# bandeira: master, visa, bolbradesco, pix). A família é o que interessa — a
# bandeira muda a cada convênio novo e não cabe no nosso vocabulário.
_TIPO_MP_PARA_METODO = {
    'credit_card': 'credit_card',
    'debit_card': 'debit_card',
    'prepaid_card': 'debit_card',
    'bank_transfer': 'pix',      # no Brasil o bank_transfer do MP é o PIX
    'ticket': 'boleto',
    'atm': 'boleto',
    'account_money': 'wallet',
    'digital_wallet': 'wallet',
    'digital_currency': 'wallet',
    'voucher_card': 'other',
}


def metodo_do_pagamento(pagamento):
    """Como o cliente pagou, no nosso vocabulário. None quando não dá para saber.

    Devolver None de propósito quando o tipo é desconhecido: chutar 'other'
    aqui apagaria um método real com o mesmo placeholder que este trabalho
    inteiro existe para eliminar. Sem tradução, o pedido mantém o que já sabia.
    """
    if not pagamento:
        return None
    tipo = (pagamento.get('payment_type_id') or '').strip()
    if not tipo:
        # A Orders API aninha em payment_method: {'id': 'pix', 'type': ...}.
        metodo = pagamento.get('payment_method') or {}
        tipo = (metodo.get('type') or '').strip()
        if not tipo and (metodo.get('id') or '') == 'pix':
            return 'pix'
    return _TIPO_MP_PARA_METODO.get(tipo)


def quem_pagou(pagamento):
    """Nome e e-mail de quem pagou, como o Mercado Pago informa. '' quando não há.

    No cartão do Checkout Pro o `payer` costuma vir sem nome; quem tem é o
    titular do cartão. E-mail pode vir mascarado ("XXXXXXXXXXX"): sem @ não serve.
    """
    pagamento = pagamento or {}
    pagador = pagamento.get('payer') or {}
    nome = ' '.join(
        parte.strip()
        for parte in (pagador.get('first_name'), pagador.get('last_name'))
        if parte and parte.strip()
    )
    if not nome:
        titular = (pagamento.get('card') or {}).get('cardholder') or {}
        nome = (titular.get('name') or '').strip()
    email = (pagador.get('email') or '').strip()
    return {'nome': nome, 'email': email if '@' in email else ''}


def extract_pix(body):
    """Puxa QR, ticket e id da resposta da Orders API. {} quando não houver."""
    pagamentos = ((body or {}).get('transactions') or {}).get('payments') or []
    if not pagamentos:
        return {}
    pagamento = pagamentos[0] or {}
    metodo = pagamento.get('payment_method') or {}
    ulid = str(pagamento['id']) if pagamento.get('id') else None
    ticket = metodo.get('ticket_url', '') or ''

    # O id da Orders API é um ULID (PAY01M0D...) e GET /v1/payments/PAY01...
    # responde 404. Quem confirma o pagamento — webhook, poller de
    # reconciliação, tasks.reconcile — consulta por `sdk.payment().get()`, que
    # só aceita o id NUMÉRICO. Salvar o ULID deixaria o cliente pagando e o
    # pedido preso para sempre em "pendente". O numérico vem no ticket_url:
    # https://www.mercadopago.com.br/payments/174584705322/ticket?...
    casado = re.search(r'/payments/(\d+)', ticket)
    numerico = casado.group(1) if casado else None

    return {
        'payment_id': numerico or ulid,
        'order_payment_id': ulid,
        'qr_code': metodo.get('qr_code', ''),
        'qr_code_base64': metodo.get('qr_code_base64', ''),
        'ticket_url': metodo.get('ticket_url', ''),
        'date_of_expiration': pagamento.get('date_of_expiration'),
    }


def create_order(access_token, payload, device_id=None, timeout=25):
    headers = {
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json',
        'X-Idempotency-Key': str(uuid.uuid4()),
    }
    if device_id:
        headers['X-meli-session-id'] = device_id
    r = requests.post(ORDERS_URL, headers=headers, json=payload, timeout=timeout)
    try:
        body = r.json()
    except ValueError:
        body = {}
    return r.status_code, body


def eh_erro_de_payload(status_code, body) -> bool:
    """True quando o MP recusou o NOSSO payload, não o cartão do cliente.

    A Orders API responde 400 com `errors[].code` de schema ('property_value',
    'validation_error', ...) quando algum campo nosso está fora do formato —
    o cartão nem chega a ser consultado. Confundir isso com recusa do emissor
    foi o que matou o pedido CE-2608113992: um `street_number` de 12
    caracteres derrubou uma venda de R$ 270,37 e sumiu com o pedido da tela.
    """
    if status_code not in (400, 422):
        return False
    erros = (body or {}).get('errors') or []
    if not isinstance(erros, list):
        return False
    return any(
        str((erro or {}).get('code', '')).lower() in ('property_value', 'validation_error', 'bad_request',
             'order_items_total_amount_mismatch', 'unsupported_properties')
        for erro in erros
    )


#: Motivo da recusa → o que o cliente precisa fazer. O texto cru do MP vinha em
#: inglês ("The following transactions failed"), e quem lê isso não descobre que
#: bastava digitar o cartão outra vez — foi o que aconteceu em 31/08 com o
#: pedido CE-2608310043 (R$ 86,39), que virou PIX depois de o cartão dar erro.
MENSAGENS_DE_RECUSA = {
    'invalid_card_token': 'Os dados do cartão expiraram. Digite o cartão de novo, por favor.',
    # 17/set (Madu): sem este texto a tela dizia "tente outro cartão" e o
    # problema era o e-mail — o cartão estava bom.
    'invalid_payer_email': 'O e-mail informado no pagamento não é válido. Confira o e-mail e tente de novo.',
    'cc_rejected_bad_filled_card_number': 'Confira o número do cartão.',
    'cc_rejected_bad_filled_date': 'Confira a data de validade do cartão.',
    'cc_rejected_bad_filled_security_code': 'Confira o código de segurança (CVV) do cartão.',
    'cc_rejected_bad_filled_other': 'Confira os dados do cartão e tente de novo.',
    'cc_rejected_insufficient_amount': 'O cartão não tem limite disponível para este valor.',
    'cc_rejected_high_risk': 'O banco não autorizou esta compra. Tente outro cartão ou pague no PIX.',
    'cc_rejected_call_for_authorize': 'Ligue para o seu banco e autorize esta compra, depois tente de novo.',
    'cc_rejected_card_disabled': 'Este cartão está desabilitado. Ligue para o seu banco ou use outro cartão.',
    'cc_rejected_card_error': 'Não conseguimos processar este cartão. Tente de novo ou use outro.',
    'cc_rejected_duplicated_payment': 'Este pagamento já foi feito. Confira o extrato antes de tentar de novo.',
    'cc_rejected_max_attempts': 'Muitas tentativas com este cartão. Use outro cartão ou pague no PIX.',
    'cc_rejected_invalid_installments': 'O cartão não aceita esse parcelamento.',
    'cc_rejected_blacklist': 'O banco não autorizou esta compra. Tente outro cartão ou pague no PIX.',
}

#: Recusa que o MP inventar amanhã não pode vazar código técnico para a tela.
RECUSA_GENERICA = 'O pagamento não foi autorizado. Tente outro cartão ou pague no PIX.'


def mensagem_de_recusa(status_detail):
    """Motivo da recusa em português, pronto para a tela do cliente."""
    return MENSAGENS_DE_RECUSA.get((status_detail or '').strip(), RECUSA_GENERICA)


def interpret(status_code, body):
    """Normaliza a resposta da Orders API → (ok, status, payment_id, status_detail)."""
    body = body or {}
    # Numa recusa 4xx a Orders API embrulha o resultado em `data` e o corpo de
    # fora só traz o genérico "The following transactions failed". O motivo de
    # verdade (`invalid_card_token`, `cc_rejected_*`) mora no pagamento.
    dados = body.get('data') if isinstance(body.get('data'), dict) else body
    payments = (dados.get('transactions') or {}).get('payments') or []
    if not payments:
        payments = ((body.get('transactions') or {}).get('payments')) or []
    pid = str(payments[0]['id']) if payments and payments[0].get('id') else None
    detail = (
        (payments[0].get('status_detail') if payments else '')
        or dados.get('status_detail')
        or body.get('status_detail')
        or ''
    )
    if status_code not in (200, 201):
        return False, 'failed', pid, (detail or body.get('message') or 'erro')
    status = body.get('status', '')
    if status == 'processed':
        return True, 'approved', pid, detail
    # in_review = análise manual antifraude do MP; segue vivo (webhook decide).
    if status in ('pending', 'action_required', 'in_review'):
        return True, 'pending', pid, detail
    return False, 'failed', pid, detail


# ── Split 1:1: comissão que o MP COBRA (/v1/payments + application_fee) ─────
#
# Medido em 23/11: a Orders API aceita `marketplace_fee` e o IGNORA (pedido da
# Agrião de 01/09: R$ 1,00 → R$ 0,99 para a loja, nenhuma cobrança da
# plataforma em `charges_details`). O campo documentado para marketplace é o
# `application_fee` da /v1/payments. Sondado com o token OAuth da Agrião em
# 23/11 (cartão falso e PIX de valor zero): a rota passa da trava de política
# — 400 de validação, não o 403 PolicyAgent de 19/08, que foi com o token da
# PLATAFORMA. Só loja OAuth com comissão ligada vem para cá.

PAYMENTS_URL = 'https://api.mercadopago.com/v1/payments'


def cobra_comissao(store):
    """True quando esta loja paga comissão ao Cardapidex (e cobra pela
    /v1/payments). Mesma regra de `comissao_da_plataforma`."""
    return comissao_da_plataforma(store, Decimal('100')) is not None


def _comissao_float(store, valor):
    comissao = comissao_da_plataforma(store, valor)
    return float(comissao) if comissao else None


def _notification_url(store):
    from django.conf import settings
    base = (getattr(settings, 'BASE_URL', '') or '').rstrip('/')
    return f'{base}/webhooks/payments/mercadopago/{store.slug}/' if base else None


def _payer_payments_api(order, payer_email, payer_data):
    """O payer da Orders API serve quase inteiro; a /v1/payments não aceita
    endereço no payer (vai em additional_info) nem customer_id."""
    payer = build_payer(order, payer_email, payer_data)
    payer.pop('address', None)
    payer.pop('customer_id', None)
    payer.pop('phone', None)
    return payer


def _additional_info_payments(order, total):
    itens = [
        {
            'id': i.get('external_code') or str(n),
            'title': i['title'],
            'quantity': int(i['quantity']),
            'unit_price': float(i['unit_price']),
            'category_id': 'food',
        }
        for n, i in enumerate(build_items(order, total=total), start=1)
    ]
    first, last = split_name(order.customer_name)
    info = {'items': itens, 'payer': {'first_name': first, 'last_name': last}}
    area, num = phone_parts(order.customer_phone)
    if num:
        info['payer']['phone'] = {'area_code': area, 'number': num}
    return info


def _payment_base(order, valor, payer_email, payer_data):
    payload = {
        'transaction_amount': float(valor),
        'description': f'Pedido {order.order_number} - {order.store.name}'[:256],
        'external_reference': str(order.id),
        'payer': _payer_payments_api(order, payer_email, payer_data),
        'additional_info': _additional_info_payments(order, valor),
    }
    fee = _comissao_float(order.store, valor)
    if fee:
        payload['application_fee'] = fee
    url = _notification_url(order.store)
    if url:
        payload['notification_url'] = url
    return payload


def build_split_card_payment(order, *, card_token, payment_method_id, installments,
                             payer_email, payer_data=None):
    payload = _payment_base(order, order.total, payer_email, payer_data)
    payload.update({
        'token': card_token,
        'payment_method_id': payment_method_id,
        'installments': max(1, int(installments or 1)),
        'statement_descriptor': statement_descriptor(order.store),
    })
    return payload


def build_split_pix_payment(order, payer_email, payer_data=None, amount=None):
    valor = amount if amount is not None else order.total
    payload = _payment_base(order, valor, payer_email, payer_data)
    payload['payment_method_id'] = 'pix'
    return payload


def build_split_pix_avulso(store, valor, *, external_reference, description,
                           payer_email, payer_name):
    """PIX SEM pedido (sacola da casa, carteira) pela /v1/payments com a
    comissão. A Orders API recusa ':' no external_reference (`casa:<id>`) e
    ignoraria a comissão; a /v1/payments aceita os dois."""
    first, last = split_name(payer_name or 'Cliente')
    payload = {
        'transaction_amount': float(valor),
        'description': (description or f'Cobranca - {store.name}')[:256],
        'external_reference': external_reference,
        'payment_method_id': 'pix',
        'payer': {'email': payer_email, 'first_name': first, 'last_name': last},
    }
    fee = _comissao_float(store, valor)
    if fee:
        payload['application_fee'] = fee
    url = _notification_url(store)
    if url:
        payload['notification_url'] = url
    return payload


def create_payment(access_token, payload, device_id=None, timeout=25):
    headers = {
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json',
        'X-Idempotency-Key': str(uuid.uuid4()),
    }
    if device_id:
        headers['X-meli-session-id'] = device_id
    r = requests.post(PAYMENTS_URL, headers=headers, json=payload, timeout=timeout)
    try:
        body = r.json()
    except ValueError:
        body = {}
    return r.status_code, body


def interpret_payment(status_code, body):
    """(ok, 'approved'|'pending'|'failed', payment_id, detalhe) — mesmo
    contrato de `interpret` para o checkout não saber qual API respondeu."""
    body = body or {}
    pid = str(body['id']) if body.get('id') else None
    detalhe = body.get('status_detail') or ''
    if status_code not in (200, 201):
        return False, 'failed', pid, detalhe or body.get('message') or 'erro'
    estado = body.get('status')
    if estado == 'approved':
        return True, 'approved', pid, detalhe
    if estado in ('pending', 'in_process', 'authorized', 'in_mediation'):
        return True, 'pending', pid, detalhe
    return False, 'failed', pid, detalhe


def extract_pix_payment(body):
    body = body or {}
    dados = ((body.get('point_of_interaction') or {}).get('transaction_data')) or {}
    return {
        'payment_id': str(body['id']) if body.get('id') else None,
        'qr_code': dados.get('qr_code', '') or '',
        'qr_code_base64': dados.get('qr_code_base64', '') or '',
        'ticket_url': dados.get('ticket_url', '') or '',
        'date_of_expiration': body.get('date_of_expiration'),
    }
