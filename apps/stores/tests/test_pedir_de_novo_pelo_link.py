"""Pedir de novo pelo link do pedido repete o tamanho (22/12).

O "Pedir de novo" da página do pedido (by-token, sem login) refaz a sacola com
os itens daqui. Produto com tamanho sem o id da variante é pulado no web, porque
o backend recusaria a linha. "Meus pedidos" (logado) já mandava `variant`; o
link do pedido não, então quem pedia pelo link perdia a salada grande.
"""
from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from apps.stores.models import StoreOrder, StoreOrderItem
from apps.stores.tests.factories import make_product, make_store, make_variant


def _pedido_com(loja, produto, variante=None):
    pedido = StoreOrder.objects.create(
        store=loja, customer_name='Ana', subtotal=Decimal('10'), delivery_fee=Decimal('0'),
        total=Decimal('10'))
    StoreOrderItem.objects.create(
        order=pedido, product=produto, variant=variante, product_name=produto.name,
        variant_name=variante.name if variante else '', unit_price=Decimal('10'), quantity=1)
    return pedido


def _itens(pedido):
    r = APIClient().get(f'/api/v1/stores/orders/by-token/{pedido.access_token}/')
    assert r.status_code == 200
    return r.json()['items']


@pytest.mark.django_db
def test_item_com_tamanho_traz_o_id_da_variante():
    loja = make_store()
    produto = make_product(loja)
    grande = make_variant(produto, name='Grande')
    [item] = _itens(_pedido_com(loja, produto, grande))
    assert item['variant'] == str(grande.id)
    assert item['variant_name'] == 'Grande'


@pytest.mark.django_db
def test_item_sem_tamanho_vem_sem_variante():
    loja = make_store()
    produto = make_product(loja)
    [item] = _itens(_pedido_com(loja, produto))
    assert item['variant'] is None
