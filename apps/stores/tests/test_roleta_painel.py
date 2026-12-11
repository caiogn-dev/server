"""Painel da roleta de descontos (11/12): configuração e resultados."""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from apps.stores.models import (
    RoletaGiro, RoletaVista, Store, StoreCoupon, StoreCouponRedemption, StoreOrder,
)
from apps.stores.services.roleta_config import salvar_config

User = get_user_model()
PREMIO = {'tipo': 'percentual', 'valor': 10, 'texto_fatia': '10% OFF', 'pedido_minimo': 40, 'peso': 7}


@pytest.fixture
def dono(db):
    return User.objects.create_user(username='dono_roleta_painel', password='x')


@pytest.fixture
def loja(dono):
    return Store.objects.create(owner=dono, name='Loja Painel', slug='loja-roleta-painel', status='active')


def _cliente(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


def test_dono_le_com_pesos(dono, loja):
    salvar_config(loja, {'premios': [PREMIO]})
    r = _cliente(dono).get(f'/api/v1/stores/{loja.slug}/roleta/')
    assert r.status_code == 200
    assert r.json()['ativo'] is False
    assert r.json()['premios'][0]['peso'] == 7


def test_dono_salva(dono, loja):
    r = _cliente(dono).put(f'/api/v1/stores/{loja.slug}/roleta/',
                           {'ativo': True, 'girar_de_novo_dias': 30, 'premios': [PREMIO]}, format='json')
    assert r.status_code == 200, r.content
    loja.refresh_from_db()
    assert loja.metadata['roleta']['ativo'] is True
    assert loja.metadata['roleta']['girar_de_novo_dias'] == 30


def test_put_invalido_400_com_erro_por_campo(dono, loja):
    r = _cliente(dono).put(f'/api/v1/stores/{loja.slug}/roleta/',
                           {'premios': [{**PREMIO, 'texto_fatia': 'x' * 17}]}, format='json')
    assert r.status_code == 400
    # Envelope padrão do projeto (apps/core/exceptions.py): erros por campo em error.details.
    assert 'texto_fatia' in r.json()['error']['details']['premios'][0]


def test_outra_loja_404(loja):
    intruso = User.objects.create_user(username='intruso_roleta', password='x')
    Store.objects.create(owner=intruso, name='Outra', slug='outra-roleta', status='active')
    assert _cliente(intruso).get(f'/api/v1/stores/{loja.slug}/roleta/').status_code == 404
    assert _cliente(intruso).put(f'/api/v1/stores/{loja.slug}/roleta/', {'ativo': True},
                                 format='json').status_code == 404
    assert _cliente(intruso).get(f'/api/v1/stores/{loja.slug}/roleta/resultados/').status_code == 404


def test_anonimo_nao_entra(loja):
    assert APIClient().get(f'/api/v1/stores/{loja.slug}/roleta/').status_code in (401, 403)


def test_sugestoes(dono, loja):
    r = _cliente(dono).post(f'/api/v1/stores/{loja.slug}/roleta/sugestoes/')
    assert r.status_code == 200
    assert len(r.json()['premios']) == 6


def _cupom(loja, code):
    return StoreCoupon.objects.create(
        store=loja, code=code, discount_type='percentage', discount_value=Decimal('10'), usage_limit=1,
        valid_from=timezone.now(), valid_until=timezone.now() + timedelta(days=1),
        metadata={'origem': 'roleta', 'telefone': '5563999996719'},
    )


def _usar(loja, cupom, status, payment_status, total, frete='0'):
    pedido = StoreOrder.objects.create(store=loja, customer_name='C', customer_phone='5563999996719',
                                       status=status, payment_status=payment_status, coupon_code=cupom.code,
                                       subtotal=Decimal(total), delivery_fee=Decimal(frete),
                                       total=Decimal(total) + Decimal(frete))
    StoreCouponRedemption.objects.create(store=loja, coupon=cupom, order=pedido, code=cupom.code,
                                         amount=Decimal('4'))


def test_resultados(dono, loja):
    for _ in range(3):
        RoletaVista.contar(loja)
    RoletaVista.objects.create(store=loja, dia=timezone.localdate() - timedelta(days=40), total=50)
    pago, cancelado = _cupom(loja, 'RODA-AAAAA'), _cupom(loja, 'RODA-BBBBB')
    RoletaGiro.objects.create(store=loja, telefone='5563999990001', premio={'tipo': 'nada'})
    RoletaGiro.objects.create(store=loja, telefone='5563999990002', premio={'tipo': 'percentual'}, cupom=pago)
    RoletaGiro.objects.create(store=loja, telefone='5563999990003', premio={'tipo': 'percentual'},
                              cupom=cancelado)
    antigo = RoletaGiro.objects.create(store=loja, telefone='5563999990004', premio={'tipo': 'nada'})
    RoletaGiro.objects.filter(pk=antigo.pk).update(criado_em=timezone.now() - timedelta(days=40))
    # Vendas = regra de faturamento do núcleo (apps/stores/metrics): sem o frete.
    _usar(loja, pago, 'delivered', 'paid', '45.00', frete='7.00')
    _usar(loja, cancelado, 'cancelled', 'pending', '60.00')
    # Cupom comum (fora da roleta) usado não conta.
    comum = StoreCoupon.objects.create(store=loja, code='BEMVINDO10', discount_type='percentage',
                                       discount_value=Decimal('10'), valid_from=timezone.now(),
                                       valid_until=timezone.now() + timedelta(days=1))
    _usar(loja, comum, 'delivered', 'paid', '99.00')

    r = _cliente(dono).get(f'/api/v1/stores/{loja.slug}/roleta/resultados/?dias=30')
    assert r.status_code == 200
    assert r.json() == {
        'apareceu': 3, 'giros': 3, 'sem_premio': 1, 'cupons_ganhos': 2, 'cupons_usados': 1,
        'vendas': 45.0, 'conversao': 50.0, 'taxa_de_giro': 100.0,
    }


def test_resultados_vazio_e_dias_invalido(dono, loja):
    r = _cliente(dono).get(f'/api/v1/stores/{loja.slug}/roleta/resultados/?dias=999')
    assert r.status_code == 200
    assert r.json() == {'apareceu': 0, 'giros': 0, 'sem_premio': 0, 'cupons_ganhos': 0, 'cupons_usados': 0,
                        'vendas': 0.0, 'conversao': 0.0, 'taxa_de_giro': 0.0}


def test_dias_invalido_vira_30(loja):
    from apps.stores.services.roleta_resultados import resultados_da_roleta
    RoletaVista.objects.create(store=loja, dia=timezone.localdate() - timedelta(days=20), total=5)
    assert resultados_da_roleta(loja, 999)['apareceu'] == 5
    assert resultados_da_roleta(loja, 7)['apareceu'] == 0
