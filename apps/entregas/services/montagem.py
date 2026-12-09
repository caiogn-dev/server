"""Matemática da rota, pura (sem banco): paradas, divisão entre entregadores, ordem e ETA.

Haversine e ângulo vêm do `bundle_engine.py` do Toca; o resto é desta casa.
"""
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from apps.entregas.regras import MINUTOS_NA_PORTA, PAGAMENTO_PADRAO, RAIO_MESMA_PORTA_M

_RAIO_TERRA_M = 6_371_000


@dataclass(frozen=True)
class Ponto:
    lat: float
    lng: float


@dataclass
class PedidoNoMapa:
    id: str
    lat: float | None
    lng: float | None
    telefone: str
    casa: str
    prazo: datetime | None
    km: float | None


@dataclass
class ParadaPlanejada:
    pedidos: list[PedidoNoMapa]
    ponto: Ponto

    @property
    def prazo(self) -> datetime | None:
        prazos = [p.prazo for p in self.pedidos if p.prazo is not None]
        return min(prazos) if prazos else None

    @property
    def km(self) -> float | None:
        kms = [p.km for p in self.pedidos if p.km is not None]
        return max(kms) if kms else None


def haversine_m(a: Ponto, b: Ponto) -> float:
    la1, la2 = math.radians(a.lat), math.radians(b.lat)
    dla, dlo = la2 - la1, math.radians(b.lng - a.lng)
    h = math.sin(dla / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlo / 2) ** 2
    return 2 * _RAIO_TERRA_M * math.asin(math.sqrt(h))


def angulo(origem: Ponto, p: Ponto) -> float:
    """Graus 0–360 em volta da origem (leste = 0, anti-horário)."""
    dx = (p.lng - origem.lng) * math.cos(math.radians(origem.lat))
    dy = p.lat - origem.lat
    return math.degrees(math.atan2(dy, dx)) % 360


def agrupar_paradas(pedidos: list[PedidoNoMapa]) -> tuple[list[ParadaPlanejada], list[PedidoNoMapa]]:
    """Mesma porta = mesma sacola da casa, ou mesmo telefone a até RAIO_MESMA_PORTA_M."""
    paradas, sem_pino = [], []
    for pedido in pedidos:
        if pedido.lat is None or pedido.lng is None:
            sem_pino.append(pedido)
            continue
        ponto = Ponto(float(pedido.lat), float(pedido.lng))
        destino = next((
            parada for parada in paradas
            if (pedido.casa and any(p.casa == pedido.casa for p in parada.pedidos))
            or (pedido.telefone and any(p.telefone == pedido.telefone for p in parada.pedidos)
                and haversine_m(ponto, parada.ponto) <= RAIO_MESMA_PORTA_M)
        ), None)
        if destino is None:
            paradas.append(ParadaPlanejada([pedido], ponto))
        else:
            destino.pedidos.append(pedido)
    return paradas, sem_pino


def dividir_por_angulo(origem: Ponto, paradas: list[ParadaPlanejada], n: int) -> list[list[ParadaPlanejada]]:
    """N fatias contíguas em volta da sede, com carga parecida.

    Começa logo depois do maior vão angular; cada corte cai no maior vão a até
    ~1/3 do tamanho médio do corte ideal — assim um bairro não é partido ao meio
    só para igualar a contagem.
    """
    n = min(n, len(paradas))
    if n <= 0:
        return []
    ordenadas = sorted(paradas, key=lambda p: angulo(origem, p.ponto))
    k = len(ordenadas)
    angs = [angulo(origem, p.ponto) for p in ordenadas]
    if k > 1:
        vaos = [(angs[(i + 1) % k] - angs[i]) % 360 for i in range(k)]
        inicio = (max(range(k), key=lambda i: vaos[i]) + 1) % k
        ordenadas = ordenadas[inicio:] + ordenadas[:inicio]
        angs = angs[inicio:] + angs[:inicio]
    folga = max(1, (k // n) // 3)
    cortes, anterior = [], 0
    for g in range(1, n):
        ideal = round(g * k / n)
        menor, maior = max(anterior + 1, ideal - folga), min(k - (n - g), ideal + folga)
        corte = max(range(menor, maior + 1), key=lambda c: ((angs[c] - angs[c - 1]) % 360, -abs(c - ideal)))
        cortes.append(corte)
        anterior = corte
    limites = [0, *cortes, k]
    return [ordenadas[limites[i]:limites[i + 1]] for i in range(n)]


def _comprimento(origem: Ponto, pontos: list[Ponto], ordem: list[int]) -> float:
    caminho = [origem] + [pontos[i] for i in ordem]
    return sum(haversine_m(caminho[i], caminho[i + 1]) for i in range(len(caminho) - 1))


def ordenar_aproximado(origem: Ponto, pontos: list[Ponto]) -> list[int]:
    """Vizinho mais próximo + 2-opt; rota aberta (o entregador não precisa voltar)."""
    restantes, ordem, atual = set(range(len(pontos))), [], origem
    while restantes:
        proximo = min(restantes, key=lambda i: (haversine_m(atual, pontos[i]), i))
        ordem.append(proximo)
        restantes.remove(proximo)
        atual = pontos[proximo]
    melhorou = True
    while melhorou:
        melhorou = False
        for i in range(len(ordem) - 1):
            for j in range(i + 1, len(ordem)):
                nova = ordem[:i] + ordem[i:j + 1][::-1] + ordem[j + 1:]
                if _comprimento(origem, pontos, nova) < _comprimento(origem, pontos, ordem) - 1e-6:
                    ordem, melhorou = nova, True
    return ordem


def etas(base: datetime, duracoes_s: list[int]) -> list[datetime]:
    resultado, acumulado = [], 0
    for i, duracao in enumerate(duracoes_s):
        acumulado += int(duracao)
        resultado.append(base + timedelta(seconds=acumulado, minutes=MINUTOS_NA_PORTA * i))
    return resultado


def regra_de_pagamento(base_metadata: dict | None) -> dict:
    propria = (((base_metadata or {}).get('entregas') or {}).get('pagamento')) or {}
    return {chave: str(propria.get(chave, padrao)) for chave, padrao in PAGAMENTO_PADRAO.items()}


def estimativa_ao_entregador(entregador, km: float | None, regra: dict) -> Decimal | None:
    """Por parada: base + por_km acima de km_incluidos. `entregador` entra quando a
    Aurora vier com tabela própria (spec §3) — hoje todos usam a regra da loja-base."""
    if km is None:
        return None
    excedente = max(Decimal('0'), Decimal(str(km)) - Decimal(str(regra['km_incluidos'])))
    valor = Decimal(str(regra['base'])) + Decimal(str(regra['por_km'])) * excedente
    return valor.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
