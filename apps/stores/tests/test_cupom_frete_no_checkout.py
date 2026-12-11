"""Cupom de frete grátis no checkout (roleta de descontos, 11/12).

Ordem decidida no design: promoção de frete da loja → cupom de frete → pacote
de entregas da carteira. Se não há frete para zerar (retirada, ou a loja já
deu o frete), o cupom de frete NÃO é gasto — o cliente continua com ele.
"""
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from apps.stores.models import (
    Store, StoreCart, StoreCartItem, StoreCategory, StoreCoupon, StoreCouponRedemption,
    StoreDeliveryCoupon, StoreProduct,
)
from apps.stores.services.carteira_service import CarteiraService
from apps.stores.services.checkout_service import CheckoutService
from apps.stores.tests.test_carteira_entregas_gratis import _comprar_pacote

TELEFONE = '5563999996719'
FRETE = Decimal('7.00')


@pytest.fixture
def loja(db):
    dono = get_user_model().objects.create_user(username='dono_cupom_frete', password='x')
    return Store.objects.create(
        owner=dono, name='Loja Frete', slug='loja-cupom-frete', status='active',
        metadata={'cashback_enabled': True, 'cashback_percent': '3', 'cashback_expiry_days': '30',
                  'carteira_tiers': [
            {'id': 'familia', 'nome': 'Família', 'paga': '395.00', 'credito': '456.00', 'cupons_entrega': 5},
        ]},
    )


@pytest.fixture
def produto(loja):
    cat = StoreCategory.objects.create(store=loja, name='Saladas', slug='saladas')
    return StoreProduct.objects.create(
        store=loja, category=cat, name='Queridinha', slug='queridinha',
        price=Decimal('50.00'), status='active', track_stock=False,
    )


@pytest.fixture
def cupom(loja):
    return StoreCoupon.objects.create(
        store=loja, code='RODA-FRT22', discount_type='free_delivery', discount_value=Decimal('0'),
        min_purchase=Decimal('40'), usage_limit=1, usage_limit_per_user=1, is_active=True,
        valid_from=timezone.now() - timezone.timedelta(hours=1),
        valid_until=timezone.now() + timezone.timedelta(days=1),
        metadata={'origem': 'roleta', 'telefone': TELEFONE},
    )


def _pedir(loja, produto, sessao, *, metodo='delivery', frete=FRETE, telefone=TELEFONE, cupom='RODA-FRT22'):
    cart = StoreCart.objects.create(store=loja, session_key=sessao)
    StoreCartItem.objects.create(cart=cart, product=produto, quantity=1)
    return CheckoutService.create_order(
        cart=cart,
        customer_data={'name': 'Cliente', 'email': '', 'phone': telefone, 'cpf': ''},
        delivery_data={'method': metodo, 'address': {}},
        trusted_delivery_fee=frete if metodo == 'delivery' else None,
        coupon_code=cupom,
        telefone_verificado=True,
    )


def test_cupom_de_frete_zera_o_frete_e_registra_resgate(loja, produto, cupom):
    pedido = _pedir(loja, produto, 's1')
    assert pedido.delivery_fee == Decimal('0.00')
    assert pedido.discount == Decimal('0.00')
    assert pedido.total == Decimal('50.00')
    assert pedido.coupon_code == 'RODA-FRT22'
    assert pedido.metadata['frete_pelo_cupom'] == 7.0
    assert StoreCouponRedemption.objects.get(order=pedido).amount == Decimal('7.00')
    cupom.refresh_from_db()
    assert cupom.used_count == 1


def test_cupom_de_frete_em_retirada_nao_consome(loja, produto, cupom):
    pedido = _pedir(loja, produto, 's2', metodo='pickup')
    assert pedido.coupon_code in ('', None)
    assert not StoreCouponRedemption.objects.filter(order=pedido).exists()
    cupom.refresh_from_db()
    assert cupom.used_count == 0


def test_cupom_de_frete_com_frete_ja_gratis_nao_consome(loja, produto, cupom):
    pedido = _pedir(loja, produto, 's3', frete=Decimal('0'))
    assert pedido.delivery_fee == Decimal('0.00')
    assert pedido.coupon_code in ('', None)
    cupom.refresh_from_db()
    assert cupom.used_count == 0


def test_cupom_de_frete_vem_antes_do_pacote_da_carteira(loja, produto, cupom):
    _comprar_pacote(loja, 'familia', f'carteira-familia-{TELEFONE}-c1')
    assert CarteiraService.cupons_de_entrega_disponiveis(loja, TELEFONE) == 5
    pedido = _pedir(loja, produto, 's4')
    assert pedido.delivery_fee == Decimal('0.00')
    assert pedido.coupon_code == 'RODA-FRT22'
    assert CarteiraService.cupons_de_entrega_disponiveis(loja, TELEFONE) == 5
    assert StoreDeliveryCoupon.objects.get(store=loja).remaining == 5


def test_checkout_com_outro_telefone_interrompe(loja, produto, cupom):
    with pytest.raises(ValueError) as erro:
        _pedir(loja, produto, 's5', telefone='5563988881234')
    assert 'final 6719' in str(erro.value)
    cupom.refresh_from_db()
    assert cupom.used_count == 0


def test_pedido_cancelado_devolve_o_cupom_de_frete(loja, produto, cupom):
    pedido = _pedir(loja, produto, 's6')
    cupom.refresh_from_db()
    assert cupom.used_count == 1
    CheckoutService._release_coupon(pedido)
    cupom.refresh_from_db()
    assert cupom.used_count == 0


def test_validate_coupon_informa_frete_gratis(loja, produto, cupom):
    r = APIClient().post(
        f'/api/v1/stores/{loja.slug}/validate-coupon/',
        {'code': 'RODA-FRT22', 'subtotal': 50, 'customer_phone': TELEFONE}, format='json',
    )
    assert r.status_code == 200, r.content
    assert r.json()['valid'] is True
    assert r.json()['coupon']['frete_gratis'] is True
