"""O que conta como dinheiro.

Uma regra, um lugar. Antes disto, seis arquivos respondiam a esta pergunta cada
um do seu jeito e davam três respostas diferentes para o mesmo dia:

    BI/analytics   payment_status='paid'               -> R$ 2.324,35
    resumo de IA   exclui cancelled/refunded/failed    -> R$ 2.419,35
    gráfico 30d    sem filtro nenhum                   -> R$ 5.056,42
    correto        pago E não cancelado                -> R$ 2.324,35

O gráfico da home mostrava mais que o dobro do faturamento real porque somava
os 21 pedidos cancelados. E nenhum dos três excluía os pedidos de teste do
dono, que eram ~40% do volume.

Qualquer tela, relatório ou export que fale de DINHEIRO usa este módulo.
Contagem operacional (fila da cozinha, KDS, histórico do cliente) NÃO usa —
lá o pedido cancelado e o de teste precisam aparecer. Ver `series.contagem_operacional`.
"""
from decimal import Decimal

from django.db.models import Avg, DecimalField, ExpressionWrapper, F, Q, Sum
from django.db.models.functions import Coalesce

# Status em que o pedido deixa de ser receita, independente do pagamento.
STATUS_SEM_RECEITA = frozenset({'cancelled', 'refunded', 'failed'})

# Chave em StoreOrder.metadata que marca pedido de teste do próprio dono.
FLAG_PEDIDO_TESTE = 'is_test'

# Quantos pedidos PAGOS na loja fazem um cliente VIP. Uma régua só: a aba VIP
# de Clientes e o atalho VIP do Histórico leem daqui.
PEDIDOS_VIP = 5


_DINHEIRO = DecimalField(max_digits=12, decimal_places=2)


def valor_de_venda():
    """Quanto do pedido é VENDA da loja: `total − delivery_fee`.

    O frete não é venda — é repasse ao entregador. Somar `total` (que inclui
    frete, ver `StoreOrder.recalculate_totals`) inflava faturamento, ticket
    médio, gasto do cliente e segmentação. O dono pediu a correção em
    15/set/2026; na Cê Saladas, em set/2026, o ticket aparecia R$ 64,88 com
    frete contra R$ 57,44 de venda real — frete ≈ 12% do "faturamento".

    Desconto, taxa, acréscimo e vale continuam dentro: são do preço da venda.

    Desconto pago pelo app de entrega (`platform_discount`, 99Food/iFood) volta
    para a venda: o pedido de R$ 39,99 que a 99 subsidiou e o cliente pagou
    R$ 8,00 é venda de R$ 39,99 (plano 06/11, item 1.4). O `total` fica 8,00
    porque é o que o caixa recebe do cliente.

    O que CONTINUA com `total` (dinheiro que de fato entra, frete incluso):
    gaveta de caixa, "a receber", cobrança/pagamento (`amount_due`,
    `amount_paid`, StorePayment) e a quebra "como entrou o dinheiro".

    Uso: `qs.aggregate(receita=soma_de_venda())` ou
    `qs.annotate(venda=valor_de_venda())`.
    """
    return ExpressionWrapper(
        F('total') - F('delivery_fee') + F('platform_discount'), output_field=_DINHEIRO,
    )


def soma_de_venda(**extra):
    """Sum do valor de venda, 0 quando não há pedido. `extra` vai para o Sum (ex.: filter=)."""
    return Coalesce(Sum(valor_de_venda(), **extra), Decimal('0'), output_field=_DINHEIRO)


def media_de_venda(**extra):
    """Avg do valor de venda (ticket médio), 0 quando não há pedido."""
    return Coalesce(Avg(valor_de_venda(), **extra), Decimal('0'), output_field=_DINHEIRO)


def eixo_de_receita():
    """A data que define A QUE DIA a receita pertence: o dia do PEDIDO.

    Até 22/10/2026 era `paid_at` (com fallback para `created_at`). O dono
    decidiu: faturamento é do dia do pedido. Com `paid_at`, a Valéria
    (CE-2610215446) fez o pedido 21/10 15h, pagou com cartão na entrega, e a
    baixa às 08h12 do dia 22 jogou R$ 43,51 no "hoje" — antes do primeiro
    pedido do dia. `paid_at` continua sendo o eixo do DINHEIRO (gaveta do
    caixa, "como entrou o dinheiro"), não o da venda.

    Existe porque cada tela escolhia um eixo: `/orders/stats/` agrupava por
    `created_at` e o painel por `paid_at`. Um pedido feito 31/07 23h40 e pago
    01/08 00h05 aparecia em dias diferentes nas duas telas — o total batia, a
    distribuição não, e não dava para conciliar com o extrato.

    IMPORTANTE: use sem `tzinfo=` no TruncDate. Assim o Django agrupa pelo
    TIME_ZONE do projeto (America/Sao_Paulo). Forçar UTC jogava toda venda
    depois das 21h para o dia seguinte — justamente o pico do delivery.
    """
    return F('created_at')


def _q_pedido_de_teste(prefixo=''):
    """Q que casa SÓ pedido marcado como teste.

    Um `exclude(metadata__is_test=True)` direto descartaria também os pedidos
    em que a chave não existe: o lookup vira NULL, e `NOT NULL` é NULL em SQL —
    ou seja, sumiria com o faturamento inteiro. Daí o has_key explícito.
    """
    return (
        Q(**{f'{prefixo}metadata__has_key': FLAG_PEDIDO_TESTE})
        & Q(**{f'{prefixo}metadata__{FLAG_PEDIDO_TESTE}': True})
    )


def apenas_receita(queryset, incluir_teste=False):
    """Aplica a regra de receita a um queryset de StoreOrder já montado.

    Use quando você já tem o queryset (com joins, período, etc.) e só precisa
    da regra — evita reconstruir a query do zero.
    """
    qs = queryset.filter(payment_status='paid').exclude(status__in=STATUS_SEM_RECEITA)
    if not incluir_teste:
        qs = qs.exclude(_q_pedido_de_teste())
    return qs


def pedidos_de_receita(loja=None, inicio=None, fim=None, incluir_teste=False, queryset=None):
    """Pedidos que contam como faturamento.

    Regra: pago **e** não cancelado/estornado/falho **e** não é teste.

    `loja`/`inicio`/`fim` são atalhos; para casos com joins, passe `queryset`.
    `inicio` e `fim` são datas (não datetimes) no fuso da loja.
    """
    if queryset is None:
        from apps.stores.models import StoreOrder
        queryset = StoreOrder.objects.all()
    if loja is not None:
        queryset = queryset.filter(store=loja)
    # Filtra pelo MESMO eixo em que a receita é agrupada. Filtrar por
    # created_at e agrupar por paid_at deixava pedido pago dentro da janela
    # fora do resultado, e vice-versa.
    if inicio is not None or fim is not None:
        queryset = queryset.annotate(_data_receita=eixo_de_receita())
    if inicio is not None and fim is not None:
        queryset = queryset.filter(_data_receita__date__range=(inicio, fim))
    elif inicio is not None:
        queryset = queryset.filter(_data_receita__date__gte=inicio)
    elif fim is not None:
        queryset = queryset.filter(_data_receita__date__lte=fim)
    return apenas_receita(queryset, incluir_teste=incluir_teste)


def itens_de_receita(loja=None, inicio=None, fim=None, incluir_teste=False):
    """StoreOrderItem dos pedidos que contam como faturamento (top produtos)."""
    from apps.stores.models import StoreOrderItem
    qs = StoreOrderItem.objects.filter(
        order__payment_status='paid',
    ).exclude(order__status__in=STATUS_SEM_RECEITA)
    if not incluir_teste:
        qs = qs.exclude(_q_pedido_de_teste(prefixo='order__'))
    if loja is not None:
        qs = qs.filter(order__store=loja)
    if inicio is not None or fim is not None:
        qs = qs.annotate(_data_receita=F('order__created_at'))
    if inicio is not None and fim is not None:
        qs = qs.filter(_data_receita__date__range=(inicio, fim))
    elif inicio is not None:
        qs = qs.filter(_data_receita__date__gte=inicio)
    elif fim is not None:
        qs = qs.filter(_data_receita__date__lte=fim)
    return qs


def eh_pedido_de_teste(pedido) -> bool:
    """True se o pedido foi marcado como teste do dono."""
    metadata = getattr(pedido, 'metadata', None) or {}
    return bool(metadata.get(FLAG_PEDIDO_TESTE))


def marcar_como_teste(pedido, salvar=True):
    """Marca o pedido como teste preservando o resto do metadata."""
    metadata = dict(getattr(pedido, 'metadata', None) or {})
    metadata[FLAG_PEDIDO_TESTE] = True
    pedido.metadata = metadata
    if salvar:
        pedido.save(update_fields=['metadata'])
    return pedido
