"""Recomendação automática de rotas (spec §6.4): pronta no GET, refeita quando a fila muda."""
import hashlib
import json
from datetime import date, datetime, time, timedelta

from django.core.cache import cache
from django.utils import timezone

from apps.entregas.models import Rota
from apps.entregas.regras import MAX_PARADAS_GOOGLE, RECALCULO_MINIMO_S
from apps.entregas.services.adaptador import origem_da_base, pedido_no_mapa
from apps.entregas.services.fila import fila_para_sair, janela_do_pedido
from apps.entregas.services.grupo import entregadores_do_grupo, registros_do_entregador
from apps.entregas.services.montagem import (
    agrupar_paradas, dividir_por_angulo, estimativa_ao_entregador, etas, ordenar_aproximado, regra_de_pagamento,
)
from apps.entregas.services.tracado import tracar
from apps.stores.models import Store

_TTL = int(timedelta(hours=12).total_seconds())
_ETA_VALE = timedelta(minutes=5)  # fila parada: o ETA anda com o relógio (Directions vem do cache)


def _livres(no_turno):
    return [e for e in no_turno
            if not Rota.objects.filter(entregador__in=registros_do_entregador(e), status__in=Rota.ATIVAS).exists()]


def _impressao(fila, no_turno, livres, origem) -> str:
    bruto = json.dumps([
        sorted([str(p.pk), p.status, str(p.delivery_lat), str(p.delivery_lng)] for p in fila),
        sorted(str(e.pk) for e in no_turno), sorted(str(e.pk) for e in livres),
        [origem.lat, origem.lng] if origem else None,
    ])
    return hashlib.sha1(bruto.encode()).hexdigest()


def _inicio(dia: date, agora: datetime, pedidos_da_rota) -> datetime:
    if dia == timezone.localdate(agora):
        return agora
    inicios = [j[0] for j in (janela_do_pedido(p) for p in pedidos_da_rota) if j]
    if inicios:
        return min(inicios)
    return datetime.combine(dia, time(8, 0), tzinfo=timezone.get_current_timezone())


def _atrasadas(paradas, lista_etas):
    return [p for p, eta in zip(paradas, lista_etas) if p.prazo and eta > p.prazo]


def _rota_recomendada(origem, entregador, fatia, inicio, regra) -> dict:
    tracado = tracar(origem, [p.ponto for p in fatia], otimizar=True)
    ordenadas = [fatia[i] for i in tracado.ordem]
    lista_etas = etas(inicio, tracado.duracoes_s)
    atrasadas = _atrasadas(ordenadas, lista_etas)
    if atrasadas:
        # Horário prometido: tenta as atrasadas primeiro, na ordem do prazo.
        primeiro = sorted(atrasadas, key=lambda p: p.prazo)
        nova = primeiro + [p for p in ordenadas if all(p is not a for a in primeiro)]
        tracado2 = tracar(origem, [p.ponto for p in nova], otimizar=False)
        etas2 = etas(inicio, tracado2.duracoes_s)
        if len(_atrasadas(nova, etas2)) < len(atrasadas):
            ordenadas, tracado, lista_etas = nova, tracado2, etas2
    paradas = []
    for parada, eta in zip(ordenadas, lista_etas):
        estimativa = estimativa_ao_entregador(entregador, parada.km, regra)
        paradas.append({
            'pedidos': [p.id for p in parada.pedidos],
            'lat': parada.ponto.lat, 'lng': parada.ponto.lng,
            'eta': eta.isoformat(), 'km': parada.km,
            'estimativa': str(estimativa) if estimativa is not None else None,
            'atrasa': bool(parada.prazo and eta > parada.prazo),
        })
    return {
        'entregador': {'id': str(entregador.pk), 'nome': entregador.nome} if entregador else None,
        'paradas': paradas, 'polyline': tracado.polyline, 'distancia_m': tracado.distancia_m,
        'duracao_s': tracado.duracao_s, 'aproximado': tracado.aproximado,
    }


def _calcular(base, dia, agora, fila, no_turno, livres, origem) -> dict:
    resultado = {'rotas': [], 'sem_localizacao': [], 'aviso': '', 'calculada_em': agora.isoformat()}
    if origem is None:
        resultado['aviso'] = 'Sede sem localização no cadastro'
        return resultado
    if not fila:
        return resultado
    if not no_turno:
        resultado['aviso'] = 'Ninguém no turno'
        return resultado

    pedidos = {str(p.pk): p for p in fila}
    paradas, sem_pino = agrupar_paradas([pedido_no_mapa(p, origem) for p in fila])
    resultado['sem_localizacao'] = [p.id for p in sem_pino]
    entregadores = sorted(livres, key=lambda e: (e.nome, str(e.pk))) or [None]

    planejadas = []
    for i, fatia in enumerate(dividir_por_angulo(origem, paradas, len(entregadores))):
        entregador = entregadores[i] if i < len(entregadores) else None
        if len(fatia) <= MAX_PARADAS_GOOGLE:
            planejadas.append((entregador, fatia))
            continue
        na_ordem = [fatia[j] for j in ordenar_aproximado(origem, [p.ponto for p in fatia])]
        pedacos = [na_ordem[k:k + MAX_PARADAS_GOOGLE] for k in range(0, len(na_ordem), MAX_PARADAS_GOOGLE)]
        planejadas += [(entregador if k == 0 else None, pedaco) for k, pedaco in enumerate(pedacos)]

    regra = regra_de_pagamento(base.metadata)
    for entregador, fatia in planejadas:
        inicio = _inicio(dia, agora, [pedidos[p.id] for parada in fatia for p in parada.pedidos])
        resultado['rotas'].append(_rota_recomendada(origem, entregador, fatia, inicio, regra))
    return resultado


def recomendar(base: Store, dia: date, *, forcar: bool = False, agora: datetime | None = None) -> dict:
    agora = agora or timezone.now()
    fila, _ = fila_para_sair(base, dia)
    origem = origem_da_base(base)
    no_turno = [e for e in entregadores_do_grupo(base) if e.no_turno]
    livres = _livres(no_turno)
    impressao = _impressao(fila, no_turno, livres, origem)

    chave = f'entregas:rec:{base.pk}:{dia.isoformat()}'
    guardado = cache.get(chave)
    if guardado and not forcar:
        idade = agora - datetime.fromisoformat(guardado['em'])
        if guardado['fp'] == impressao and idade < _ETA_VALE:
            return {**guardado['resultado'], 'desatualizada': False}
        if guardado['fp'] != impressao and idade < timedelta(seconds=RECALCULO_MINIMO_S):
            return {**guardado['resultado'], 'desatualizada': True}

    resultado = _calcular(base, dia, agora, fila, no_turno, livres, origem)
    cache.set(chave, {'fp': impressao, 'em': agora.isoformat(), 'resultado': resultado}, _TTL)
    return {**resultado, 'desatualizada': False}
