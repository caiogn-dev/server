"""Rota na rua: iniciar, entregue, não entregue, concluir e a posição do GPS (spec §6.3, §6.5).

Status do pedido só pelo `OrderService` — é ele que avisa o cliente, o iFood
(entrega própria) e o quadro do painel.
"""
import logging
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.entregas.models import Parada, Rota
from apps.entregas.services.fluxo import RotaInvalida, _rota_travada
from apps.stores.models import StoreOrder
from apps.stores.services.order_service import OrderService

logger = logging.getLogger(__name__)

_RESOLVIDOS = ('delivered', 'completed', 'cancelled', 'refunded', 'failed')
_SAIU_OU_ACABOU = ('out_for_delivery', *_RESOLVIDOS)


class ForaDeRota(Exception):
    """Posição sem rota em andamento: o app desliga o GPS (HTTP 409)."""


#: "Entreguei" a mais que isso do pino, com GPS bom e recente, pede confirmação.
LONGE_M = 500
#: Só acusa com GPS que dá para confiar: recente e preciso.
GPS_RECENTE = timedelta(minutes=3)
GPS_PRECISO_M = 100


class Longe(RotaInvalida):
    """14/12: Guilhermy marcou a Elinete a 2,7 km do endereço dela (32 s depois
    da Nair). Ela recebeu "Bom apetite!" sem ter recebido e o cartão na entrega
    virou pago. Com GPS confiável longe do pino, o app pergunta antes."""

    def __init__(self, distancia_m: int):
        self.distancia_m = distancia_m
        km = f'{distancia_m / 1000:.1f}'.replace('.', ',') + ' km' if distancia_m >= 1000 else f'{distancia_m} m'
        super().__init__(f'Você está a {km} desse endereço. Marque quando entregar lá.')


def distancia_ate(rota: Rota, parada: Parada, *, agora=None) -> int | None:
    """Metros do GPS do entregador até o pino da parada — None sem GPS confiável."""
    agora = agora or timezone.now()
    if None in (rota.pos_lat, rota.pos_lng, rota.pos_em, parada.lat, parada.lng):
        return None
    if agora - rota.pos_em > GPS_RECENTE:
        return None
    if rota.pos_precisao_m is not None and rota.pos_precisao_m > GPS_PRECISO_M:
        return None
    from apps.entregas.services.montagem import Ponto, haversine_m
    return round(haversine_m(Ponto(float(rota.pos_lat), float(rota.pos_lng)),
                             Ponto(float(parada.lat), float(parada.lng))))


def _limpar_posicao(rota: Rota) -> list[str]:
    rota.pos_lat = rota.pos_lng = rota.pos_precisao_m = rota.pos_em = rota.pos_recebida_em = None
    return ['pos_lat', 'pos_lng', 'pos_precisao_m', 'pos_em', 'pos_recebida_em']


def iniciar_rota(rota: Rota, *, agora=None) -> int:
    """Rota sai: pedidos pendentes → out_for_delivery. Devolve quantos ainda estavam na cozinha."""
    agora = agora or timezone.now()
    with transaction.atomic():
        atual = _rota_travada(rota.pk)  # dois toques em "Iniciar": o segundo espera e vê que já saiu
        if atual.status != Rota.Status.ENVIADA:
            raise RotaInvalida(
                'A rota já saiu.' if atual.status == Rota.Status.EM_ANDAMENTO else 'A rota já terminou.')
        ids = list(StoreOrder.objects.filter(paradas_de_entrega__rota=atual,
                                             paradas_de_entrega__status=Parada.Status.PENDENTE)
                   .values_list('pk', flat=True).distinct())
        # Trava e relê o status (FOR UPDATE não aceita DISTINCT): cancelado no meio não sai.
        pedidos = StoreOrder.objects.select_for_update(of=('self',)).filter(pk__in=ids).order_by('pk')
        em_preparo = 0
        for pedido in pedidos:
            em_preparo += pedido.status in ('confirmed', 'preparing')
            if pedido.status not in _SAIU_OU_ACABOU:
                OrderService().update_status(pedido, 'out_for_delivery')
        atraso = agora - atual.enviada_em
        for parada in atual.paradas.filter(eta__isnull=False):
            parada.eta = parada.eta + atraso
            parada.save(update_fields=['eta', 'updated_at'])
        atual.status, atual.iniciada_em = Rota.Status.EM_ANDAMENTO, agora
        atual.save(update_fields=['status', 'iniciada_em', 'updated_at'])
    rota.refresh_from_db()
    return em_preparo


def _parada_travada(parada: Parada) -> Parada:
    _rota_travada(parada.rota_id)
    return (Parada.objects.select_for_update(of=('self',)).select_related('rota__loja', 'rota__entregador')
            .get(pk=parada.pk))


def _resolver(parada: Parada):
    if parada.status != Parada.Status.PENDENTE:
        raise RotaInvalida('Essa entrega já foi resolvida.')
    if parada.rota.status != Rota.Status.EM_ANDAMENTO:
        raise RotaInvalida('Inicie a rota primeiro.')


def marcar_entregue(parada: Parada, *, agora=None, conferir_distancia: bool = False) -> Rota:
    """`conferir_distancia`: o toque do entregador no app. O painel não confere."""
    agora = agora or timezone.now()
    with transaction.atomic():
        atual = _parada_travada(parada)
        _resolver(atual)
        distancia = distancia_ate(atual.rota, atual, agora=agora)
        longe = distancia is not None and distancia > LONGE_M
        if longe and conferir_distancia:
            raise Longe(distancia)
        # Parada resolvida ANTES dos pedidos: o receiver do status à mão a encontra já fechada.
        atual.status, atual.resolvida_em = Parada.Status.ENTREGUE, agora
        atual.save(update_fields=['status', 'resolvida_em', 'updated_at'])
        for pedido in atual.pedidos.select_for_update(of=('self',)).order_by('pk'):
            if longe:
                # Fica no pedido: quem olha depois sabe que foi marcado longe.
                pedido.metadata = {**(pedido.metadata or {}), 'entregue_longe_m': distancia}
                pedido.save(update_fields=['metadata', 'updated_at'])
            if pedido.status not in _RESOLVIDOS:
                OrderService().update_status(pedido, 'delivered')
        concluir_se_acabou(atual.rota, agora=agora)
        _avisar_rota_dinamica(atual.rota)
    parada.refresh_from_db()
    return atual.rota


def marcar_nao_entregue(parada: Parada, motivo: str, *, agora=None) -> Rota:
    motivo = (motivo or '').strip()
    if not motivo:
        raise RotaInvalida('Diga o motivo.')
    agora = agora or timezone.now()
    with transaction.atomic():
        atual = _parada_travada(parada)
        _resolver(atual)
        atual.status, atual.motivo, atual.resolvida_em = Parada.Status.NAO_ENTREGUE, motivo[:200], agora
        atual.save(update_fields=['status', 'motivo', 'resolvida_em', 'updated_at'])
        concluir_se_acabou(atual.rota, agora=agora)
        _avisar_rota_dinamica(atual.rota)
    parada.refresh_from_db()
    return atual.rota


def _avisar_rota_dinamica(rota: Rota) -> None:
    """Parada resolvida: a rota dinâmica (sombra) registra. Nunca derruba a baixa."""
    from apps.entregas.services import desvio
    try:
        desvio.parada_resolvida(rota)
    except Exception:  # noqa: BLE001
        logger.exception('[desvio] rota %s', rota.pk)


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
