from unittest.mock import Mock

import pytest
import requests
from django.core.cache import cache

from apps.entregas.services.montagem import Ponto, haversine_m
from apps.entregas.services.tracado import tracar
from apps.stores.services.geo import google_provider
from apps.stores.services.geo.google_provider import GoogleMapsProvider

O = Ponto(-10.1852, -48.3036)
PERTO, MEIO, LONGE = Ponto(-10.19, -48.30), Ponto(-10.20, -48.30), Ponto(-10.25, -48.30)


@pytest.fixture(autouse=True)
def sem_google(monkeypatch):
    """Aqui o método real do provider é testado: a trava fica no `requests.get`."""
    def proibido(*a, **k):
        raise AssertionError('chamada real ao Google num teste')
    monkeypatch.setattr(google_provider.requests, 'get', proibido)
    cache.clear()
    yield
    cache.clear()


class _GoogleFalso:
    def __init__(self):
        self.chamadas, self.resposta_fixa, self.ultima = 0, False, None

    def responde(self, valor):
        self.resposta_fixa = valor

    def __call__(self, provider, origin, stops, *, optimize):
        self.chamadas += 1
        self.ultima = {'origin': origin, 'stops': stops, 'optimize': optimize}
        if self.resposta_fixa is not False:
            return self.resposta_fixa
        n = len(stops)
        return {'ordem': list(range(n)), 'trechos': [{'distancia_m': 1000, 'duracao_s': 120}] * n,
                'polyline': 'xyz', 'distancia_m': 1000 * n, 'duracao_s': 120 * n}


@pytest.fixture
def google_falso(monkeypatch):
    falso = _GoogleFalso()
    monkeypatch.setattr(GoogleMapsProvider, 'route_with_stops', lambda self, *a, **k: falso(self, *a, **k))
    return falso


def _resposta(dados):
    r = Mock()
    r.json.return_value = dados
    r.raise_for_status.return_value = None
    return r


def _leg(m, s):
    return {'distance': {'value': m}, 'duration': {'value': s}}


def test_provider_manda_waypoints_otimizados_e_devolve_a_ordem(monkeypatch):
    chamado = {}

    def falso_get(url, params, timeout):
        chamado.update(params)
        return _resposta({'status': 'OK', 'routes': [{
            'waypoint_order': [1, 0], 'overview_polyline': {'points': 'abc'},
            'legs': [_leg(1000, 120), _leg(800, 100), _leg(500, 60)],
        }]})
    monkeypatch.setattr(google_provider.requests, 'get', falso_get)
    r = GoogleMapsProvider(api_key='k').route_with_stops((0, 0), [(1, 1), (2, 2), (3, 3)], optimize=True)
    assert chamado['waypoints'] == 'optimize:true|1,1|2,2' and chamado['destination'] == '3,3'
    assert r['ordem'] == [1, 0, 2] and r['distancia_m'] == 2300 and r['duracao_s'] == 280 and r['polyline'] == 'abc'
    assert r['trechos'][0] == {'distancia_m': 1000, 'duracao_s': 120}


def test_provider_sem_otimizar_mantem_a_ordem(monkeypatch):
    chamado = {}

    def falso_get(url, params, timeout):
        chamado.update(params)
        return _resposta({'status': 'OK', 'routes': [{'overview_polyline': {'points': 'p'},
                                                     'legs': [_leg(10, 1), _leg(20, 2)]}]})
    monkeypatch.setattr(google_provider.requests, 'get', falso_get)
    r = GoogleMapsProvider(api_key='k').route_with_stops((0, 0), [(1, 1), (2, 2)], optimize=False)
    assert chamado['waypoints'] == '1,1' and r['ordem'] == [0, 1]


def test_provider_com_erro_de_rede_devolve_none(monkeypatch):
    monkeypatch.setattr(google_provider.requests, 'get', Mock(side_effect=requests.ConnectionError))
    assert GoogleMapsProvider(api_key='k').route_with_stops((0, 0), [(1, 1)], optimize=False) is None


def test_provider_com_status_ruim_devolve_none(monkeypatch):
    monkeypatch.setattr(google_provider.requests, 'get', lambda *a, **k: _resposta({'status': 'ZERO_RESULTS', 'routes': []}))
    assert GoogleMapsProvider(api_key='k').route_with_stops((0, 0), [(1, 1)], optimize=False) is None


def test_tracar_mapeia_a_ordem_quando_o_mais_longe_nao_e_o_ultimo(google_falso):
    t = tracar(O, [LONGE, PERTO, MEIO], otimizar=True)
    assert google_falso.ultima['stops'][-1] == (LONGE.lat, LONGE.lng) and google_falso.ultima['optimize'] is True
    assert t.ordem[-1] == 0 and sorted(t.ordem) == [0, 1, 2] and t.aproximado is False
    assert (t.polyline, t.distancia_m, t.duracoes_s) == ('xyz', 3000, [120, 120, 120])


def test_mesmas_paradas_nao_chamam_o_google_de_novo(google_falso):
    tracar(O, [PERTO, MEIO], otimizar=True)
    tracar(O, [PERTO, MEIO], otimizar=True)
    assert google_falso.chamadas == 1


def test_enviar_na_ordem_recomendada_usa_o_cache(google_falso):
    pontos = [PERTO, MEIO, LONGE]
    t = tracar(O, pontos, otimizar=True)
    t2 = tracar(O, [pontos[i] for i in t.ordem], otimizar=False)
    assert google_falso.chamadas == 1 and t2.ordem == [0, 1, 2] and t2.polyline == 'xyz'


def test_google_fora_usa_plano_b(google_falso):
    google_falso.responde(None)
    t = tracar(O, [LONGE, PERTO], otimizar=True)
    assert t.aproximado and t.polyline == '' and t.ordem == [1, 0]
    assert t.distancia_m == pytest.approx((haversine_m(O, PERTO) + haversine_m(PERTO, LONGE)) * 1.3, rel=0.01)


def test_plano_b_nao_fica_no_cache(google_falso):
    google_falso.responde(None)
    tracar(O, [PERTO], otimizar=False)
    google_falso.responde(False)
    assert tracar(O, [PERTO], otimizar=False).aproximado is False and google_falso.chamadas == 2


def test_mais_de_25_paradas_nem_tenta_o_google(google_falso):
    t = tracar(O, [Ponto(-10.2 + i * 0.001, -48.3) for i in range(26)], otimizar=True)
    assert t.aproximado and google_falso.chamadas == 0


def test_sem_paradas(google_falso):
    t = tracar(O, [], otimizar=True)
    assert (t.ordem, t.distancia_m, t.aproximado, google_falso.chamadas) == ([], 0, False, 0)


def test_conta_as_chamadas_do_dia(google_falso):
    from django.utils import timezone
    tracar(O, [PERTO], otimizar=False)
    tracar(O, [MEIO], otimizar=False)
    assert cache.get(f'entregas:directions:{timezone.localdate().isoformat()}') == 2
