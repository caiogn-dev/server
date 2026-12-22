"""Geometria do traçado, sem Google: decodificar o polyline e medir a distância até ele.

A cidade é pequena, então uma projeção plana local (equiretangular em torno do
ponto) dá erro desprezível para distâncias de dezenas a centenas de metros.
"""
from __future__ import annotations

import math

from apps.entregas.services.montagem import Ponto

_RAIO_DA_TERRA_M = 6_371_008.8


def decodificar_polyline(texto: str) -> list[Ponto]:
    """Encoded Polyline Algorithm Format do Google (precisão 1e-5)."""
    pontos: list[Ponto] = []
    i = lat = lng = 0
    while i < len(texto):
        delta = []
        for _ in range(2):
            resultado = deslocamento = 0
            while True:
                b = ord(texto[i]) - 63
                i += 1
                resultado |= (b & 0x1F) << deslocamento
                deslocamento += 5
                if b < 0x20:
                    break
            delta.append(~(resultado >> 1) if resultado & 1 else resultado >> 1)
        lat += delta[0]
        lng += delta[1]
        pontos.append(Ponto(lat / 1e5, lng / 1e5))
    return pontos


def distancia_ao_tracado_m(ponto: Ponto, tracado: list[Ponto]) -> float | None:
    """Menor distância (m) do ponto a qualquer trecho do traçado; None sem traçado."""
    if not tracado:
        return None
    escala_lng = math.cos(math.radians(ponto.lat))

    def plano(p: Ponto) -> tuple[float, float]:
        return (math.radians(p.lng - ponto.lng) * escala_lng * _RAIO_DA_TERRA_M,
                math.radians(p.lat - ponto.lat) * _RAIO_DA_TERRA_M)

    xy = [plano(p) for p in tracado]
    if len(xy) == 1:
        return math.hypot(*xy[0])
    return min(_ate_o_trecho(a, b) for a, b in zip(xy, xy[1:]))


def _ate_o_trecho(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Distância da origem (o ponto) ao segmento ab, no plano."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    comprimento2 = dx * dx + dy * dy
    t = 0.0 if comprimento2 == 0 else max(0.0, min(1.0, -(a[0] * dx + a[1] * dy) / comprimento2))
    return math.hypot(a[0] + t * dx, a[1] + t * dy)
