"""Regra do repasse ao entregador, para o painel comparar com o preço da entrega.

22/12: a Cê cobrava base R$ 7 do cliente e pagava base R$ 8 ao entregador —
R$ 1 de prejuízo por entrega sem ninguém ver. O painel só pode avisar se
souber quanto o entregador recebe.
"""
import pytest
from rest_framework.test import APIClient

pytestmark = pytest.mark.django_db


def _cli(loja):
    c = APIClient()
    c.force_authenticate(loja.owner)
    return c


def _url(loja):
    return f'/api/v1/stores/{loja.slug}/entregas/repasse/'


def test_casa_com_entregador_recebe_a_regra_padrao(ce, felipe):
    r = _cli(ce).get(_url(ce))
    assert r.status_code == 200
    assert r.data['repasse'] == {'base': '8.00', 'por_km': '1.00', 'km_incluidos': '3'}


def test_marca_do_grupo_usa_a_regra_da_loja_base(ce, agriao, felipe):
    ce.metadata = {**ce.metadata, 'entregas': {'pagamento': {'base': '9.50'}}}
    ce.save(update_fields=['metadata'])
    r = _cli(agriao).get(_url(agriao))
    assert r.status_code == 200
    assert r.data['repasse'] == {'base': '9.50', 'por_km': '1.00', 'km_incluidos': '3'}


def test_loja_sem_entregador_proprio_nao_tem_repasse(vizinha):
    r = _cli(vizinha).get(_url(vizinha))
    assert r.status_code == 200
    assert r.data['repasse'] is None


def test_loja_de_outro_dono_e_404(ce, vizinha):
    assert _cli(ce).get(_url(vizinha)).status_code == 404


def test_sem_login_nao_ve(ce):
    assert APIClient().get(_url(ce)).status_code in (401, 403)
