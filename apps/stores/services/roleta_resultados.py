"""Resultados da roleta de descontos (11/12) — os 6 números da aba do Prefiro."""
from datetime import timedelta

from django.db.models import Q, Sum
from django.utils import timezone

PERIODOS = (7, 30, 90)


def _pct(parte, todo) -> float:
    return round(100 * parte / todo, 1) if todo else 0.0


def resultados_da_roleta(store, dias: int) -> dict:
    from apps.stores.models import RoletaGiro, RoletaVista, StoreCouponRedemption

    dias = dias if dias in PERIODOS else 30
    desde_dia = timezone.localdate() - timedelta(days=dias - 1)
    desde = timezone.now() - timedelta(days=dias)

    apareceu = RoletaVista.objects.filter(store=store, dia__gte=desde_dia).aggregate(t=Sum('total'))['t'] or 0
    giros = RoletaGiro.objects.filter(store=store, criado_em__gte=desde)
    total_giros = giros.count()
    ganhos = giros.filter(cupom__isnull=False)
    cupons_ganhos = ganhos.count()
    # Pedido que vale como compra: mesmo critério de StoreCoupon.pedidos_de_verdade.
    usados = StoreCouponRedemption.objects.filter(
        store=store, coupon_id__in=ganhos.values('cupom_id'),
    ).filter(Q(order__payment_status='paid') | ~Q(order__status__in=['pending', 'cancelled', 'failed']))
    cupons_usados = usados.values('coupon_id').distinct().count()
    vendas = usados.aggregate(t=Sum('order__total'))['t'] or 0
    return {
        'apareceu': apareceu,
        'giros': total_giros,
        'sem_premio': total_giros - cupons_ganhos,
        'cupons_ganhos': cupons_ganhos,
        'cupons_usados': cupons_usados,
        'vendas': float(vendas),
        'conversao': _pct(cupons_usados, cupons_ganhos),
        'taxa_de_giro': _pct(total_giros, apareceu),
    }
