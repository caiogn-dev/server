from datetime import timedelta

import pytest
from django.db import IntegrityError
from django.utils import timezone

from apps.entregas.models import Parada, Rota
from apps.entregas.tests.util import HOJE, _pedido

pytestmark = pytest.mark.django_db


@pytest.fixture
def rota_enviada(ce, felipe):
    return Rota.objects.create(loja=ce, entregador=felipe, dia=HOJE, numero=1)


@pytest.fixture
def rota_em_andamento(ce, felipe):
    return Rota.objects.create(loja=ce, entregador=felipe, dia=HOJE, numero=2, status='em_andamento',
                               iniciada_em=timezone.now())


def test_numero_da_rota_e_unico_no_dia_da_loja(ce, felipe):
    Rota.objects.create(loja=ce, entregador=felipe, dia=HOJE, numero=1)
    with pytest.raises(IntegrityError):
        Rota.objects.create(loja=ce, entregador=felipe, dia=HOJE, numero=1)


def test_sem_sinal_depois_de_90s(rota_em_andamento):
    agora = timezone.now()
    rota_em_andamento.pos_em = agora - timedelta(seconds=89)
    assert rota_em_andamento.sem_sinal(agora) is False
    rota_em_andamento.pos_em = agora - timedelta(seconds=91)
    assert rota_em_andamento.sem_sinal(agora) is True


def test_sem_posicao_conta_desde_o_inicio(rota_em_andamento):
    agora = timezone.now()
    rota_em_andamento.pos_em = None
    rota_em_andamento.iniciada_em = agora - timedelta(seconds=120)
    assert rota_em_andamento.sem_sinal(agora) is True


def test_rota_que_nao_esta_na_rua_nunca_esta_sem_sinal(rota_enviada):
    assert rota_enviada.sem_sinal() is False


def test_parada_guarda_varios_pedidos(rota_enviada, ce):
    a, b = _pedido(ce), _pedido(ce)
    p = Parada.objects.create(rota=rota_enviada, ordem=1)
    p.pedidos.add(a, b)
    assert set(a.paradas_de_entrega.all()) == {p}
    assert set(p.pedidos.all()) == {a, b}
