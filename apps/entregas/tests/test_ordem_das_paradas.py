"""O entregador (ou a loja) muda a ordem do que falta entregar — e vale na hora.

11/12: o cliente da Master Técnica pediu para ser o primeiro. O Guilhermy só
conseguia escolher outra parada no próprio celular: o servidor seguia com a
ordem antiga, então mapa do painel, previsões e "N entregas antes da sua" do
cliente ficavam errados, e depois de cada "Entreguei" o app voltava à ordem
antiga. A ordem nova precisa ser gravada.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.entregas.models import Rota
from apps.entregas.services import fluxo
from apps.entregas.services.acesso import entrar_com_codigo, gerar_codigo_app
from apps.entregas.services.andamento import iniciar_rota, marcar_entregue
from apps.entregas.services.cliente import entrega_para_cliente
from apps.entregas.services.fluxo import RotaInvalida, enviar_rota, reordenar_paradas
from apps.entregas.tests.util import _pedido

pytestmark = pytest.mark.django_db


def _ids(rota):
    return [str(p.pk) for p in rota.paradas.order_by('ordem')]


def _clientes(rota):
    return [p.pedidos.get().customer_name for p in rota.paradas.order_by('ordem')]


@pytest.fixture
def tres(ce, felipe):
    a, b, c = (_pedido(ce, status='ready', customer_name=n) for n in ('Polliana', 'Master Técnica', 'Danielly'))
    return enviar_rota(ce, felipe, [[a], [b], [c]])


def test_rota_enviada_muda_de_ordem(tres):
    p1, p2, p3 = _ids(tres)
    rota = reordenar_paradas(tres, [p2, p1, p3])
    assert _clientes(rota) == ['Master Técnica', 'Polliana', 'Danielly']
    assert [p.ordem for p in rota.paradas.order_by('ordem')] == [1, 2, 3]


def test_na_rua_o_que_ja_foi_entregue_fica_na_frente(tres):
    iniciar_rota(tres)
    p1, p2, p3 = tres.paradas.order_by('ordem')
    marcar_entregue(p2)
    rota = reordenar_paradas(tres, [str(p3.pk), str(p1.pk)])
    assert _clientes(rota) == ['Master Técnica', 'Danielly', 'Polliana']
    assert rota.paradas.order_by('ordem').first().status == 'entregue'


def test_cliente_ve_quantas_faltam_na_ordem_nova(tres):
    iniciar_rota(tres)
    p1, p2, p3 = tres.paradas.order_by('ordem')
    danielly = p3.pedidos.get()
    assert entrega_para_cliente(danielly)['paradas_antes'] == 2
    reordenar_paradas(tres, [str(p3.pk), str(p1.pk), str(p2.pk)])
    assert entrega_para_cliente(danielly)['paradas_antes'] == 0


def test_lista_que_nao_bate_com_o_que_falta_e_recusada(tres):
    p1, p2, p3 = _ids(tres)
    for errada in ([p1, p2], [p1, p2, p3, p3], [p1, p2, p2], []):
        with pytest.raises(RotaInvalida, match='A rota mudou'):
            reordenar_paradas(tres, errada)
    assert _ids(tres) == [p1, p2, p3]


def test_rota_concluida_nao_muda(tres):
    iniciar_rota(tres)
    for p in tres.paradas.all():
        marcar_entregue(p)
    with pytest.raises(RotaInvalida, match='já terminou'):
        reordenar_paradas(tres, [])


def test_previsao_acompanha_a_ordem_nova(tres):
    p1, p2, p3 = _ids(tres)
    rota = reordenar_paradas(tres, [p3, p1, p2])
    etas = [p.eta for p in rota.paradas.order_by('ordem')]
    assert all(etas) and etas == sorted(etas)


def test_na_rua_a_previsao_parte_de_onde_o_entregador_esta(tres, monkeypatch):
    iniciar_rota(tres)
    tres.refresh_from_db()
    tres.pos_lat, tres.pos_lng, tres.pos_em = Decimal('-10.250000'), Decimal('-48.320000'), timezone.now()
    tres.save()
    origens = []
    original = fluxo.tracar

    def espiao(origem, pontos, **kw):
        origens.append(origem)
        return original(origem, pontos, **kw)

    monkeypatch.setattr(fluxo, 'tracar', espiao)
    p1, p2, p3 = _ids(tres)
    reordenar_paradas(tres, [p2, p3, p1])
    assert (round(origens[-1].lat, 4), round(origens[-1].lng, 4)) == (-10.25, -48.32)


def test_posicao_velha_nao_serve_de_partida(tres, monkeypatch):
    iniciar_rota(tres)
    tres.refresh_from_db()
    tres.pos_lat, tres.pos_lng = Decimal('-10.250000'), Decimal('-48.320000')
    tres.pos_em = timezone.now() - timedelta(minutes=30)
    tres.save()
    origens = []
    original = fluxo.tracar
    monkeypatch.setattr(fluxo, 'tracar', lambda o, p, **kw: (origens.append(o), original(o, p, **kw))[1])
    p1, p2, p3 = _ids(tres)
    reordenar_paradas(tres, [p2, p3, p1])
    assert round(origens[-1].lat, 4) != -10.25


# ── API ─────────────────────────────────────────────────────────────────────

def _app_de(entregador):
    codigo, _ = gerar_codigo_app(entregador)
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f'Entregador {entrar_com_codigo(codigo)[1]}')
    return c


def test_app_muda_a_ordem_e_recebe_a_rota_nova(tres, felipe):
    iniciar_rota(tres)
    p1, p2, p3 = _ids(tres)
    r = _app_de(felipe).post(f'/api/v1/entregador/rotas/{tres.pk}/ordem/', {'paradas': [p2, p1, p3]}, format='json')
    assert r.status_code == 200
    assert [p['id'] for p in r.data['rota']['paradas']] == [p2, p1, p3]


def test_app_de_outro_entregador_nao_mexe(tres, guilhermy):
    p1, p2, p3 = _ids(tres)
    r = _app_de(guilhermy).post(f'/api/v1/entregador/rotas/{tres.pk}/ordem/', {'paradas': [p2, p1, p3]},
                                format='json')
    assert r.status_code == 404


def test_app_lista_velha_e_400_com_a_frase(tres, felipe):
    p1, p2, _ = _ids(tres)
    r = _app_de(felipe).post(f'/api/v1/entregador/rotas/{tres.pk}/ordem/', {'paradas': [p2, p1]}, format='json')
    assert r.status_code == 400 and 'A rota mudou' in r.data['detail']


def test_painel_muda_a_ordem_de_rota_na_rua(ce, tres):
    iniciar_rota(tres)
    cli = APIClient()
    cli.force_authenticate(ce.owner)
    p1, p2, p3 = _ids(tres)
    r = cli.post(f'/api/v1/stores/{ce.slug}/entregas/rotas/{tres.pk}/ordem/', {'paradas': [p3, p2, p1]},
                 format='json')
    assert r.status_code == 200 and [p['id'] for p in r.data['paradas']] == [p3, p2, p1]
    assert Rota.objects.get(pk=tres.pk).status == 'em_andamento'
