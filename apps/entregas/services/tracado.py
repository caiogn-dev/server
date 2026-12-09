"""Traçado pelas ruas: Google Directions com waypoints, cache e plano B (spec §6.4 passos 3–6)."""
import hashlib
import json
import logging
from dataclasses import asdict, dataclass
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from apps.entregas.regras import FATOR_RUA, MAX_PARADAS_GOOGLE, VELOCIDADE_APROX_KMH
from apps.entregas.services.montagem import Ponto, haversine_m, ordenar_aproximado
from apps.stores.services.geo.google_provider import GoogleMapsProvider

logger = logging.getLogger(__name__)

_TTL_TRACADO = int(timedelta(hours=24).total_seconds())
_TTL_CONTAGEM = int(timedelta(days=40).total_seconds())


@dataclass
class Tracado:
    ordem: list[int]
    duracoes_s: list[int]
    distancias_m: list[int]
    polyline: str
    distancia_m: int
    duracao_s: int
    aproximado: bool


def _chave(origem: Ponto, pontos: list[Ponto], otimizar: bool) -> str:
    bruto = json.dumps([[round(origem.lat, 5), round(origem.lng, 5)],
                        [[round(p.lat, 5), round(p.lng, 5)] for p in pontos], bool(otimizar)])
    return 'entregas:tracado:' + hashlib.sha1(bruto.encode()).hexdigest()


def _contar_chamada(n_paradas: int, otimizar: bool) -> None:
    chave = f'entregas:directions:{timezone.localdate().isoformat()}'
    cache.add(chave, 0, _TTL_CONTAGEM)
    try:
        cache.incr(chave)
    except ValueError:
        cache.set(chave, 1, _TTL_CONTAGEM)
    logger.info('entregas: directions %s paradas otimizar=%s', n_paradas, otimizar)


def _plano_b(origem: Ponto, pontos: list[Ponto], otimizar: bool) -> Tracado:
    ordem = ordenar_aproximado(origem, pontos) if otimizar else list(range(len(pontos)))
    caminho = [origem] + [pontos[i] for i in ordem]
    distancias = [round(haversine_m(caminho[i], caminho[i + 1]) * FATOR_RUA) for i in range(len(ordem))]
    duracoes = [round(d / (VELOCIDADE_APROX_KMH / 3.6)) for d in distancias]
    return Tracado(ordem, duracoes, distancias, '', sum(distancias), sum(duracoes), True)


def tracar(origem: Ponto, pontos: list[Ponto], *, otimizar: bool) -> Tracado:
    if not pontos:
        return Tracado([], [], [], '', 0, 0, False)
    if len(pontos) > MAX_PARADAS_GOOGLE:
        return _plano_b(origem, pontos, otimizar)

    chave = _chave(origem, pontos, otimizar)
    guardado = cache.get(chave)
    if guardado:
        return Tracado(**guardado)

    if otimizar and len(pontos) > 1:
        destino = max(range(len(pontos)), key=lambda i: haversine_m(origem, pontos[i]))
        indices = [i for i in range(len(pontos)) if i != destino] + [destino]
    else:
        indices = list(range(len(pontos)))

    _contar_chamada(len(pontos), otimizar)
    resposta = GoogleMapsProvider().route_with_stops(
        (origem.lat, origem.lng), [(pontos[i].lat, pontos[i].lng) for i in indices],
        optimize=otimizar and len(pontos) > 2,
    )
    if resposta is None:
        return _plano_b(origem, pontos, otimizar)

    tracado = Tracado(
        ordem=[indices[i] for i in resposta['ordem']],
        duracoes_s=[t['duracao_s'] for t in resposta['trechos']],
        distancias_m=[t['distancia_m'] for t in resposta['trechos']],
        polyline=resposta['polyline'],
        distancia_m=resposta['distancia_m'],
        duracao_s=resposta['duracao_s'],
        aproximado=False,
    )
    cache.set(chave, asdict(tracado), _TTL_TRACADO)
    if otimizar:
        # O envio da rota recomendada traça a mesma ordem sem otimizar: já fica pronto.
        na_ordem = [pontos[i] for i in tracado.ordem]
        cache.set(_chave(origem, na_ordem, False),
                  {**asdict(tracado), 'ordem': list(range(len(pontos)))}, _TTL_TRACADO)
    return tracado
