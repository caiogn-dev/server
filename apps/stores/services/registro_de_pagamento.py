"""Registrar dinheiro recebido FORA do sistema: espécie, maquininha, PIX direto.

Por que uma cobrança (`StorePayment`) e não só o rótulo, como o "Pagamento
lançado" faz: o registro tem VALOR. Pedido de R$ 100 com R$ 30 de PIX e R$ 70
em dinheiro só fecha se os R$ 70 existirem em algum lugar — e o lugar das
cobranças é `StorePayment` (`amount_paid` já é derivado dele).

Isto NÃO cria segundo livro-caixa:
- a receita continua lendo `payment_status` (metrics/definicoes.py);
- o relatório de pagamentos (`analytics_views`) soma cobranças dos pedidos de
  receita e soma à parte só os pedidos SEM cobrança — um pedido nunca está nos
  dois lados.

O rótulo segue a MESMA trava do webhook (`_handle_storepayment_webhook`): só
vira `paid` quando o recebido cobre o total. Diferença deliberada: pedido que
já estava `paid` nunca é rebaixado — já está no faturamento por decisão do dono.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from apps.stores.models import StoreOrder, StorePayment

# Slugs canônicos (os mesmos de StorePayment.PaymentMethod). `card` e `link`
# são dialetos provisórios e ficam de fora de propósito.
METODOS_MANUAIS = ('cash', 'debit_card', 'credit_card', 'pix', 'voucher', 'other')

# Métodos que descrevem o pedido inteiro quando pagam tudo sozinhos. `other`
# não diz nada — o pedido mantém o que tinha.
_METODOS_QUE_NOMEIAM_O_PEDIDO = set(METODOS_MANUAIS) - {'other'}

_STATUS_SEM_COBRANCA = {
    StoreOrder.OrderStatus.CANCELLED,
    StoreOrder.OrderStatus.REFUNDED,
    StoreOrder.OrderStatus.FAILED,
}


class RegistroRecusado(Exception):
    def __init__(self, code: str, mensagem: str):
        super().__init__(mensagem)
        self.code = code
        self.mensagem = mensagem


@dataclass
class ResultadoDoRegistro:
    pedido: StoreOrder
    cobranca: StorePayment
    criado: bool
    quitou: bool


def _ler_valor(bruto):
    if bruto is None or bruto == '':
        return None
    try:
        valor = Decimal(str(bruto).replace(',', '.')).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        raise RegistroRecusado('valor_invalido', 'Informe um valor válido.')
    if not valor.is_finite() or valor <= 0:
        raise RegistroRecusado('valor_invalido', 'O valor precisa ser maior que zero.')
    return valor


def _saldo(pedido_id):
    """Pedido recarregado com `amount_paid` fresco (sem annotation velha)."""
    return StoreOrder.objects.get(pk=pedido_id)


def registrar_pagamento(pedido_id, usuario, metodo, valor=None, chave_idempotencia='', observacao=''):
    if metodo not in METODOS_MANUAIS:
        raise RegistroRecusado(
            'metodo_invalido',
            f'Forma de pagamento inválida. Use uma de: {", ".join(METODOS_MANUAIS)}.',
        )
    valor = _ler_valor(valor)
    chave = (chave_idempotencia or '').strip()[:100]

    with transaction.atomic():
        # A linha travada serializa o duplo clique: o segundo pedido só lê o
        # saldo depois que o primeiro gravou.
        pedido = StoreOrder.objects.select_for_update().get(pk=pedido_id)

        if chave:
            existente = StorePayment.objects.filter(
                order_id=pedido.pk, metadata__registro_manual__chave=chave,
            ).first()
            if existente:
                return ResultadoDoRegistro(_saldo(pedido.pk), existente, criado=False,
                                           quitou=_saldo(pedido.pk).is_fully_paid)

        if pedido.status in _STATUS_SEM_COBRANCA:
            raise RegistroRecusado('pedido_encerrado', 'Pedido cancelado não recebe pagamento.')

        falta = pedido.amount_due
        if falta <= 0:
            raise RegistroRecusado('ja_quitado', 'Este pedido já está pago.')
        if valor is None:
            valor = falta
        if valor > falta:
            raise RegistroRecusado(
                'valor_acima_do_saldo',
                f'Falta receber R$ {falta:.2f}'.replace('.', ',')
                + ' — registre no máximo esse valor (troco não entra).',
            )

        estava_pago = pedido.payment_status == StoreOrder.PaymentStatus.PAID
        paid_at_antes = pedido.paid_at
        cobrancas_anteriores = pedido.payments.filter(
            status=StorePayment.PaymentStatus.COMPLETED).exists()
        agora = timezone.now()

        cobranca = StorePayment(
            order=pedido, store_id=pedido.store_id, gateway=None,
            status=StorePayment.PaymentStatus.COMPLETED,
            payment_method=metodo, amount=valor, fee=Decimal('0'), net_amount=valor,
            paid_at=agora, payer_name=(pedido.customer_name or '')[:255],
            metadata={'registro_manual': {
                'user_id': str(usuario.id) if usuario and usuario.is_authenticated else '',
                'usuario': getattr(usuario, 'username', '') or '',
                'registrado_em': agora.isoformat(),
                'observacao': (observacao or '').strip()[:500],
                'chave': chave,
                # Como o pedido estava: é o que `desfazer_pagamento` devolve
                # quando o lançamento sai e não sobra cobrança que diga o resto.
                'antes': {
                    'payment_status': pedido.payment_status,
                    'payment_method': pedido.payment_method or '',
                    'paid_at': paid_at_antes.isoformat() if paid_at_antes else None,
                },
            }},
        )
        # save() dispara `_sync_with_order`, que marca `paid` já na primeira
        # cobrança quitada. O ajuste abaixo reaplica a trava de parcial.
        cobranca.save()

        pedido = _saldo(pedido.pk)
        quitou = pedido.amount_paid >= (pedido.total or Decimal('0'))
        campos = set()

        if quitou:
            if pedido.payment_status != StoreOrder.PaymentStatus.PAID:
                pedido.payment_status = StoreOrder.PaymentStatus.PAID
                campos.add('payment_status')
            if paid_at_antes and pedido.paid_at != paid_at_antes:
                pedido.paid_at = paid_at_antes
                campos.add('paid_at')
            # A gaveta conta `payment_method='cash'` do PEDIDO. Pagou tudo num
            # método só, é esse o método do pedido.
            if not cobrancas_anteriores and metodo in _METODOS_QUE_NOMEIAM_O_PEDIDO \
                    and pedido.payment_method != metodo:
                pedido.payment_method = metodo
                campos.add('payment_method')
        elif estava_pago:
            # Já estava no faturamento: a cobrança soma, o rótulo fica.
            if pedido.payment_status != StoreOrder.PaymentStatus.PAID or pedido.paid_at != paid_at_antes:
                pedido.payment_status = StoreOrder.PaymentStatus.PAID
                pedido.paid_at = paid_at_antes
                campos.update({'payment_status', 'paid_at'})
        else:
            pedido.payment_status = StoreOrder.PaymentStatus.PROCESSING
            pedido.paid_at = paid_at_antes
            campos.update({'payment_status', 'paid_at'})

        if campos:
            campos.add('updated_at')
            pedido.save(update_fields=sorted(campos))
            pedido = _saldo(pedido.pk)

    return ResultadoDoRegistro(pedido, cobranca, criado=True, quitou=quitou)


@dataclass
class ResultadoDoDesfazer:
    pedido: StoreOrder
    cobranca: StorePayment


def desfazer_pagamento(pedido_id, cobranca_id, usuario, motivo=''):
    """Tira um pagamento LANÇADO À MÃO e devolve o pedido à verdade das cobranças.

    Existe por causa do CE-2612151525 (Cê, 15/12): o atendente lançou "débito"
    33 s antes de o Mercado Pago aprovar o link no crédito, e o pedido ficou
    com dois "Recebido" — o dinheiro entrou uma vez, o relatório contou duas.

    Nada é apagado: a cobrança vira `cancelled` (o relatório só soma
    `completed`) e o registro ganha `desfeito` com quem, quando e por quê.

    O pedido é refeito a partir do que SOBROU:
    - sobrou o total → segue `paid`, com o `paid_at` da cobrança que ficou;
    - já estava `paid` antes do lançamento → segue `paid` (estava no
      faturamento antes de alguém lançar; mesma regra do `registrar`);
    - sobrou parte → `processing`; nada → `pending`.
    E a forma de pagamento, quando era a do lançamento, passa a ser a de quem
    pagou de fato — ou a de antes do lançamento. A gaveta conta
    `payment_method='cash'` do pedido: deixar 'cash' cobraria do caixa um
    dinheiro que não entrou.

    `StorePayment.DoesNotExist` quando a cobrança não é deste pedido.
    """
    with transaction.atomic():
        pedido = StoreOrder.objects.select_for_update().get(pk=pedido_id)
        cobranca = StorePayment.objects.select_for_update().get(pk=cobranca_id, order_id=pedido.pk)

        registro = (cobranca.metadata or {}).get('registro_manual')
        if not isinstance(registro, dict):
            raise RegistroRecusado(
                'nao_e_lancamento_manual',
                'Só pagamento lançado à mão se desfaz aqui. O do Mercado Pago volta por estorno.',
            )
        if registro.get('desfeito') or cobranca.status != StorePayment.PaymentStatus.COMPLETED:
            raise RegistroRecusado('ja_desfeito', 'Este lançamento já foi desfeito.')

        agora = timezone.now()
        metadata = dict(cobranca.metadata)
        metadata['registro_manual'] = {**registro, 'desfeito': {
            'user_id': str(usuario.id) if usuario and usuario.is_authenticated else '',
            'usuario': getattr(usuario, 'username', '') or '',
            'em': agora.isoformat(),
            'motivo': (motivo or '').strip()[:500],
        }}
        # update(), não save(): o save() dispara `_sync_with_order`, que
        # regravaria o pedido com o que leu antes desta decisão.
        StorePayment.objects.filter(pk=cobranca.pk).update(
            status=StorePayment.PaymentStatus.CANCELLED, metadata=metadata, updated_at=agora,
        )

        restantes = list(pedido.payments.filter(status=StorePayment.PaymentStatus.COMPLETED))
        recebido = sum((c.amount for c in restantes), Decimal('0'))
        antes = registro.get('antes') if isinstance(registro.get('antes'), dict) else {}

        if restantes and recebido >= (pedido.total or Decimal('0')):
            pedido.payment_status = StoreOrder.PaymentStatus.PAID
            pedido.paid_at = min(c.paid_at or c.created_at for c in restantes)
        elif antes.get('payment_status') == StoreOrder.PaymentStatus.PAID:
            # `registrar` não mexe no `paid_at` de pedido já pago: o atual é o de antes.
            pedido.payment_status = StoreOrder.PaymentStatus.PAID
        elif recebido > 0:
            pedido.payment_status = StoreOrder.PaymentStatus.PROCESSING
            pedido.paid_at = None
        else:
            pedido.payment_status = StoreOrder.PaymentStatus.PENDING
            pedido.paid_at = None

        if pedido.payment_method == cobranca.payment_method:
            if restantes:
                quem_pagou = max(restantes, key=lambda c: (c.amount, c.paid_at or c.created_at))
                pedido.payment_method = quem_pagou.payment_method
            elif 'payment_method' in antes:
                pedido.payment_method = antes['payment_method']

        pedido.save(update_fields=['payment_status', 'paid_at', 'payment_method', 'updated_at'])

    return ResultadoDoDesfazer(_saldo(pedido.pk), StorePayment.objects.get(pk=cobranca.pk))
