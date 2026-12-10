"""Ganhos do entregador no app (10/12).

Regra do sistema, a mesma do ranking da operação: o frete do pedido é o
repasse ao entregador. Conta o pedido entregue (`delivered_at`) por ele, em
qualquer loja do grupo, pelo dia da entrega no fuso da loja. Cancelado,
estornado e falho não contam.
"""
from datetime import datetime, time, timedelta

from django.db.models import Count, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from apps.stores.metrics.definicoes import STATUS_SEM_RECEITA
from apps.stores.models import StoreOrder

DIAS_NA_LISTA = 30


def _total(linhas, desde) -> dict:
    escolhidas = [l for l in linhas if l['dia'] >= desde]
    return {
        'entregas': sum(l['entregas'] for l in escolhidas),
        'valor': round(sum(float(l['valor'] or 0) for l in escolhidas), 2),
    }


def ganhos_do_entregador(registros, *, agora=None) -> dict:
    agora = agora or timezone.now()
    fuso = timezone.get_default_timezone()
    hoje = timezone.localtime(agora, fuso).date()
    semana = hoje - timedelta(days=hoje.weekday())
    mes = hoje.replace(day=1)
    desde = min(mes, hoje - timedelta(days=DIAS_NA_LISTA - 1))

    linhas = list(
        StoreOrder.objects.filter(
            entregador__in=registros,
            delivered_at__gte=datetime.combine(desde, time.min, tzinfo=fuso),
            delivered_at__lte=agora,
        )
        .exclude(status__in=STATUS_SEM_RECEITA)
        .annotate(dia=TruncDate('delivered_at', tzinfo=fuso))
        .values('dia')
        .annotate(entregas=Count('id'), valor=Sum('delivery_fee'))
        .order_by('-dia')
    )
    return {
        'hoje': _total(linhas, hoje),
        'semana': _total(linhas, semana),
        'mes': _total(linhas, mes),
        'dias': [
            {'dia': l['dia'].isoformat(), 'entregas': l['entregas'], 'valor': round(float(l['valor'] or 0), 2)}
            for l in linhas
            if l['dia'] >= hoje - timedelta(days=DIAS_NA_LISTA - 1)
        ],
    }
