"""Página pública do pedido mostra só o que o cliente precisa (plano 21/12, T12 e T13).

O link do pedido (`/orders/by-token/<token>/`) não expira e circula: o cliente
encaminha, tira print, manda para quem vai receber. Até 22/12 ele devolvia o
pino da casa (lat/lng em 619 pedidos de 30 dias), CEP, link do Maps, a cotação
com coordenadas e o código PIX mesmo depois de pago.

Agora:
- endereço só em texto (rua, número, complemento, bairro, cidade/UF);
- a coordenada da casa só aparece na hora em que o mapa aparece (é a vez do
  cliente na rota), em `entrega.destino`;
- PIX só enquanto falta pagar;
- pedido encerrado há mais de 7 dias mostra só o resumo (itens, total, status)
  e a avaliação, sem endereço nem entrega.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.cache import cache
from django.utils import timezone

from apps.stores.models import StoreOrder
from apps.stores.tests.factories import make_store

pytestmark = pytest.mark.django_db

ENDERECO = {
    'street': 'Quadra 112 Sul, Rua SR 1', 'number': '4', 'complement': 'Casa 2',
    'neighborhood': 'Plano Diretor Sul', 'city': 'Palmas', 'state': 'TO',
    'zip_code': '77020170', 'lat': -10.1852, 'lng': -48.3036,
    'maps_url': 'https://maps.google.com/?q=-10.1852,-48.3036',
    'formatted': 'Quadra 112 Sul, Rua SR 1, 4 - Plano Diretor Sul, Palmas - TO, 77020-170',
    'reference': 'portão azul', 'coordinate_source': 'gps', 'coordinates_confirmed': True,
}
TEXTO = {'street', 'number', 'complement', 'neighborhood', 'city', 'state'}


@pytest.fixture(autouse=True)
def _sem_limite_de_consultas():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def loja(db):
    return make_store(name='Loja do Link', metadata={'google_review_url': 'https://g.page/r/x/review'})


_n = [0]


def _pedido(loja, **campos):
    _n[0] += 1
    dados = {
        'order_number': f'PUB-{_n[0]:05d}', 'customer_name': 'Marina', 'customer_phone': '63999990000',
        'subtotal': Decimal('45.00'), 'delivery_fee': Decimal('5.00'), 'total': Decimal('50.00'),
        'delivery_method': 'delivery', 'payment_method': 'pix', 'payment_status': 'pending',
        'status': 'confirmed', 'delivery_address': dict(ENDERECO), 'delivery_notes': 'tocar a campainha',
        'pix_code': '00020126PIXCOPIAECOLA', 'pix_qr_code': 'iVBORw0KGgo=',
        'metadata': {'delivery_quote': {
            'zone_name': 'Centro', 'fee': 5.0, 'estimated_minutes': 40, 'distance_km': 2.1,
            'lat': -10.1852, 'lng': -48.3036, 'address': 'Quadra 112 Sul, Rua SR 1, 4', 'coordinate_source': 'gps',
        }},
    }
    dados.update(campos)
    return StoreOrder.objects.create(store=loja, **dados)


def _pagina(client, pedido):
    r = client.get(f'/api/v1/stores/orders/by-token/{pedido.access_token}/')
    assert r.status_code == 200
    return r.json()


def _pagamento(client, pedido):
    r = client.get(f'/api/v1/stores/orders/{pedido.order_number}/payment-status/?token={pedido.access_token}')
    assert r.status_code == 200
    return r.json()


# ── T12: endereço só em texto ────────────────────────────────────────────────

def test_endereco_vai_so_em_texto(client, loja):
    endereco = _pagina(client, _pedido(loja))['delivery_address']
    assert set(endereco) == TEXTO
    assert endereco['street'] == 'Quadra 112 Sul, Rua SR 1' and endereco['complement'] == 'Casa 2'


def test_endereco_antigo_em_texto_continua_igual(client, loja):
    # O save() de hoje não grava texto (os 1.502 pedidos de 22/12 são objeto); é só defesa.
    pedido = _pedido(loja)
    StoreOrder.objects.filter(pk=pedido.pk).update(delivery_address='Rua 7, 120')
    assert _pagina(client, pedido)['delivery_address'] == 'Rua 7, 120'


def test_endereco_so_com_texto_livre_continua_legivel(client, loja):
    pedido = _pedido(loja, delivery_address={'raw_address': 'Rua 7, 120, Taquaralto', 'lat': -10.3, 'lng': -48.3})
    assert _pagina(client, pedido)['delivery_address'] == {'raw_address': 'Rua 7, 120, Taquaralto'}


def test_cotacao_do_frete_sai_sem_coordenada_nem_endereco(client, loja):
    cotacao = _pagina(client, _pedido(loja))['delivery_quote']
    assert cotacao.get('estimated_minutes') == 40
    for campo in ('lat', 'lng', 'address', 'coordinate_source', 'distance_km'):
        assert campo not in cotacao, campo


def test_consulta_de_pagamento_tambem_sai_sem_coordenada(client, loja):
    assert set(_pagamento(client, _pedido(loja))['delivery_address']) == TEXTO


# ── T12: PIX só enquanto falta pagar ─────────────────────────────────────────

def test_pix_aparece_enquanto_falta_pagar(client, loja):
    dados = _pagina(client, _pedido(loja))
    assert dados['pix_code'] == '00020126PIXCOPIAECOLA' and dados['pix_qr_code'] == 'iVBORw0KGgo='
    assert _pagamento(client, _pedido(loja))['pix_code'] == '00020126PIXCOPIAECOLA'


@pytest.mark.parametrize('pagamento', ['paid', 'refunded', 'partially_refunded', 'cancelled'])
def test_pix_some_depois_de_pago_ou_desfeito(client, loja, pagamento):
    pedido = _pedido(loja, payment_status=pagamento)
    for dados in (_pagina(client, pedido), _pagamento(client, pedido)):
        assert 'pix_code' not in dados and 'pix_qr_code' not in dados, pagamento
        assert (dados.get('payment') or {}).get('qr_code') in (None, '')
    assert 'pix_recipient_name' not in _pagina(client, pedido)


def test_pix_some_do_pedido_cancelado(client, loja):
    pedido = _pedido(loja, status='cancelled', cancelled_at=timezone.now())
    assert 'pix_code' not in _pagina(client, pedido)


# ── T13: encerrado há mais de 7 dias = só resumo e avaliação ──────────────────

@pytest.mark.parametrize('campo', ['delivered_at', 'picked_up_at', 'cancelled_at'])
def test_encerrado_ha_mais_de_7_dias_mostra_so_o_resumo(client, loja, campo):
    status = {'delivered_at': 'delivered', 'picked_up_at': 'delivered', 'cancelled_at': 'cancelled'}[campo]
    pedido = _pedido(loja, status=status, payment_status='paid', **{campo: timezone.now() - timedelta(days=8)})
    dados = _pagina(client, pedido)

    assert dados['delivery_address'] is None
    assert dados['delivery_notes'] == '' and dados['customer_notes'] == ''
    assert dados['delivery_quote'] == {}
    assert dados['entrega'] is None
    assert dados['tracking_url'] in (None, '')
    # O que fica: o que foi pedido, quanto deu, o status e onde avaliar.
    assert dados['order_number'] == pedido.order_number and dados['total'] == 50.0
    assert dados['status'] == status
    assert dados['store']['google_review_url'] == 'https://g.page/r/x/review'
    assert 'items' in dados


def test_entregue_ha_6_dias_ainda_mostra_o_endereco(client, loja):
    pedido = _pedido(loja, status='delivered', payment_status='paid', delivered_at=timezone.now() - timedelta(days=6))
    dados = _pagina(client, pedido)
    assert set(dados['delivery_address']) == TEXTO
    assert dados['delivery_notes'] == 'tocar a campainha'


def test_encerrado_antigo_ainda_aceita_avaliacao(client, loja):
    pedido = _pedido(loja, status='delivered', payment_status='paid', delivered_at=timezone.now() - timedelta(days=8))
    r = client.post(f'/api/v1/stores/orders/by-token/{pedido.access_token}/review/', {'rating': 5},
                    content_type='application/json')
    assert r.status_code in (200, 201), r.content
