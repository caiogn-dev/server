"""A fila "Para sair": pedidos de entrega própria da casa que ainda não estão numa rota (spec §6.3)."""
import re
from datetime import date, datetime, time

from django.db.models import Prefetch, Q
from django.utils import timezone

from apps.entregas.models import Parada, Rota
from apps.entregas.services.grupo import lojas_do_grupo
from apps.stores.models import Store, StoreOrder

STATUS_DA_FILA = ('confirmed', 'preparing', 'ready')
_JANELA = re.compile(r'^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$')


def janela_do_pedido(pedido) -> tuple[datetime, datetime] | None:
    """`scheduled_time` 'HH:MM-HH:MM' no dia programado; qualquer outra coisa = sem janela."""
    if not pedido.scheduled_date:
        return None
    m = _JANELA.match(pedido.scheduled_time or '')
    if not m:
        return None
    h1, m1, h2, m2 = map(int, m.groups())
    try:
        inicio, fim = time(h1, m1), time(h2, m2)
    except ValueError:
        return None
    fuso = timezone.get_current_timezone()
    return (datetime.combine(pedido.scheduled_date, inicio, tzinfo=fuso),
            datetime.combine(pedido.scheduled_date, fim, tzinfo=fuso))


def _dados(pedido, chave) -> dict:
    metadata = pedido.metadata if isinstance(pedido.metadata, dict) else {}
    valor = metadata.get(chave)
    return valor if isinstance(valor, dict) else {}


def levado_pelo_app(pedido) -> bool:
    """iFood/99 com entregador deles, ou entrega terceirizada (iFood Shipping, Uber).

    'toca' é o motoboy da casa no sistema antigo: entra na fila.
    """
    provedor = pedido.external_delivery_provider or ''
    if pedido.source == 'ifood':
        ifood = _dados(pedido, 'ifood')
        return bool(ifood['entrega_do_ifood']) if 'entrega_do_ifood' in ifood else provedor == 'ifood'
    if pedido.source == '99food':
        tipo = _dados(pedido, '99food').get('delivery_type')
        return int(tipo) == 1 if tipo not in (None, '') else provedor == '99food'
    return provedor in ('ifood', '99food', 'uber')


def _ordem(pedido):
    janela = janela_do_pedido(pedido)
    return janela[1] if janela else pedido.created_at


def fila_para_sair(base: Store, dia: date) -> tuple[list[StoreOrder], int]:
    """(fila por horário, quantos o app leva). Cada pedido da fila ganha `voltou`."""
    do_dia = Q(scheduled_date=dia) | Q(scheduled_date__isnull=True, created_at__date=dia)
    candidatos = (
        StoreOrder.objects
        .filter(store__in=lojas_do_grupo(base), delivery_method='delivery',
                status__in=STATUS_DA_FILA + ('out_for_delivery',))
        .filter(do_dia)
        .select_related('store')
        .prefetch_related(Prefetch(
            'paradas_de_entrega',
            queryset=Parada.objects.select_related('rota').order_by('-created_at'),
        ))
    )
    fila, pelo_app = [], 0
    for pedido in candidatos:
        if levado_pelo_app(pedido):
            pelo_app += pedido.status in STATUS_DA_FILA
            continue
        paradas = list(pedido.paradas_de_entrega.all())
        if any(p.rota.status in Rota.ATIVAS and p.status in ('pendente', 'entregue') for p in paradas):
            continue
        pedido.voltou = False
        if pedido.status == 'out_for_delivery':
            ultima = paradas[0] if paradas else None
            pedido.voltou = bool(ultima) and (
                ultima.status == 'nao_entregue'
                or (ultima.status == 'pendente' and ultima.rota.status == Rota.Status.CANCELADA)
            )
            if not pedido.voltou:
                continue
        fila.append(pedido)
    return sorted(fila, key=_ordem), pelo_app
