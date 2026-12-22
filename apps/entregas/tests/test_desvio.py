"""Rota dinâmica, fase sombra (plano 21/12, `04-rota-dinamica.md` S3 + S5).

O traçado é calculado na saída. Se o entregador desvia, a linha e o horário de
chegada ficam velhos. Antes de recalcular de verdade (Google, custo), o servidor
só DETECTA e escreve no log `[desvio] …`, para calibrar os 100 m / 2 pings com
dado real. Detectar é só matemática: nenhum teste aqui chama o Google.
"""
import logging
import math
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from apps.entregas.models import Parada, Rota
from apps.entregas.services import desvio
from apps.entregas.services.acesso import entrar_com_codigo, gerar_codigo_app
from apps.entregas.services.andamento import iniciar_rota, marcar_entregue, marcar_nao_entregue, registrar_posicao
from apps.entregas.services.fluxo import enviar_rota
from apps.entregas.tests.util import _pedido

pytestmark = pytest.mark.django_db

M_POR_GRAU = 111_320
# Traçado reto de oeste para leste pela latitude -10.1850, ~1,1 km.
LAT = -10.1850
OESTE, LESTE = -48.3100, -48.3000


def _codificar(pontos):
    """Encoded Polyline do Google, só para montar o traçado do teste."""
    def um(v):
        v = ~(v << 1) if v < 0 else v << 1
        saida = ''
        while v >= 0x20:
            saida += chr((0x20 | (v & 0x1F)) + 63)
            v >>= 5
        return saida + chr(v + 63)
    texto, antes = '', (0, 0)
    for lat, lng in pontos:
        agora = (round(lat * 1e5), round(lng * 1e5))
        texto += um(agora[0] - antes[0]) + um(agora[1] - antes[1])
        antes = agora
    return texto


@pytest.fixture
def rota(ce, felipe):
    r = enviar_rota(ce, felipe, [[_pedido(ce, status='ready')], [_pedido(ce, status='ready')]])
    iniciar_rota(r)
    Rota.objects.filter(pk=r.pk).update(polyline=_codificar([(LAT, OESTE), (LAT, LESTE)]), aproximado=False)
    r.refresh_from_db()
    return r


def _sombra(loja):
    loja.metadata = {**(loja.metadata or {}), 'entregas': {'recalculo': 'sombra'}}
    loja.save(update_fields=['metadata'])


_relogio = [timezone.now() - timedelta(minutes=30)]


def _ping(rota, metros_fora=0, precisao=8, lng=-48.3050):
    _relogio[0] += timedelta(seconds=15)
    assert registrar_posicao(rota, lat=LAT + metros_fora / M_POR_GRAU, lng=lng, precisao_m=precisao,
                             em=_relogio[0], agora=_relogio[0])
    return desvio.checar(rota, agora=_relogio[0])


# ── S3: detecção ─────────────────────────────────────────────────────────────

def test_um_ping_fora_nao_dispara_e_dois_seguidos_disparam(rota):
    assert _ping(rota, 200) is None
    gatilho = _ping(rota, 200)
    assert gatilho.motivo == 'desvio' and abs(gatilho.distancia_m - 200) <= 5


def test_ping_de_volta_no_tracado_zera_a_conta(rota):
    assert _ping(rota, 200) is None
    assert _ping(rota, 10) is None
    assert _ping(rota, 200) is None


def test_gps_impreciso_nao_conta_nem_a_favor_nem_contra(rota):
    assert _ping(rota, 200) is None
    assert _ping(rota, 10, precisao=80) is None  # não zera
    assert _ping(rota, 200, precisao=80) is None  # não soma
    assert _ping(rota, 200).motivo == 'desvio'


def test_gps_sem_precisao_nao_conta(rota):
    assert _ping(rota, 200, precisao=None) is None
    assert _ping(rota, 200, precisao=None) is None


def test_curva_cortada_pelo_polyline_simplificado_nao_e_desvio(rota):
    assert _ping(rota, 60) is None
    assert _ping(rota, 60) is None


def test_rota_sem_tracado_nunca_da_desvio(rota):
    Rota.objects.filter(pk=rota.pk).update(polyline='', aproximado=True)
    rota.refresh_from_db()
    assert _ping(rota, 500) is None
    assert _ping(rota, 500) is None


def _proxima_com_eta(rota, eta, metros_ao_norte):
    proxima = rota.paradas.filter(status=Parada.Status.PENDENTE).order_by('ordem').first()
    Parada.objects.filter(pk=proxima.pk).update(lat=LAT + metros_ao_norte / M_POR_GRAU, lng=-48.3050, eta=eta)


def test_eta_vencido_longe_da_proxima_avisa_uma_vez(rota):
    Rota.objects.filter(pk=rota.pk).update(polyline='', aproximado=True)
    rota.refresh_from_db()
    _proxima_com_eta(rota, _relogio[0] - timedelta(minutes=3), 500)
    gatilho = _ping(rota, 0)
    assert gatilho.motivo == 'eta_vencido' and abs(gatilho.distancia_m - 500) <= 5
    assert _ping(rota, 0) is None


def test_eta_vencido_mas_perto_nao_avisa(rota):
    _proxima_com_eta(rota, _relogio[0] - timedelta(minutes=3), 200)
    assert _ping(rota, 0) is None


def test_eta_dentro_da_folga_de_2_min_nao_avisa(rota):
    _proxima_com_eta(rota, _relogio[0] + timedelta(seconds=15) - timedelta(seconds=60), 500)
    assert _ping(rota, 0) is None


# ── S5 (sombra): só registra no log; desligado não faz nada ──────────────────

def _app_de(entregador):
    c = APIClient()
    codigo, _ = gerar_codigo_app(entregador)
    c.credentials(HTTP_AUTHORIZATION=f'Entregador {entrar_com_codigo(codigo)[1]}')
    return c


def _posicao(cli, metros_fora):
    _relogio[0] += timedelta(seconds=15)
    return cli.post('/api/v1/entregador/posicao/', {
        'lat': LAT + metros_fora / M_POR_GRAU, 'lng': -48.3050, 'precisao_m': 8, 'em': _relogio[0].isoformat(),
    }, format='json')


def _linhas(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith('[desvio]')]


def test_em_sombra_dois_pings_fora_viram_uma_linha_no_log(rota, ce, caplog):
    _sombra(ce)
    cli = _app_de(rota.entregador)
    with caplog.at_level(logging.INFO, logger='apps.entregas.services.desvio'):
        assert _posicao(cli, 200).status_code == 204
        assert _posicao(cli, 200).status_code == 204
    linhas = _linhas(caplog)
    assert len(linhas) == 1, linhas
    assert f'rota {rota.pk}' in linhas[0] and 'motivo=desvio' in linhas[0] and 'prec=8m' in linhas[0]


def test_desligado_nao_mede_nada(rota, ce, caplog):
    cli = _app_de(rota.entregador)
    with caplog.at_level(logging.INFO, logger='apps.entregas.services.desvio'):
        _posicao(cli, 200)
        _posicao(cli, 200)
    assert _linhas(caplog) == []
    assert cache.get(f'entregas:desvio:{rota.pk}') is None


def test_gps_segue_204_se_a_deteccao_explodir(rota, ce, monkeypatch):
    _sombra(ce)
    monkeypatch.setattr(desvio, 'checar', lambda *a, **k: 1 / 0)
    assert _posicao(_app_de(rota.entregador), 200).status_code == 204


def test_em_sombra_parada_resolvida_com_pendentes_registra(rota, ce, caplog, django_capture_on_commit_callbacks):
    _sombra(ce)
    primeira, segunda = rota.paradas.order_by('ordem')
    with caplog.at_level(logging.INFO, logger='apps.entregas.services.desvio'):
        with django_capture_on_commit_callbacks(execute=True):
            marcar_entregue(primeira)
        assert any('motivo=parada_resolvida' in linha for linha in _linhas(caplog))
        caplog.clear()
        with django_capture_on_commit_callbacks(execute=True):
            marcar_nao_entregue(segunda, 'Fechado')
    assert _linhas(caplog) == []  # a última: não sobra nada para recalcular


def test_ida_e_volta_do_teste_de_geometria_bate():
    pontos = [(LAT, OESTE), (LAT + 0.001, LESTE)]
    from apps.entregas.services.geometria import decodificar_polyline
    de_volta = decodificar_polyline(_codificar(pontos))
    assert all(math.isclose(p.lat, a, abs_tol=1e-5) and math.isclose(p.lng, b, abs_tol=1e-5)
               for p, (a, b) in zip(de_volta, pontos))


def test_baixa_da_entrega_nao_cai_se_a_deteccao_explodir(rota, ce, monkeypatch):
    _sombra(ce)
    monkeypatch.setattr(desvio, 'parada_resolvida', lambda *a, **k: 1 / 0)
    primeira = rota.paradas.order_by('ordem').first()
    marcar_entregue(primeira)
    primeira.refresh_from_db()
    assert primeira.status == Parada.Status.ENTREGUE
