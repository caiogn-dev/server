"""Geometria do traçado: decodificar o polyline do Google e medir quão longe o entregador está dele."""
import math

from apps.entregas.services.geometria import decodificar_polyline, distancia_ao_tracado_m
from apps.entregas.services.montagem import Ponto

# Exemplo oficial da documentação do Google (Encoded Polyline Algorithm Format).
EXEMPLO = '_p~iF~ps|U_ulLnnqC_mqNvxq`@'


def test_decodifica_o_exemplo_do_google():
    pontos = decodificar_polyline(EXEMPLO)
    esperado = [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]
    assert len(pontos) == 3
    for p, (lat, lng) in zip(pontos, esperado):
        assert math.isclose(p.lat, lat, abs_tol=1e-5) and math.isclose(p.lng, lng, abs_tol=1e-5)


def test_polyline_vazio_nao_tem_pontos():
    assert decodificar_polyline('') == []


# Um trecho reto em Palmas, de oeste para leste, ~1,1 km.
A = Ponto(-10.1850, -48.3100)
B = Ponto(-10.1850, -48.3000)
METROS_POR_GRAU_LAT = 111_320


def test_ponto_sobre_o_trecho_fica_a_menos_de_1_m():
    assert distancia_ao_tracado_m(Ponto(-10.1850, -48.3050), [A, B]) < 1


def test_ponto_a_200_m_do_trecho_mede_200_m():
    ao_lado = Ponto(-10.1850 + 200 / METROS_POR_GRAU_LAT, -48.3050)
    assert abs(distancia_ao_tracado_m(ao_lado, [A, B]) - 200) <= 5


def test_depois_do_fim_mede_ate_a_ponta():
    alem = Ponto(-10.1850, -48.3000 + 300 / (METROS_POR_GRAU_LAT * math.cos(math.radians(10.185))))
    assert abs(distancia_ao_tracado_m(alem, [A, B]) - 300) <= 5


def test_pega_o_trecho_mais_perto():
    C = Ponto(-10.1950, -48.3000)  # vira para o sul em B
    perto_do_segundo = Ponto(-10.1900, -48.3000 + 50 / (METROS_POR_GRAU_LAT * math.cos(math.radians(10.19))))
    assert abs(distancia_ao_tracado_m(perto_do_segundo, [A, B, C]) - 50) <= 3


def test_um_ponto_so_mede_ate_ele():
    longe = Ponto(-10.1850 + 100 / METROS_POR_GRAU_LAT, -48.3100)
    assert abs(distancia_ao_tracado_m(longe, [A]) - 100) <= 3


def test_sem_tracado_nao_mede():
    assert distancia_ao_tracado_m(A, []) is None
