"""Rota na rua: iniciar, entregue, não entregue, concluir e a posição do GPS (spec §6.3, §6.5).

Status do pedido só pelo `OrderService` — é ele que avisa o cliente, o iFood
(entrega própria) e o quadro do painel.
"""
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.entregas.models import Parada, Rota
from apps.entregas.services.fluxo import RotaInvalida
from apps.stores.models import StoreOrder
from apps.stores.services.order_service import OrderService

_RESOLVIDOS = ('delivered', 'completed', 'cancelled', 'refunded', 'failed')
_SAIU_OU_ACABOU = ('out_for_delivery', *_RESOLVIDOS)


class ForaDeRota(Exception):
    """Posição sem rota em andamento: o app desliga o GPS (HTTP 409)."""


def _limpar_posicao(rota: Rota) -> list[str]:
    rota.pos_lat = rota.pos_lng = rota.pos_precisao_m = rota.pos_em = rota.pos_recebida_em = None
    return ['pos_lat', 'pos_lng', 'pos_precisao_m', 'pos_em', 'pos_recebida_em']


def iniciar_rota(rota: Rota, *, agora=None) -> int:
    """Rota sai: pedidos pendentes → out_for_delivery. Devolve quantos ainda estavam na cozinha."""
    agora = agora or timezone.now()
    if rota.status != Rota.Status.ENVIADA:
        raise RotaInvalida('A rota já saiu.' if rota.status == Rota.Status.EM_ANDAMENTO else 'A rota já terminou.')
    with transaction.atomic():
        pedidos = StoreOrder.objects.filter(
            paradas_de_entrega__rota=rota, paradas_de_entrega__status=Parada.Status.PENDENTE).distinct()
        em_preparo = 0
        for pedido in pedidos:
            em_preparo += pedido.status in ('confirmed', 'preparing')
            if pedido.status not in _SAIU_OU_ACABOU:
                OrderService().update_status(pedido, 'out_for_delivery')
        atraso = agora - rota.enviada_em
        for parada in rota.paradas.filter(eta__isnull=False):
            parada.eta = parada.eta + atraso
            parada.save(update_fields=['eta', 'updated_at'])
        rota.status, rota.iniciada_em = Rota.Status.EM_ANDAMENTO, agora
        rota.save(update_fields=['status', 'iniciada_em', 'updated_at'])
    return em_preparo


def _resolver(parada: Parada):
    if parada.status != Parada.Status.PENDENTE:
        raise RotaInvalida('Essa entrega já foi resolvida.')
    if parada.rota.status != Rota.Status.EM_ANDAMENTO:
        raise RotaInvalida('Inicie a rota primeiro.')


def marcar_entregue(parada: Parada, *, agora=None) -> Rota:
    _resolver(parada)
    agora = agora or timezone.now()
    with transaction.atomic():
        # Parada resolvida ANTES dos pedidos: o receiver do status à mão a encontra já fechada.
        parada.status, parada.resolvida_em = Parada.Status.ENTREGUE, agora
        parada.save(update_fields=['status', 'resolvida_em', 'updated_at'])
        for pedido in parada.pedidos.all():
            if pedido.status not in _RESOLVIDOS:
                OrderService().update_status(pedido, 'delivered')
        concluir_se_acabou(parada.rota, agora=agora)
    return parada.rota


def marcar_nao_entregue(parada: Parada, motivo: str, *, agora=None) -> Rota:
    motivo = (motivo or '').strip()
    if not motivo:
        raise RotaInvalida('Diga o motivo.')
    _resolver(parada)
    agora = agora or timezone.now()
    with transaction.atomic():
        parada.status, parada.motivo, parada.resolvida_em = Parada.Status.NAO_ENTREGUE, motivo[:200], agora
        parada.save(update_fields=['status', 'motivo', 'resolvida_em', 'updated_at'])
        concluir_se_acabou(parada.rota, agora=agora)
    return parada.rota


def concluir_se_acabou(rota: Rota, *, agora=None) -> bool:
    if rota.status not in Rota.ATIVAS:
        return False
    if not rota.paradas.exists() or rota.paradas.filter(status=Parada.Status.PENDENTE).exists():
        return False
    rota.status, rota.concluida_em = Rota.Status.CONCLUIDA, agora or timezone.now()
    rota.save(update_fields=['status', 'concluida_em', *_limpar_posicao(rota), 'updated_at'])
    return True


def registrar_posicao(rota: Rota, *, lat: float, lng: float, precisao_m: int | None, em, agora=None) -> bool:
    """Guarda a última posição. Ponto mais velho que o atual é ignorado (fila offline do app)."""
    agora = agora or timezone.now()
    if rota.status != Rota.Status.EM_ANDAMENTO:
        raise ForaDeRota
    if em > agora + timedelta(minutes=2):
        em = agora  # relógio do celular adiantado não pode travar a posição
    if rota.pos_em is not None and em <= rota.pos_em:
        return False
    campos = {
        'pos_lat': Decimal(str(round(float(lat), 6))), 'pos_lng': Decimal(str(round(float(lng), 6))),
        'pos_precisao_m': int(precisao_m) if precisao_m is not None else None,
        'pos_em': em, 'pos_recebida_em': agora,
    }
    gravou = (Rota.objects.filter(pk=rota.pk, status=Rota.Status.EM_ANDAMENTO)
              .filter(Q(pos_em__isnull=True) | Q(pos_em__lt=em)).update(**campos, updated_at=agora))
    if not gravou:
        if not Rota.objects.filter(pk=rota.pk, status=Rota.Status.EM_ANDAMENTO).exists():
            raise ForaDeRota
        return False
    for campo, valor in campos.items():
        setattr(rota, campo, valor)
    return True
