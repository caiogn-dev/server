"""Como o dinheiro se distribui — agregação sobre os pedidos de receita.

Separação que o código não fazia e que causava o pior tipo de bug silencioso:

- **receita** responde "quanto a loja vendeu". Exclui cancelado, estornado, não
  pago e pedido de teste, e soma o VALOR DE VENDA (sem frete — frete é repasse
  ao entregador, ver `definicoes.valor_de_venda`). É o que vai para o card, o
  relatório e o export.
- **contagem operacional** responde "quanto passou pela cozinha". Inclui tudo,
  porque o pedido cancelado existiu, ocupou fogão e precisa aparecer na fila.

As duas coisas viviam na mesma função com um filtro opcional, e telas
diferentes passavam o filtro diferente. Agora são funções com nomes distintos:
não dá para confundir por acidente.
"""
from decimal import Decimal

from django.db.models import Q, Count, Min, Sum
from django.db.models.functions import TruncDate, TruncMonth, TruncWeek

from .definicoes import (
    apenas_receita,
    eixo_de_receita,
    media_de_venda,
    pedidos_de_receita,
    soma_de_venda,
)
from .janelas import Janela

GRANULARIDADES = {
    'dia': TruncDate,
    'semana': TruncWeek,
    'mes': TruncMonth,
}

ZERO = Decimal('0.00')


def _decimal(valor) -> Decimal:
    return Decimal(str(valor)) if valor is not None else ZERO


def totais(loja, janela: Janela, incluir_teste=False) -> dict:
    """Agregado de RECEITA no período. Fala de dinheiro.

    `receita` e `ticket_medio` são sem frete; `frete` vem à parte para quem
    quiser mostrar o repasse ao entregador.
    """
    qs = pedidos_de_receita(
        loja=loja, inicio=janela.inicio, fim=janela.fim, incluir_teste=incluir_teste,
    )
    agg = qs.aggregate(
        receita=soma_de_venda(),
        pedidos=Count('id'),
        ticket_medio=media_de_venda(),
        frete=Sum('delivery_fee'),
        desconto=Sum('discount'),
        desconto_plataforma=Sum('platform_discount'),
    )
    desconto_plataforma = _decimal(agg['desconto_plataforma'])
    return {
        'receita': _decimal(agg['receita']),
        'pedidos': agg['pedidos'] or 0,
        'ticket_medio': _decimal(agg['ticket_medio']),
        'frete': _decimal(agg['frete']),
        # Desconto que a LOJA deu; o pago pelo app de entrega vem à parte.
        'desconto': _decimal(agg['desconto']) - desconto_plataforma,
        'desconto_plataforma': desconto_plataforma,
    }


def resumo_de_lista(queryset, incluir_teste=False) -> dict:
    """Totais de um recorte JÁ FILTRADO de pedidos — o que a tela está mostrando.

    Diferente de `totais()`: lá a janela e a loja montam a consulta; aqui o
    queryset vem pronto da view, com os filtros que o operador escolheu
    (período, status, canal, busca).

    Existe porque o resumo de uma lista NÃO pode ser uma consulta paralela. Se
    o card soma por `paid_at` enquanto a lista mostra por `created_at`, o
    operador vê "R$ 900" acima de linhas que somam R$ 850 — e a divergência
    entre dois números na mesma tela destrói a confiança nos dois.

    Devolve volume (inclui cancelado e não pago, porque a lista os mostra) E
    dinheiro (só o que faturou, sem frete), separados e rotulados. `frete` é o
    repasse ao entregador dos pedidos que faturaram.
    """
    from apps.stores.models import StoreOrder

    faturando = apenas_receita(queryset, incluir_teste=incluir_teste)
    agg = faturando.aggregate(
        receita=soma_de_venda(), pedidos=Count('id'), frete=Sum('delivery_fee'),
        desconto_app=Sum('platform_discount'),
    )

    receita = _decimal(agg['receita'])
    pagos = agg['pedidos'] or 0

    return {
        'pedidos': queryset.count(),
        'cancelados': queryset.filter(status=StoreOrder.OrderStatus.CANCELLED).count(),
        # Reembolsado também não fatura, e o dono precisa VER isso ao lado do
        # cancelado. Entra pelo status (webhook do gateway) OU só pelo
        # payment_status (reembolso pela cobrança, que deixa o pedido "entregue").
        'reembolsados': queryset.filter(
            Q(status=StoreOrder.OrderStatus.REFUNDED)
            | Q(payment_status__in=(
                StoreOrder.PaymentStatus.REFUNDED,
                StoreOrder.PaymentStatus.PARTIALLY_REFUNDED,
            ))
        ).count(),
        'pedidos_faturados': pagos,
        'receita': receita,
        'frete': _decimal(agg['frete']),
        # Desconto bancado pelo app de entrega (99Food/iFood): é venda da loja
        # (`valor_de_venda` soma de volta) mas não passa pelo caixa. Sem ele a
        # tela mostrava "recebido 310,14 − frete 3,98 = faturamento 716,46".
        'desconto_app': _decimal(agg['desconto_app']),
        # Divide pelos pedidos que FATURARAM. Dividir pelo total (com cancelado
        # e não pago dentro) derruba o número e mente sobre a venda média.
        #
        # `None` sem venda: "ticket médio R$ 0,00" lê como venda de graça.
        'ticket_medio': (receita / pagos).quantize(Decimal('0.01')) if pagos else None,
    }


def clientes_de_lista(queryset, incluir_teste=False) -> dict:
    """Quem comprou no recorte JÁ FILTRADO — a parte de clientes do resumo.

    "Cliente" é `identidade_do_cliente()` (telefone, senão e-mail), a mesma
    régua de `clientes_novos` da Visão geral; pedido sem os dois fica fora.

    - `clientes_unicos`: identidades com pedido que faturou no recorte;
    - `clientes_novos`: dessas, as que não tinham compra paga ANTES nesta
      loja — a primeira compra paga de toda a história caiu no recorte;
    - `com_cupom`: pedidos que faturaram com cupom.

    Pedido cancelado não faz ninguém virar cliente antigo, e pedido de teste
    do dono também não (os dois ficam fora de `pedidos_de_receita`).
    """
    from .indicadores import identidade_do_cliente

    faturando = apenas_receita(queryset, incluir_teste=incluir_teste).order_by()
    com_cupom = faturando.exclude(coupon_code='').count()

    # `.order_by()` limpa o "-created_at" da lista: com ele, o GROUP BY
    # agruparia por pedido e não por cliente.
    primeira_no_recorte = dict(
        faturando.annotate(_quem=identidade_do_cliente())
        .exclude(_quem=None)
        .values('_quem')
        .annotate(primeira=Min('created_at'))
        .values_list('_quem', 'primeira')
    )
    if not primeira_no_recorte:
        return {'clientes_unicos': 0, 'clientes_novos': 0, 'com_cupom': com_cupom}

    lojas = list(faturando.values_list('store_id', flat=True).distinct())
    primeira_de_sempre = (
        pedidos_de_receita(incluir_teste=incluir_teste)
        .filter(store_id__in=lojas)
        .annotate(_quem=identidade_do_cliente())
        .filter(_quem__in=list(primeira_no_recorte))
        .order_by()
        .values('_quem')
        .annotate(primeira=Min('created_at'))
        .values_list('_quem', 'primeira')
    )
    novos = sum(
        1 for quem, primeira in primeira_de_sempre
        if primeira >= primeira_no_recorte[quem]
    )
    return {
        'clientes_unicos': len(primeira_no_recorte),
        'clientes_novos': novos,
        'com_cupom': com_cupom,
    }


def quebra_de_lista(queryset, campo: str, incluir_teste=False) -> list:
    """Dinheiro RECEBIDO do recorte agrupado por um campo (pagamento, canal).

    Diferente de `resumo_de_lista`, aqui a soma é `total` — COM frete. O painel
    mostra esta quebra como "Como entrou o dinheiro" (HistoricoPedidosPage) e ela
    serve para conferir a gaveta e o extrato do gateway, que recebem o frete
    junto (a gaveta de `StoreCashSession.expected_cash` também soma `total`).
    Por isso as partes somam `faturamento + frete`, não o faturamento.

    Agrega SEMPRE sobre um queryset limpo, reconstruído a partir das chaves.
    O `queryset` chega das views com joins que nada têm a ver com dinheiro —
    `StoreOrderViewSet` anota `amount_paid_agg` com `Sum('payments__amount')`,
    que traz um LEFT JOIN em `store_payments`. Reagrupar por `payment_method`
    em cima desse join conta UMA LINHA POR COBRANÇA: pedido com duas tentativas
    de PIX (a pendente e a aprovada) vira dois pedidos, com o `total` somado
    duas vezes. Na Cê Saladas, em 01–17/set/2026, isso mostrava PIX
    R$ 5.616,49 em 81 pedidos onde o real era R$ 4.334,09 em 66 — R$ 1.282,40
    de dinheiro que nunca entrou, numa tela cujo trabalho é fechar o caixa.
    """
    from apps.stores.models import StoreOrder

    faturando = apenas_receita(queryset, incluir_teste=incluir_teste)
    faturando = StoreOrder.objects.filter(
        pk__in=faturando.order_by().values('pk')
    )
    return [
        {
            'chave': linha[campo] or 'nao_informado',
            'pedidos': linha['n'],
            'total': _decimal(linha['soma']),
        }
        for linha in faturando.values(campo).annotate(
            # metrics-ok: dinheiro recebido (frete incluso), para conferir caixa.
            n=Count('id'), soma=Sum('total')
        ).order_by('-soma')
    ]


def contagem_operacional(loja, janela: Janela) -> dict:
    """Volume que passou pela operação. NÃO é faturamento.

    Inclui cancelado e não pago de propósito: a fila da cozinha e o histórico
    do cliente precisam mostrar o pedido que existiu, mesmo que não virou
    dinheiro. Nunca some `total` daqui para falar de receita.
    """
    from apps.stores.models import StoreOrder

    qs = (
        StoreOrder.objects
        .filter(store=loja)
        .annotate(_data=eixo_de_receita())
        .filter(_data__date__range=(janela.inicio, janela.fim))
    )
    por_status = dict(
        qs.values('status').annotate(n=Count('id')).values_list('status', 'n')
    )
    return {'pedidos': qs.count(), 'por_status': por_status}


def serie_temporal(loja, janela: Janela, granularidade='dia', incluir_teste=False) -> list:
    """Receita distribuída no tempo.

    Agrupa pelo MESMO eixo em que filtra (data do pagamento) — filtrar por um e
    agrupar por outro deixava pedido dentro da janela fora do gráfico.

    Sem `tzinfo=` no Trunc: assim o Django agrupa pelo TIME_ZONE do projeto.
    Forçar UTC jogava toda venda depois das 21h para o dia seguinte.
    """
    trunc = GRANULARIDADES.get(granularidade)
    if trunc is None:
        raise ValueError(
            f'granularidade inválida: {granularidade!r}. '
            f'Use uma de {sorted(GRANULARIDADES)}'
        )

    qs = pedidos_de_receita(
        loja=loja, inicio=janela.inicio, fim=janela.fim, incluir_teste=incluir_teste,
    )
    linhas = (
        qs.annotate(periodo=trunc(eixo_de_receita()))
        .values('periodo')
        .annotate(
            receita=soma_de_venda(),
            pedidos=Count('id'),
            ticket_medio=media_de_venda(),
            frete=Sum('delivery_fee'),
            desconto=Sum('discount'),
        )
        .order_by('periodo')
    )
    return [
        {
            'periodo': linha['periodo'],
            'receita': _decimal(linha['receita']),
            'pedidos': linha['pedidos'] or 0,
            'ticket_medio': _decimal(linha['ticket_medio']),
            'frete': _decimal(linha['frete']),
            'desconto': _decimal(linha['desconto']),
        }
        for linha in linhas
    ]


def serie_completa(loja, janela: Janela, granularidade='dia', incluir_teste=False) -> list:
    """Igual a `serie_temporal`, mas com os dias sem venda preenchidos com zero.

    Gráfico com dias faltando mente sobre a tendência: uma semana com vendas só
    na sexta vira uma linha reta se os zeros não estiverem lá.
    Só faz sentido em granularidade diária.
    """
    from datetime import timedelta

    if granularidade != 'dia':
        return serie_temporal(loja, janela, granularidade, incluir_teste)

    por_dia = {
        ponto['periodo']: ponto
        for ponto in serie_temporal(loja, janela, 'dia', incluir_teste)
    }
    saida = []
    dia = janela.inicio
    while dia <= janela.fim:
        saida.append(por_dia.get(dia, {
            'periodo': dia,
            'receita': ZERO,
            'pedidos': 0,
            'ticket_medio': ZERO,
            'frete': ZERO,
            'desconto': ZERO,
        }))
        dia += timedelta(days=1)
    return saida


def top_produtos(loja, janela: Janela, limite=10, incluir_teste=False) -> list:
    """Produtos que mais faturaram no período."""
    from .definicoes import itens_de_receita

    from .indicadores import ranking_de_produtos

    linhas = ranking_de_produtos(
        itens_de_receita(
            loja=loja, inicio=janela.inicio, fim=janela.fim, incluir_teste=incluir_teste,
        ),
        limite=limite,
    )
    return [
        {
            'produto_id': linha['produto_id'],
            'nome': linha['nome'],
            'receita': _decimal(linha['receita']),
            'unidades': linha['quantidade'],
        }
        for linha in linhas
    ]


def variacao_pct(atual, anterior) -> float | None:
    """Quanto `atual` variou sobre `anterior`, em %, com uma casa.

    `None` quando o anterior é zero ou vazio: uma loja que saiu de R$ 0 para
    R$ 2.888 não teve "0%" nem "+∞%" — não há base de comparação, e o painel
    mostra isso em vez de inventar um número. Atual vazio conta como zero.
    """
    if anterior is None:
        return None
    base = Decimal(str(anterior))
    if not base:
        return None
    agora = Decimal(str(atual)) if atual is not None else Decimal('0')
    return float(round((agora - base) / base * 100, 1))


def comparar_periodo(loja, janela: Janela, incluir_teste=False) -> dict:
    """Compara a janela com a anterior, do mesmo tamanho.

    Devolve `variacao_pct=None` quando o período anterior foi zero — dividir
    por zero ali produzia "+∞%" ou um 100% que não significa nada.
    """
    from .janelas import janela_anterior

    atual = totais(loja, janela, incluir_teste)
    anterior = totais(loja, janela_anterior(janela), incluir_teste)
    delta = atual['receita'] - anterior['receita']
    variacao = (
        (delta / anterior['receita'] * 100) if anterior['receita'] else None
    )
    return {
        'atual': atual,
        'anterior': anterior,
        'delta': delta,
        'variacao_pct': variacao,
    }
