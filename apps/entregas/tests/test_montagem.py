"""Montagem pura: nada de banco aqui."""
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from apps.entregas.regras import PAGAMENTO_PADRAO
from apps.entregas.services.montagem import (
    ParadaPlanejada, PedidoNoMapa, Ponto, agrupar_paradas, angulo, dividir_por_angulo, estimativa_ao_entregador,
    etas, haversine_m, ordenar_aproximado, regra_de_pagamento,
)
from apps.entregas.tests.util import TZ

O = Ponto(-10.1852, -48.3036)
_n = [0]


def _ped(i, lat, lng, tel='', casa='', prazo=None, km=None):
    return PedidoNoMapa(str(i), lat, lng, tel, casa, prazo, km)


def _parada(lat, lng):
    _n[0] += 1
    return ParadaPlanejada([_ped(_n[0], lat, lng)], Ponto(lat, lng))


def _ids(grupo):
    return sorted(p.pedidos[0].id for p in grupo)


def test_haversine_um_grau_de_latitude():
    assert haversine_m(Ponto(0, 0), Ponto(1, 0)) == pytest.approx(111_195, rel=0.001)


def test_angulo_leste_e_norte():
    assert angulo(Ponto(0, 0), Ponto(0, 1)) == pytest.approx(0, abs=0.01)
    assert angulo(Ponto(0, 0), Ponto(1, 0)) == pytest.approx(90, abs=0.01)


def test_mesmo_cliente_na_mesma_porta_vira_uma_parada():
    paradas, _ = agrupar_paradas([_ped(1, -10.2, -48.33, '63911'), _ped(2, -10.20009, -48.33, '63911')])  # ~10 m
    assert [len(p.pedidos) for p in paradas] == [2]


def test_vizinhos_diferentes_nao_juntam():
    paradas, _ = agrupar_paradas([_ped(1, -10.2, -48.33, '63911'), _ped(2, -10.20009, -48.33, '63922')])
    assert len(paradas) == 2


def test_telefone_vazio_nao_junta():  # Review Focus 3
    assert len(agrupar_paradas([_ped(1, -10.2, -48.33), _ped(2, -10.20009, -48.33)])[0]) == 2


def test_mesmo_cliente_a_40m_sao_duas():
    assert len(agrupar_paradas([_ped(1, -10.2, -48.33, '63911'), _ped(2, -10.20036, -48.33, '63911')])[0]) == 2


def test_sacola_da_casa_e_uma_parada():
    paradas, _ = agrupar_paradas([_ped(1, -10.2, -48.33, casa='c1'), _ped(2, -10.2, -48.33, casa='c1')])
    assert [len(p.pedidos) for p in paradas] == [2]


def test_sem_pino_fica_de_fora():
    paradas, sem = agrupar_paradas([_ped(1, None, None)])
    assert (paradas, [p.id for p in sem]) == ([], ['1'])


def test_prazo_e_km_da_parada():
    cedo, tarde = datetime(2026, 12, 9, 11, tzinfo=TZ), datetime(2026, 12, 9, 12, tzinfo=TZ)
    paradas, _ = agrupar_paradas([_ped(1, -10.2, -48.33, '6391', prazo=tarde, km=2.0),
                                  _ped(2, -10.2, -48.33, '6391', prazo=cedo, km=3.5)])
    assert (paradas[0].prazo, paradas[0].km) == (cedo, 3.5)


def test_dois_aglomerados_dois_entregadores():
    norte = [_parada(-10.15, -48.30 + i * 0.002) for i in range(3)]
    sul = [_parada(-10.22, -48.30 + i * 0.002) for i in range(3)]
    grupos = dividir_por_angulo(O, norte + sul, 2)
    assert sorted(map(_ids, grupos)) == sorted([_ids(norte), _ids(sul)])


def test_aglomerado_no_zero_grau_nao_e_cortado():
    # leste da sede = ângulo 0°: um aglomerado em ~359°/0°/1° e outro a oeste (~180°)
    leste = [_parada(-10.1852 + d, -48.25) for d in (-0.001, 0.0, 0.001)]
    oeste = [_parada(-10.1852 + d, -48.36) for d in (-0.001, 0.001)]
    assert sorted(map(_ids, dividir_por_angulo(O, leste + oeste, 2))) == sorted([_ids(leste), _ids(oeste)])


def test_mais_entregadores_que_paradas():
    paradas = [_parada(-10.2, -48.3), _parada(-10.1, -48.3)]
    assert len(dividir_por_angulo(O, paradas, 3)) == 2


def test_um_entregador_leva_tudo():
    paradas = [_parada(-10.2, -48.3), _parada(-10.1, -48.2)]
    assert [len(g) for g in dividir_por_angulo(O, paradas, 1)] == [2]


def test_sem_paradas_ou_sem_entregador():
    assert dividir_por_angulo(O, [], 2) == [] and dividir_por_angulo(O, [_parada(-10.2, -48.3)], 0) == []


def test_ordem_aproximada_em_linha():
    pts = [Ponto(-10.1852, -48.30), Ponto(-10.1852, -48.29), Ponto(-10.1852, -48.28)]
    assert ordenar_aproximado(O, [pts[2], pts[0], pts[1]]) == [1, 2, 0]


def test_dois_opt_desfaz_cruzamento():
    # quatro cantos de um quadrado a leste: a melhor rota aberta não cruza
    a, b, c, d = Ponto(-10.18, -48.29), Ponto(-10.18, -48.27), Ponto(-10.20, -48.27), Ponto(-10.20, -48.29)
    ordem = ordenar_aproximado(O, [a, c, b, d])
    caminho = [O] + [[a, c, b, d][i] for i in ordem]
    total = sum(haversine_m(caminho[i], caminho[i + 1]) for i in range(len(caminho) - 1))
    assert total == pytest.approx(min(
        sum(haversine_m(x, y) for x, y in zip([O, a, b, c], [a, b, c, d])),
        sum(haversine_m(x, y) for x, y in zip([O, d, c, b], [d, c, b, a])),
    ), rel=0.001)


def test_eta_soma_trechos_e_porta():
    base = datetime(2026, 12, 9, 11, 0, tzinfo=TZ)
    assert etas(base, [600, 300]) == [base + timedelta(seconds=600), base + timedelta(seconds=900, minutes=3)]


# Dono 22/12: "o preço fixo para o entregador vai ficar 8,00 por entrega" —
# R$ 8 em qualquer distância (antes, 08/12: +R$ 1/km acima de 3 km). Só o
# repasse; o preço do cliente segue por km.
@pytest.mark.parametrize('km,valor', [(2, '8.00'), (3, '8.00'), (5.4, '8.00'), (11.07, '8.00'), (None, None)])
def test_estimativa_padrao(km, valor):
    v = estimativa_ao_entregador(None, km, PAGAMENTO_PADRAO)
    assert (str(v) if v is not None else None) == valor


def test_estimativa_com_regra_da_loja():
    regra = regra_de_pagamento({'entregas': {'pagamento': {'base': '10', 'por_km': '1.5', 'km_incluidos': '2'}}})
    assert estimativa_ao_entregador(None, 4, regra) == Decimal('13.00')


def test_regra_sem_configuracao_e_a_padrao():
    assert regra_de_pagamento({}) == PAGAMENTO_PADRAO and regra_de_pagamento(None) == PAGAMENTO_PADRAO
