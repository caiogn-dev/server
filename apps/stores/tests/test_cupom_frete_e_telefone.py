"""Cupom de frete grátis e cupom preso ao telefone (roleta de descontos, 11/12).

O prêmio da roleta é "só dele": o cupom guarda o telefone de quem girou em
`metadata.telefone` e recusa qualquer outro número — senão o código vaza no
grupo da família. O frete grátis é um tipo de cupom novo que não mexe no
subtotal (quem zera o frete é o checkout).
"""
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.stores.models import Store, StoreCoupon

User = get_user_model()


@pytest.fixture
def loja(db):
    dono = User.objects.create_user(username='dono_cupom_tel', password='x')
    return Store.objects.create(owner=dono, name='Loja Tel', slug='loja-cupom-tel', status='active')


def _cupom(loja, code, **extra):
    dados = dict(
        store=loja, code=code, discount_type='percentage', discount_value=Decimal('10'),
        is_active=True,
        valid_from=timezone.now() - timezone.timedelta(hours=1),
        valid_until=timezone.now() + timezone.timedelta(days=1),
    )
    dados.update(extra)
    return StoreCoupon.objects.create(**dados)


@pytest.fixture
def cupom(loja):
    return _cupom(loja, 'RODA-7K2QX', metadata={'origem': 'roleta', 'telefone': '5563999996719'})


def test_cupom_preso_recusa_outro_telefone(cupom):
    ok, erro = cupom.is_valid(subtotal=Decimal('50'), customer_phone='63 98888-1234')
    assert ok is False
    assert erro == 'Este cupom é do número final 6719'


def test_cupom_preso_recusa_sem_telefone(cupom):
    ok, erro = cupom.is_valid(subtotal=Decimal('50'))
    assert ok is False
    assert erro == 'Este cupom é do número final 6719'


def test_cupom_preso_aceita_mesmo_numero_em_outro_formato(cupom):
    assert cupom.is_valid(subtotal=Decimal('50'), customer_phone='(63) 99999-6719')[0] is True
    assert cupom.is_valid(subtotal=Decimal('50'), customer_phone='+55 63 99999-6719')[0] is True


def test_cupom_sem_trava_continua_igual(loja):
    livre = _cupom(loja, 'LIVRE10', metadata={})
    assert livre.is_valid(subtotal=Decimal('50'), customer_phone='5511900000000')[0] is True
    assert livre.is_valid(subtotal=Decimal('50'))[0] is True


def test_frete_gratis_nao_desconta_subtotal(loja):
    # Valor preenchido de propósito: o lojista pode digitar algo no campo, e
    # mesmo assim frete grátis nunca vira desconto no subtotal.
    frete = _cupom(loja, 'FRETE40', discount_type='free_delivery', discount_value=Decimal('7'),
                   min_purchase=Decimal('40'))
    assert frete.calculate_discount(Decimal('80')) == Decimal('0.00')
    assert frete.discount_type == StoreCoupon.DiscountType.FREE_DELIVERY
