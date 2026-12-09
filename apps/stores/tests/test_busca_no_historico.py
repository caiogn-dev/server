"""Busca do Histórico de pedidos (09/12): o dono digitou "marinete" e "raylane" e não veio nada.

O nome gravado era "Marinette" (dois T) e a Raylane só tinha o nome no WhatsApp.
A busca precisa achar o cliente como o lojista o escreve, não letra por letra.
"""
from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from apps.conversations.models import Conversation
from apps.stores.models import StoreOrder
from apps.stores.tests.factories import make_store
from apps.whatsapp.models import WhatsAppAccount

pytestmark = pytest.mark.django_db

_n = [0]


def _pedido(loja, nome, telefone='', numero=None):
    _n[0] += 1
    return StoreOrder.objects.create(
        store=loja, order_number=numero or f'BH-{_n[0]:06d}', customer_name=nome, customer_phone=telefone,
        total=Decimal('40.00'), subtotal=Decimal('40.00'), status='delivered', payment_status='pending',
        delivery_method='delivery', payment_method='cash',
    )


@pytest.fixture
def loja():
    return make_store(name='Cê', slug='ce-busca')


@pytest.fixture
def cli(loja):
    c = APIClient()
    c.force_authenticate(loja.owner)
    return c


def _busca(cli, loja, termo):
    r = cli.get('/api/v1/stores/orders/', {'store': loja.slug, 'search': termo})
    assert r.status_code == 200
    return sorted(p['customer_name'] for p in r.data['results'])


def test_letra_dobrada_nao_impede(cli, loja):
    _pedido(loja, 'Marinette Gustava')
    _pedido(loja, 'Rayanne Castro')
    assert _busca(cli, loja, 'marinete') == ['Marinette Gustava']
    assert _busca(cli, loja, 'rayane') == ['Rayanne Castro']


def test_acento_nao_impede_nos_dois_sentidos(cli, loja):
    _pedido(loja, 'Marinês Barboza')
    _pedido(loja, 'Joao Pedro')
    assert _busca(cli, loja, 'marines') == ['Marinês Barboza']
    assert _busca(cli, loja, 'JOÃO') == ['Joao Pedro']


def test_nome_e_sobrenome_com_nome_do_meio(cli, loja):
    _pedido(loja, 'Maria das Graças Silva')
    _pedido(loja, 'Maria Oliveira')
    assert _busca(cli, loja, 'maria silva') == ['Maria das Graças Silva']


def test_nome_que_so_esta_no_whatsapp(cli, loja):
    conta = WhatsAppAccount.objects.create(name='Cê', phone_number_id='PHBUSCA', waba_id='WABUSCA')
    loja.whatsapp_account = conta
    loja.save(update_fields=['whatsapp_account'])
    Conversation.objects.create(account=conta, phone_number='5563981223255', contact_name='Raylane 🌸')
    _pedido(loja, 'Ray', telefone='+55 (63) 98122-3255')
    _pedido(loja, 'Outra Pessoa', telefone='63999990000')
    assert _busca(cli, loja, 'raylane') == ['Ray']


def test_nome_do_whatsapp_de_outra_loja_nao_vale(cli, loja):
    alheia = WhatsAppAccount.objects.create(name='Vizinha', phone_number_id='PHVIZ', waba_id='WAVIZ')
    Conversation.objects.create(account=alheia, phone_number='5563981223255', contact_name='Raylane')
    _pedido(loja, 'Ray', telefone='63981223255')
    assert _busca(cli, loja, 'raylane') == []


def test_telefone_digitado_sem_mascara(cli, loja):
    _pedido(loja, 'Fulana', telefone='+55 (63) 98122-3255')
    assert _busca(cli, loja, '98122 3255') == ['Fulana']


def test_numero_do_pedido_continua(cli, loja):
    _pedido(loja, 'Fulana', numero='CE-2611181241')
    _pedido(loja, 'Beltrana')
    assert _busca(cli, loja, '2611181241') == ['Fulana']


def test_resumo_usa_a_mesma_busca(cli, loja):
    _pedido(loja, 'Marinette Gustava')
    _pedido(loja, 'Outra')
    r = cli.get('/api/v1/stores/orders/resumo/', {'store': loja.slug, 'search': 'marinete'})
    assert r.status_code == 200 and r.data['pedidos'] == 1
