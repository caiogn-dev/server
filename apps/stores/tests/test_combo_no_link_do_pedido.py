"""O link do pedido mostra o que foi escolhido no combo (22/12).

A página do pedido mostrava só o nome do combo. O modal antigo de "Minha conta"
mostrava os pratos escolhidos, e ele sai: a página passa a ser o único detalhe
do pedido, então a composição tem de chegar por aqui. Vai só o que se lê
(grupo, prato, tamanho, quantidade), sem sku nem ids.
"""
from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from apps.stores.models import StoreOrder, StoreOrderComboItem, StoreOrderItem
from apps.stores.tests.factories import make_product, make_store

ESCOLHAS = [
    {'sku': 'CS-QUE', 'group_id': 'g1', 'group_name': 'Salada', 'product_id': 'p1',
     'product_name': 'Queridinha', 'variant_id': '', 'variant_name': '', 'quantity': 1},
    {'sku': 'CS-FRA', 'group_id': 'g2', 'group_name': 'Proteína', 'product_id': 'p2',
     'product_name': 'Filé de Frango', 'variant_id': 'v9', 'variant_name': 'Grande', 'quantity': 2},
]


def _pedido():
    loja = make_store()
    pedido = StoreOrder.objects.create(
        store=loja, customer_name='Ana', subtotal=Decimal('40'), delivery_fee=Decimal('0'),
        total=Decimal('40'))
    produto = make_product(loja)
    combo = StoreOrderItem.objects.create(
        order=pedido, product=None, product_name='Combo da semana',
        unit_price=Decimal('30'), quantity=1)
    StoreOrderComboItem.objects.create(
        order=pedido, order_item=combo, selected_variants_data=ESCOLHAS, quantity=1)
    StoreOrderItem.objects.create(
        order=pedido, product=produto, product_name=produto.name,
        unit_price=Decimal('10'), quantity=1)
    return pedido


def _itens(pedido):
    r = APIClient().get(f'/api/v1/stores/orders/by-token/{pedido.access_token}/')
    assert r.status_code == 200
    return {i['product_name']: i for i in r.json()['items']}


@pytest.mark.django_db
def test_combo_traz_os_pratos_escolhidos():
    itens = _itens(_pedido())
    assert itens['Combo da semana']['selected_variants_data'] == [
        {'group_name': 'Salada', 'product_name': 'Queridinha', 'variant_name': '', 'quantity': 1},
        {'group_name': 'Proteína', 'product_name': 'Filé de Frango', 'variant_name': 'Grande', 'quantity': 2},
    ]


@pytest.mark.django_db
def test_item_comum_nao_ganha_escolhas():
    pedido = _pedido()
    comum = [nome for nome in _itens(pedido) if nome != 'Combo da semana'][0]
    assert 'selected_variants_data' not in _itens(pedido)[comum]
