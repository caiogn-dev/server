"""Rota dinâmica, fase sombra: perceber quando o traçado ficou velho (plano 21/12, S3 + S5).

O traçado é calculado na saída. Se o entregador desvia, a linha no app, no
painel e o horário de chegada ficam velhos. Antes de recalcular de verdade
(Google, custo), a casa liga `metadata['entregas']['recalculo'] = 'sombra'` e o
servidor só escreve no log:

    [desvio] rota <id> motivo=<desvio|eta_vencido|parada_resolvida> dist=<m>m prec=<m>m modo=sombra

Com 2–3 dias de rua dá para calibrar `DESVIO_M` / `DESVIO_PINGS` com dado real
(a posição da rota é apagada no fim, então este log é o único histórico).
`desligado` (padrão) não mede nada. O recálculo (`ligado`) vem depois.

Tudo aqui é matemática: nada chama o Google.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from apps.entregas.models import Parada, Rota
from apps.entregas.regras import (
    DESVIO_M, DESVIO_PINGS, DESVIO_PRECISAO_M, ETA_FOLGA_S, ETA_LONGE_M,
)
from apps.entregas.services.geometria import decodificar_polyline, distancia_ao_tracado_m
from apps.entregas.services.montagem import Ponto, haversine_m

logger = logging.getLogger(__name__)

MODOS = ('desligado', 'sombra')
_TTL_CONTA_S = 5 * 60
_TTL_ETA_S = 6 * 60 * 60


@dataclass(frozen=True)
class Gatilho:
    motivo: str          # desvio | eta_vencido
    distancia_m: int


def modo(loja) -> str:
    valor = ((loja.metadata or {}).get('entregas') or {}).get('recalculo')
    return valor if valor in MODOS else 'desligado'


def checar(rota: Rota, *, agora=None) -> Gatilho | None:
    """Olha a última posição gravada da rota. Chamar uma vez por posição gravada."""
    agora = agora or timezone.now()
    if rota.status != Rota.Status.EM_ANDAMENTO or rota.pos_lat is None or rota.pos_lng is None:
        return None
    if rota.pos_precisao_m is None or rota.pos_precisao_m > DESVIO_PRECISAO_M:
        return None
    ponto = Ponto(float(rota.pos_lat), float(rota.pos_lng))

    if rota.polyline and not rota.aproximado:
        distancia = distancia_ao_tracado_m(ponto, decodificar_polyline(rota.polyline))
        chave = f'entregas:desvio:{rota.pk}'
        if distancia is not None and distancia > DESVIO_M:
            cache.add(chave, 0, _TTL_CONTA_S)
            try:
                seguidos = cache.incr(chave)
            except ValueError:
                cache.set(chave, 1, _TTL_CONTA_S)
                seguidos = 1
            if seguidos >= DESVIO_PINGS:
                cache.delete(chave)
                return Gatilho('desvio', round(distancia))
        else:
            cache.delete(chave)

    return _eta_vencido(rota, ponto, agora)


def _eta_vencido(rota: Rota, ponto: Ponto, agora) -> Gatilho | None:
    proxima = (rota.paradas.filter(status=Parada.Status.PENDENTE, lat__isnull=False, lng__isnull=False)
               .order_by('ordem').first())
    if proxima is None or proxima.eta is None or agora <= proxima.eta + timedelta(seconds=ETA_FOLGA_S):
        return None
    distancia = haversine_m(ponto, Ponto(float(proxima.lat), float(proxima.lng)))
    if distancia <= ETA_LONGE_M:
        return None
    # Uma vez por ETA: o ping seguinte não repete o mesmo aviso.
    if not cache.add(f'entregas:eta_vencido:{proxima.pk}:{int(proxima.eta.timestamp())}', 1, _TTL_ETA_S):
        return None
    return Gatilho('eta_vencido', round(distancia))


def _registrar(rota: Rota, motivo: str, distancia_m: int | None, estado: str) -> None:
    logger.info('[desvio] rota %s motivo=%s dist=%sm prec=%sm modo=%s', rota.pk, motivo,
                distancia_m if distancia_m is not None else '-',
                rota.pos_precisao_m if rota.pos_precisao_m is not None else '-', estado)


def reagir_a_posicao(rota: Rota, *, agora=None) -> Gatilho | None:
    """Chamado pela view do GPS depois de gravar a posição."""
    estado = modo(rota.loja)
    if estado == 'desligado':
        return None
    gatilho = checar(rota, agora=agora)
    if gatilho:
        _registrar(rota, gatilho.motivo, gatilho.distancia_m, estado)
    return gatilho


def parada_resolvida(rota: Rota) -> None:
    """Entregue ou não entregue: com pendentes, o traçado perde trechos e os ETAs mudam."""
    estado = modo(rota.loja)
    if estado == 'desligado':
        return
    rota_id = rota.pk

    def _depois():
        atual = Rota.objects.select_related('loja').filter(pk=rota_id).first()
        if atual and atual.status == Rota.Status.EM_ANDAMENTO and atual.paradas.filter(
                status=Parada.Status.PENDENTE).exists():
            _registrar(atual, 'parada_resolvida', None, estado)

    transaction.on_commit(_depois)
