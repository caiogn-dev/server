"""
Produto "disponível no cardápio até" + aviso personalizado (dono, 30/11).

Combos de Black Friday ficaram no cardápio depois da data porque ninguém
lembrou de tirar. `regras_de_venda.ate_dia` (último dia, inclusive) tira o
item do cardápio, do bot e do checkout sozinho; `regras_de_venda.aviso` é o
selo que a vitrine mostra ("Só até domingo!"), como o aviso da categoria.
"""
from datetime import datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.models import User
from apps.stores.models import Store, StoreCart, StoreCartItem, StoreCategory, StoreProduct
from apps.stores.services.checkout_service import CheckoutService
from apps.stores.services.regras_de_venda import (
    RegraInvalida, erros_do_carrinho, normalizar, vende_agora,
)

pytestmark = pytest.mark.django_db


def _quando(iso):
    return timezone.make_aware(datetime.fromisoformat(iso))


@pytest.fixture
def loja():
    dono = User.objects.create_user(username='dono-ate', email='dono-ate@example.com', password='x')
    return Store.objects.create(name='Ate', slug='ate', owner=dono, status=Store.StoreStatus.ACTIVE,
                                min_order_value=Decimal('0'))


def _produto(loja, nome, regras, categoria=None):
    return StoreProduct.objects.create(store=loja, name=nome, slug=nome.lower().replace(' ', '-'),
                                       price=Decimal('30'), status=StoreProduct.ProductStatus.ACTIVE,
                                       track_stock=False, regras_de_venda=regras, category=categoria)


class TestRegra:
    def test_normalizar_guarda_data_e_aviso(self):
        assert normalizar({'ate_dia': '2026-12-07', 'aviso': '  Só até domingo!  '}) == {
            'ate_dia': '2026-12-07', 'aviso': 'Só até domingo!',
        }

    def test_normalizar_descarta_vazios(self):
        assert normalizar({'ate_dia': '', 'aviso': '   '}) == {}

    @pytest.mark.parametrize('dados', [
        {'ate_dia': '07/12/2026'}, {'ate_dia': '2026-13-01'}, {'aviso': 'x' * 81},
    ])
    def test_normalizar_recusa(self, dados):
        with pytest.raises(RegraInvalida):
            normalizar(dados)

    def test_vende_ate_o_fim_do_ultimo_dia(self):
        regras = {'ate_dia': '2026-12-07'}
        assert vende_agora(regras, _quando('2026-12-07T23:59'))
        assert not vende_agora(regras, _quando('2026-12-08T00:00'))

    def test_aviso_sozinho_nao_trava(self):
        assert vende_agora({'aviso': 'Novidade'}, _quando('2030-01-01T12:00'))

    def test_erros_do_carrinho_fala_a_data(self):
        p = StoreProduct(name='Combo Black', regras_de_venda={'ate_dia': '2026-11-29'})
        erros = erros_do_carrinho([(p, 1)], 'pickup', _quando('2026-11-30T12:00'))
        assert erros == ['Combo Black ficou disponível só até 29/11.']

    def test_agendado_para_depois_da_data_recusa(self):
        p = StoreProduct(name='Ceia', regras_de_venda={'ate_dia': '2026-12-24'})
        erros = erros_do_carrinho([(p, 1)], 'pickup', _quando('2026-12-20T12:00'), data_do_pedido='2026-12-26')
        assert erros == ['Ceia vale só para pedidos até 24/12.']
        assert erros_do_carrinho([(p, 1)], 'pickup', _quando('2026-12-20T12:00'), data_do_pedido='2026-12-24') == []


def test_bot_nao_oferece_depois_da_data(loja):
    _produto(loja, 'Combo Black', {'ate_dia': '2026-11-29'})
    _produto(loja, 'Salada', {})
    with patch.object(timezone, 'localtime', return_value=_quando('2026-11-30T12:00')):
        nomes = set(StoreProduct.disponiveis(loja).values_list('name', flat=True))
    assert nomes == {'Salada'}
    with patch.object(timezone, 'localtime', return_value=_quando('2026-11-29T12:00')):
        nomes = set(StoreProduct.disponiveis(loja).values_list('name', flat=True))
    assert nomes == {'Combo Black', 'Salada'}


def test_checkout_recusa_depois_da_data(loja):
    p = _produto(loja, 'Combo Black', {'ate_dia': '2026-11-29'})
    cart = StoreCart.objects.create(store=loja, session_key='c-ate')
    StoreCartItem.objects.create(cart=cart, product=p, quantity=1)
    with patch.object(timezone, 'localtime', return_value=_quando('2026-11-30T12:00')):
        with pytest.raises(ValueError, match='só até 29/11'):
            CheckoutService.create_order(
                cart=cart,
                customer_data={'name': 'Cliente', 'email': 'c@example.com', 'phone': '+5563999990001'},
                delivery_data={'method': 'pickup'},
            )


def test_cardapio_esconde_vencido_e_leva_o_aviso(loja):
    cache.clear()
    cat = StoreCategory.objects.create(store=loja, name='Combos', slug='combos')
    _produto(loja, 'Combo Black', {'ate_dia': '2020-01-01'}, cat)
    _produto(loja, 'Ceia', {'ate_dia': '2099-12-24', 'aviso': 'Encomende até 24/12'}, cat)
    r = APIClient().get(f'/api/v1/stores/{loja.slug}/catalog/')
    assert r.status_code == 200, r.content
    nomes = {p['name']: p for p in r.json()['products']}
    assert set(nomes) == {'Ceia'}
    assert nomes['Ceia']['regras_de_venda'] == {'ate_dia': '2099-12-24', 'aviso': 'Encomende até 24/12'}
    grupo = r.json()['products_by_category'][0]['products']
    assert [p['name'] for p in grupo] == ['Ceia']


def test_painel_grava(loja):
    p = _produto(loja, 'Ceia', {})
    api = APIClient()
    api.force_authenticate(user=loja.owner)
    r = api.patch(f'/api/v1/stores/products/{p.id}/',
                  {'regras_de_venda': {'ate_dia': '2026-12-24', 'aviso': 'Encomende até 24/12'}}, format='json')
    assert r.status_code == 200, r.content
    p.refresh_from_db()
    assert p.regras_de_venda == {'ate_dia': '2026-12-24', 'aviso': 'Encomende até 24/12'}
