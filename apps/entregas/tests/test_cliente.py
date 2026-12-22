import pytest
from django.utils import timezone

from apps.entregas.services.andamento import iniciar_rota, marcar_entregue, marcar_nao_entregue, registrar_posicao
from apps.entregas.services.cliente import entrega_para_cliente
from apps.entregas.services.fluxo import cancelar_rota, enviar_rota
from apps.entregas.tests.util import _pedido
from apps.stores.models import Entregador

pytestmark = pytest.mark.django_db

_VAZIO = {'paradas_antes': None, 'posicao': None, 'posicao_em': None}


@pytest.fixture
def felipe_souza(ce):
    return Entregador.objects.create(store=ce, nome='Felipe Souza', telefone='63966660000', no_turno=True)


@pytest.fixture
def rota_na_rua_de_tres(ce, felipe_souza):
    pedidos = [_pedido(ce, status='ready') for _ in range(3)]
    rota = enviar_rota(ce, felipe_souza, [[p] for p in pedidos])
    iniciar_rota(rota)
    rota.refresh_from_db()
    registrar_posicao(rota, lat=-10.19, lng=-48.31, precisao_m=8, em=timezone.now())
    rota.refresh_from_db()
    return rota, pedidos


def test_sem_rota_e_none(ce):
    assert entrega_para_cliente(_pedido(ce)) is None


def test_rota_enviada_aguarda_saida(ce, felipe_souza):
    p = _pedido(ce, status='ready')
    enviar_rota(ce, felipe_souza, [[p]])
    assert entrega_para_cliente(p) == {'status': 'aguardando_saida', 'entregador_nome': 'Felipe', **_VAZIO}


def test_rota_cancelada_some(ce, felipe_souza):
    p = _pedido(ce, status='ready')
    cancelar_rota(enviar_rota(ce, felipe_souza, [[p]]))
    assert entrega_para_cliente(p) is None


def test_antes_da_vez_nao_ve_o_mapa(rota_na_rua_de_tres):
    _, (_, _, p3) = rota_na_rua_de_tres
    assert entrega_para_cliente(p3) == {'status': 'a_caminho', 'entregador_nome': 'Felipe', 'paradas_antes': 2,
                                        'posicao': None, 'posicao_em': None}


def test_na_vez_ve_o_entregador(rota_na_rua_de_tres):
    rota, (p1, p2, p3) = rota_na_rua_de_tres
    marcar_entregue(p1.paradas_de_entrega.get())
    marcar_nao_entregue(p2.paradas_de_entrega.get(), 'Fechado')
    rota.refresh_from_db()
    e = entrega_para_cliente(p3)
    assert e['paradas_antes'] == 0 and e['posicao'] == {'lat': float(rota.pos_lat), 'lng': float(rota.pos_lng)}
    assert e['posicao_em'] == rota.pos_em.isoformat()
    parada = p3.paradas_de_entrega.get()
    assert e['destino'] == {'lat': float(parada.lat), 'lng': float(parada.lng)}


def test_coordenada_da_casa_so_na_vez_do_cliente(client, rota_na_rua_de_tres):
    """O link do pedido circula: o pino da casa só sai quando o mapa aparece (T12, 22/12).

    Só em `entrega.destino`. A cópia em `delivery_address.lat/lng` servia ao web
    antigo e saiu às 15h27 de 22/12, depois de vencer o cache de 4h do HTML: o
    web lê `entrega.destino` primeiro e os apps não leem coordenada do pedido.
    """
    rota, (p1, p2, p3) = rota_na_rua_de_tres
    antes = client.get(f'/api/v1/stores/orders/by-token/{p3.access_token}/').json()
    assert 'destino' not in antes['entrega']
    assert 'lat' not in antes['delivery_address'] and 'zip_code' not in antes['delivery_address']

    marcar_entregue(p1.paradas_de_entrega.get())
    marcar_entregue(p2.paradas_de_entrega.get())
    na_vez = client.get(f'/api/v1/stores/orders/by-token/{p3.access_token}/').json()
    destino = na_vez['entrega']['destino']
    assert destino == {'lat': float(p3.delivery_lat), 'lng': float(p3.delivery_lng)}
    assert 'lat' not in na_vez['delivery_address'] and 'lng' not in na_vez['delivery_address']
    assert 'zip_code' not in na_vez['delivery_address']


def test_na_vez_sem_posicao_ainda(ce, felipe_souza):
    p = _pedido(ce, status='ready')
    iniciar_rota(enviar_rota(ce, felipe_souza, [[p]]))
    assert entrega_para_cliente(p) == {'status': 'a_caminho', 'entregador_nome': 'Felipe', 'paradas_antes': 0,
                                       'posicao': None, 'posicao_em': None}


def test_cliente_da_parada_1_nao_ve_depois_de_entregue(rota_na_rua_de_tres):
    _, (p1, _, _) = rota_na_rua_de_tres
    marcar_entregue(p1.paradas_de_entrega.get())
    assert entrega_para_cliente(p1) == {'status': 'entregue', 'entregador_nome': 'Felipe', **_VAZIO}


def test_nao_entregue(rota_na_rua_de_tres):
    _, (_, p2, _) = rota_na_rua_de_tres
    marcar_nao_entregue(p2.paradas_de_entrega.get(), 'Fechado')
    assert entrega_para_cliente(p2)['status'] == 'nao_entregue'


def test_voltou_e_saiu_de_novo_vale_a_rota_nova(ce, felipe_souza, guilhermy):
    p = _pedido(ce, status='ready')
    primeira = enviar_rota(ce, felipe_souza, [[p]])
    iniciar_rota(primeira)
    marcar_nao_entregue(primeira.paradas.get(), 'Fechado')
    enviar_rota(ce, guilhermy, [[p]])
    assert entrega_para_cliente(p) == {'status': 'aguardando_saida', 'entregador_nome': 'Guilhermy', **_VAZIO}


def test_pagina_do_pedido_traz_entrega(client, ce, felipe_souza):
    p = _pedido(ce)
    r = client.get(f'/api/v1/stores/orders/by-token/{p.access_token}/')
    assert r.status_code == 200 and r.json()['entrega'] is None
    q = _pedido(ce, status='ready')
    enviar_rota(ce, felipe_souza, [[q]])
    assert client.get(f'/api/v1/stores/orders/by-token/{q.access_token}/').json()['entrega']['status'] == (
        'aguardando_saida')
