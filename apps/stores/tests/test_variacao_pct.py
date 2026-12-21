"""Variação percentual de um número contra o período anterior.

Anterior zero não tem percentual honesto: "R$ 0 → R$ 2.888" não é +∞% nem 0%.
"""
from decimal import Decimal

from apps.stores.metrics import variacao_pct


def test_subida_e_queda():
    assert variacao_pct(Decimal('150.00'), Decimal('100.00')) == 50.0
    assert variacao_pct(0, 10) == -100.0


def test_arredonda_em_uma_casa():
    assert variacao_pct(Decimal('10.00'), Decimal('3.00')) == 233.3


def test_sem_base_nao_tem_percentual():
    assert variacao_pct('10.00', '0.00') is None
    assert variacao_pct(5, None) is None


def test_atual_vazio_conta_como_zero():
    assert variacao_pct(None, 10) == -100.0
