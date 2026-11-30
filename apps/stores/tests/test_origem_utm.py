"""Origem da venda pelo UTM do anúncio (30/11, campanha da assinatura Cê).

A campanha roda em Meta e TikTok com links marcados
(utm_source=meta|tiktok, utm_campaign=assinatura_pd). Sem guardar essa marca
na venda, o dono só sabe quantos CLIQUES cada rede trouxe, nunca quantas
ASSINATURAS — e é isso que decide para onde vai a verba.

O site guarda a marca da visita e manda junto (`utm`) no checkout e na compra
do plano. Aqui moram as travas:
- só as chaves conhecidas entram, cortadas em 100 caracteres;
- lixo (string, lista, número) vira {} e NUNCA derruba a venda;
- pedido grava em metadata['utm']; plano grava em plano.utm e na venda dele.
"""
from decimal import Decimal
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from apps.stores.models import (
    Store, StoreCart, StoreCartItem, StoreCategory, StoreOrder, StoreProduct,
    StoreSaladPlan,
)
from apps.stores.services.origem_utm import limpar_utm

TELEFONE = '5563991386719'
UTM_META = {'utm_source': 'meta', 'utm_medium': 'paid', 'utm_campaign': 'assinatura_pd'}


class TestLimpar:
    def test_guarda_so_as_chaves_conhecidas(self):
        r = limpar_utm({**UTM_META, 'utm_content': 'video', 'utm_term': 'salada',
                        'fbclid': 'abc', 'ttclid': 'xyz', 'senha': '123', 'x': 'y'})
        assert r == {**UTM_META, 'utm_content': 'video', 'utm_term': 'salada',
                     'fbclid': 'abc', 'ttclid': 'xyz'}

    def test_corta_espacos_e_tamanho(self):
        r = limpar_utm({'utm_source': '  meta  ', 'utm_campaign': 'a' * 500})
        assert r['utm_source'] == 'meta'
        assert len(r['utm_campaign']) == 100

    def test_vazio_e_nao_texto_somem(self):
        assert limpar_utm({'utm_source': '', 'utm_medium': None, 'utm_campaign': 5}) == {}

    @pytest.mark.parametrize('lixo', [None, '', 'meta', 123, ['meta'], {'utm_source': {'a': 1}}])
    def test_lixo_vira_vazio(self, lixo):
        assert limpar_utm(lixo) == {}


@pytest.fixture
def loja(db):
    from django.contrib.auth import get_user_model
    dono = get_user_model().objects.create_user(
        username='dono-utm', email='dono-utm@teste.local', password='x',
    )
    return Store.objects.create(
        owner=dono, name='Cê UTM', slug='ce-utm', store_type='food',
        status='active', metadata={},
    )


@pytest.fixture
def produto(loja):
    cat = StoreCategory.objects.create(store=loja, name='Saladas', slug='sal-utm', is_active=True)
    return StoreProduct.objects.create(
        store=loja, category=cat, name='Queridinha', slug='queridinha-utm',
        price=Decimal('39.99'), status='active', track_stock=False,
    )


@pytest.fixture
def planos(loja, produto):
    loja.metadata = {'planos_de_saladas': {
        'ativo': True,
        'tamanhos': [{'id': 'mensal', 'nome': 'Mensal', 'saladas': 15, 'entregas': 10, 'dias': 30}],
        'faixas': [{'id': 'classico', 'nome': 'Clássico', 'produtos': [str(produto.id)],
                    'precos': {'1': '33.90'}}],
        'maquininha': {'cartao': True, 'vales': []},
    }}
    loja.save(update_fields=['metadata'])
    return loja


def _checkout(loja, produto, **extra):
    cart = StoreCart.objects.create(store=loja, session_key='cart-utm')
    StoreCartItem.objects.create(cart=cart, product=produto, quantity=1)
    payload = {
        'customer_name': 'Cliente UTM', 'customer_email': 'cli-utm@real.com',
        'customer_phone': '+5563999990002', 'delivery_method': 'pickup',
        'payment_method': 'cash', **extra,
    }
    with patch('apps.stores.services.print_service.enqueue_order_print_job'), \
            patch('apps.stores.services.checkout_service.trigger_order_email_automation'):
        r = APIClient().post(f'/api/v1/stores/{loja.slug}/checkout/', payload,
                             format='json', HTTP_X_CART_KEY='cart-utm')
    assert r.status_code == 201, r.data
    return StoreOrder.objects.get(order_number=r.data['order_number'])


@pytest.mark.django_db
class TestPedido:
    def test_checkout_grava_a_origem(self, loja, produto):
        pedido = _checkout(loja, produto, utm=UTM_META)
        assert pedido.metadata['utm'] == UTM_META

    def test_sem_utm_nao_cria_a_chave(self, loja, produto):
        pedido = _checkout(loja, produto)
        assert 'utm' not in pedido.metadata

    def test_utm_lixo_nao_derruba_a_venda(self, loja, produto):
        pedido = _checkout(loja, produto, utm='<script>')
        assert 'utm' not in pedido.metadata


@pytest.mark.django_db
class TestPlano:
    def _comprar(self, loja, produto, **extra):
        return APIClient().post(
            f'/api/v1/stores/{loja.slug}/planos/comprar/',
            {'phone': TELEFONE, 'tamanho': 'mensal', 'faixa': 'classico',
             'sabores': [str(produto.id)], **extra},
            format='json',
        )

    def test_pix_grava_a_origem_no_plano(self, planos, produto):
        with patch('apps.stores.services.checkout_service.CheckoutService.create_payment',
                   return_value={'pix_code': 'x'}):
            r = self._comprar(planos, produto, utm=UTM_META)
        assert r.status_code == 201, r.data
        assert StoreSaladPlan.objects.get(store=planos).utm == UTM_META

    def test_maquininha_grava_no_plano_e_na_venda(self, planos, produto):
        r = self._comprar(planos, produto, pagamento='maquininha', bandeira='cartao',
                          utm={'utm_source': 'tiktok', 'ttclid': 'T1'})
        assert r.status_code == 201, r.data
        plano = StoreSaladPlan.objects.get(store=planos)
        assert plano.utm == {'utm_source': 'tiktok', 'ttclid': 'T1'}
        venda = StoreOrder.objects.get(store=planos, source='plano')
        assert venda.metadata['utm'] == {'utm_source': 'tiktok', 'ttclid': 'T1'}

    def test_sem_utm_plano_fica_vazio(self, planos, produto):
        with patch('apps.stores.services.checkout_service.CheckoutService.create_payment',
                   return_value={'pix_code': 'x'}):
            self._comprar(planos, produto)
        assert StoreSaladPlan.objects.get(store=planos).utm == {}
