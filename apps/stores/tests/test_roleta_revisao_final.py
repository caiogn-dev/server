"""Achados da revisão final da roleta (11/12), um teste por achado.

1. Cupom % / R$ preso ao telefone dava R$ 0 e ainda era gasto: o
   calculate_discount revalidava SEM telefone e a trava recusava.
2. Girar precisa de limite próprio (não o do carrinho) e telefone gigante
   virava 500.
3. Cupons da roleta inundavam a tela Cupons do painel e apareciam inválidos.
4. Pedido do painel (novo/editar) gastava o cupom de frete sem zerar o frete.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from apps.stores.models import (
    Store, StoreCart, StoreCartItem, StoreCategory, StoreCoupon, StoreOrder, StoreOrderItem, StoreProduct,
)
from apps.stores.services.checkout_service import CheckoutService
from apps.stores.services.roleta_config import salvar_config

User = get_user_model()
TEL = '5563999996719'


@pytest.fixture(autouse=True)
def _limpa_limites():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def dono(db):
    return User.objects.create_user(username='dono_revisao_roleta', password='x')


@pytest.fixture
def loja(dono):
    return Store.objects.create(owner=dono, name='Loja Revisão', slug='loja-revisao-roleta', status='active')


@pytest.fixture
def produto(loja):
    cat = StoreCategory.objects.create(store=loja, name='Pratos', slug='pratos')
    return StoreProduct.objects.create(store=loja, category=cat, name='Prato', slug='prato',
                                       price=Decimal('50.00'), status='active', track_stock=False)


def _cupom(loja, code='RODA-PCT10', **extra):
    dados = dict(store=loja, code=code, discount_type='percentage', discount_value=Decimal('10'),
                 usage_limit=1, usage_limit_per_user=1, is_active=True,
                 valid_from=timezone.now() - timedelta(hours=1), valid_until=timezone.now() + timedelta(days=1),
                 metadata={'origem': 'roleta', 'telefone': TEL})
    dados.update(extra)
    return StoreCoupon.objects.create(**dados)


def _painel(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


# ── 1. desconto do cupom preso ao telefone ─────────────────────────────

def test_cupom_percentual_preso_desconta_com_o_telefone_certo(loja):
    _cupom(loja)
    v = CheckoutService.validate_coupon(loja, 'RODA-PCT10', Decimal('50'), customer_phone='(63) 99999-6719')
    assert v['valid'] is True
    assert v['discount'] == 5.0


def test_cupom_de_valor_preso_desconta(loja):
    _cupom(loja, code='RODA-VLR05', discount_type='fixed', discount_value=Decimal('5'))
    assert CheckoutService.validate_coupon(loja, 'RODA-VLR05', Decimal('50'), customer_phone=TEL)['discount'] == 5.0


def test_checkout_com_cupom_percentual_da_roleta_cobra_45(loja, produto):
    cupom = _cupom(loja)
    cart = StoreCart.objects.create(store=loja, session_key='rev-1')
    StoreCartItem.objects.create(cart=cart, product=produto, quantity=1)
    pedido = CheckoutService.create_order(
        cart=cart, customer_data={'name': 'C', 'email': '', 'phone': TEL, 'cpf': ''},
        delivery_data={'method': 'pickup', 'address': {}}, coupon_code='RODA-PCT10', telefone_verificado=True,
    )
    assert pedido.discount == Decimal('5.00')
    assert pedido.total == Decimal('45.00')
    cupom.refresh_from_db()
    assert cupom.used_count == 1


# ── 2. limite do giro ──────────────────────────────────────────────────

@pytest.fixture
def loja_roleta(loja):
    salvar_config(loja, {'ativo': True, 'girar_de_novo_dias': 1, 'premios': [
        {'tipo': 'nada', 'valor': 0, 'texto_fatia': 'Quase!', 'peso': 1}]})
    return loja


def test_girar_tem_limite_proprio_por_ip(loja_roleta, settings):
    settings.REST_FRAMEWORK = {**settings.REST_FRAMEWORK, 'DEFAULT_THROTTLE_RATES': {
        **settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES'], 'roleta_giro': '3/hour'}}
    c = APIClient()
    codigos = [c.post(f'/api/v1/stores/{loja_roleta.slug}/roleta/girar/',
                      {'telefone': f'6399999{i:04d}', 'dispositivo': f'd{i}'}, format='json').status_code
               for i in range(4)]
    assert codigos == [200, 200, 200, 429]


def test_limite_do_giro_vale_para_quem_esta_logado(loja_roleta, settings):
    settings.REST_FRAMEWORK = {**settings.REST_FRAMEWORK, 'DEFAULT_THROTTLE_RATES': {
        **settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES'], 'roleta_giro': '1/hour'}}
    c = _painel(User.objects.create_user(username='cliente_logado_rev', password='x'))
    url = f'/api/v1/stores/{loja_roleta.slug}/roleta/girar/'
    assert c.post(url, {'telefone': '63999990001', 'dispositivo': 'a'}, format='json').status_code == 200
    assert c.post(url, {'telefone': '63999990002', 'dispositivo': 'b'}, format='json').status_code == 429


def test_telefone_com_mais_de_15_digitos_e_invalido(loja_roleta):
    r = APIClient().post(f'/api/v1/stores/{loja_roleta.slug}/roleta/girar/',
                         {'telefone': '1' * 25, 'dispositivo': 'x'}, format='json')
    assert r.status_code == 400
    assert r.json()['motivo'] == 'telefone_invalido'


# ── 3. tela Cupons do painel ───────────────────────────────────────────

def test_lista_de_cupons_esconde_os_da_roleta(dono, loja):
    _cupom(loja)
    StoreCoupon.objects.create(store=loja, code='BEMVINDO10', discount_type='percentage',
                               discount_value=Decimal('10'), valid_from=timezone.now() - timedelta(days=1),
                               valid_until=timezone.now() + timedelta(days=30))
    r = _painel(dono).get(f'/api/v1/stores/coupons/?store={loja.slug}')
    assert r.status_code == 200
    codigos = [c['code'] for c in (r.json().get('results', r.json()))]
    assert codigos == ['BEMVINDO10']


def test_lista_com_origem_roleta_mostra_e_valido_agora(dono, loja):
    _cupom(loja)
    r = _painel(dono).get(f'/api/v1/stores/coupons/?store={loja.slug}&origem=roleta')
    itens = r.json().get('results', r.json())
    assert [c['code'] for c in itens] == ['RODA-PCT10']
    assert itens[0]['is_valid_now'] is True


def test_validar_no_painel_usa_o_telefone(dono, loja):
    _cupom(loja)
    url = '/api/v1/stores/coupons/validate/'
    r = _painel(dono).get(url, {'store': loja.slug, 'code': 'RODA-PCT10', 'subtotal': 50, 'customer_phone': TEL})
    assert r.json()['valid'] is True, r.content
    assert Decimal(str(r.json()['discount'])) == Decimal('5')
    r = _painel(dono).get(url, {'store': loja.slug, 'code': 'RODA-PCT10', 'subtotal': 50})
    assert r.json()['valid'] is False
    assert r.json()['error'] == 'Este cupom é do número final 6719'


# ── 4. pedido do painel com cupom de frete ─────────────────────────────

def _frete(loja, code='RODA-FRT40'):
    return _cupom(loja, code=code, discount_type='free_delivery', discount_value=Decimal('0'),
                  min_purchase=Decimal('40'))


def _novo_pedido(dono, loja, produto, **extra):
    corpo = {'store': str(loja.id), 'customer_name': 'Ana', 'customer_phone': TEL,
             'delivery_method': 'delivery', 'delivery_fee': '7.00',
             'delivery_address': {'raw_address': 'Rua X, 1'}, 'payment_method': 'cash', 'source': 'dashboard',
             'items': [{'product_id': str(produto.id), 'quantity': 1}]}
    corpo.update(extra)
    return _painel(dono).post(f'/api/v1/stores/{loja.slug}/orders/', corpo, format='json')


def test_novo_pedido_do_painel_com_cupom_de_frete_zera_o_frete(dono, loja, produto):
    cupom = _frete(loja)
    r = _novo_pedido(dono, loja, produto, coupon_code='RODA-FRT40')
    assert r.status_code == 201, r.content
    pedido = StoreOrder.objects.get(id=r.data['id'])
    assert pedido.delivery_fee == Decimal('0.00')
    assert pedido.total == Decimal('50.00')
    assert pedido.metadata['frete_pelo_cupom'] == 7.0
    cupom.refresh_from_db()
    assert cupom.used_count == 1


def test_novo_pedido_de_retirada_com_cupom_de_frete_e_recusado_sem_gastar(dono, loja, produto):
    cupom = _frete(loja)
    r = _novo_pedido(dono, loja, produto, coupon_code='RODA-FRT40', delivery_method='pickup', delivery_fee='0')
    assert r.status_code == 400
    assert 'frete' in str(r.content.decode()).lower()
    cupom.refresh_from_db()
    assert cupom.used_count == 0


def test_editar_pedido_com_cupom_de_frete_zera_o_frete(dono, loja, produto):
    _frete(loja)
    pedido = StoreOrder.objects.create(store=loja, customer_name='Ana', customer_phone=TEL,
                                       subtotal=Decimal('50.00'), delivery_fee=Decimal('8.00'),
                                       total=Decimal('58.00'), delivery_method='delivery',
                                       delivery_address={'raw_address': 'Rua X', 'lat': -10.2, 'lng': -48.3})
    StoreOrderItem.objects.create(order=pedido, product=produto, product_name='Prato', sku='',
                                  unit_price=Decimal('50.00'), quantity=1, subtotal=Decimal('50.00'))
    r = _painel(dono).post(f'/api/v1/stores/{loja.slug}/orders/{pedido.id}/adjust/',
                           {'coupon_code': 'roda-frt40'}, format='json')
    assert r.status_code == 200, r.content
    pedido.refresh_from_db()
    assert pedido.coupon_code == 'RODA-FRT40'
    assert pedido.delivery_fee == Decimal('0.00')
    assert pedido.total == Decimal('50.00')
    assert pedido.metadata['frete_pelo_cupom'] == 8.0
