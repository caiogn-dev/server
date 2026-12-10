"""Ganhos do entregador no app (10/12): o frete das entregas dele.

Regra do sistema (ranking_da_operacao): "frete é o repasse ao entregador".
Conta pelo dia da entrega (delivered_at) no fuso da loja; cancelado não conta.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from apps.entregas.services.acesso import entrar_com_codigo, gerar_codigo_app
from apps.entregas.services.ganhos import ganhos_do_entregador
from apps.entregas.tests.util import _local, _pedido
from apps.stores.models import Entregador

pytestmark = pytest.mark.django_db

# Quinta, 10/12/2026, 15h em Palmas: a semana começa na segunda 07/12.
AGORA = _local(__import__('datetime').date(2026, 12, 10), 15)
DIA = AGORA.date()


def _entregue(loja, entregador, quando, frete='7.00', **campos):
    return _pedido(loja, **{'entregador': entregador, 'status': 'delivered', 'delivered_at': quando,
                            'delivery_fee': Decimal(frete), **campos})


def test_hoje_semana_mes_e_dias(ce, agriao, felipe):
    _entregue(ce, felipe, _local(DIA, 11), '7.00')
    _entregue(agriao, felipe, _local(DIA, 12), '9.50')            # outra loja do grupo conta
    _entregue(ce, felipe, _local(DIA - timedelta(days=3), 12))    # segunda 07/12: semana
    _entregue(ce, felipe, _local(DIA - timedelta(days=5), 12))    # sábado 05/12: só o mês
    _entregue(ce, felipe, _local(DIA - timedelta(days=12), 12))   # 28/11: fora do mês
    _entregue(ce, felipe, _local(DIA, 13), '20.00', status='cancelled')
    _pedido(ce, entregador=felipe, status='out_for_delivery')     # ainda na rua
    outro = Entregador.objects.create(store=ce, nome='Guilhermy')
    _entregue(ce, outro, _local(DIA, 11), '30.00')

    g = ganhos_do_entregador([felipe], agora=AGORA)

    assert g['hoje'] == {'entregas': 2, 'valor': 16.5}
    assert g['semana'] == {'entregas': 3, 'valor': 23.5}
    assert g['mes'] == {'entregas': 4, 'valor': 30.5}
    assert g['dias'][0] == {'dia': '2026-12-10', 'entregas': 2, 'valor': 16.5}
    assert [d['dia'] for d in g['dias']] == ['2026-12-10', '2026-12-07', '2026-12-05', '2026-11-28']


def test_entrega_as_23h30_conta_no_dia_de_palmas(ce, felipe):
    # 23h30 em Palmas já é 02h30 UTC do dia seguinte.
    _entregue(ce, felipe, _local(DIA - timedelta(days=1), 23, 30))
    g = ganhos_do_entregador([felipe], agora=AGORA)
    assert g['hoje']['entregas'] == 0
    assert g['dias'][0]['dia'] == '2026-12-09'


def test_sem_entregas(felipe):
    g = ganhos_do_entregador([felipe], agora=AGORA)
    assert g['hoje'] == {'entregas': 0, 'valor': 0.0}
    assert g['dias'] == []


def test_api_so_com_o_token_do_entregador(ce, felipe):
    _entregue(ce, felipe, _local(DIA, 11))
    cli = APIClient()
    assert cli.get('/api/v1/entregador/ganhos/').status_code == 401
    codigo, _ = gerar_codigo_app(felipe)
    token = entrar_com_codigo(codigo)[1]
    r = cli.get('/api/v1/entregador/ganhos/', HTTP_AUTHORIZATION=f'Entregador {token}')
    assert r.status_code == 200
    assert set(r.json()) == {'hoje', 'semana', 'mes', 'dias'}
    assert r.json()['dias'][0]['entregas'] == 1
