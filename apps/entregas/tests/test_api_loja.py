from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from apps.entregas.models import Rota
from apps.entregas.services.andamento import iniciar_rota
from apps.entregas.services.fluxo import enviar_rota
from apps.entregas.tests.util import _pedido
from apps.stores.models import Entregador

pytestmark = pytest.mark.django_db


@pytest.fixture
def cli(ce):
    c = APIClient()
    c.force_authenticate(ce.owner)
    return c


@pytest.fixture
def rota_na_rua(ce, felipe):
    rota = enviar_rota(ce, felipe, [[_pedido(ce, status='ready')]])
    iniciar_rota(rota)
    rota.refresh_from_db()
    return rota


def _url(loja, resto=''):
    return f'/api/v1/stores/{loja.slug}/{resto}'


def test_pagina_aberta_no_agriao_mostra_a_casa_toda(cli, ce, agriao, felipe):
    a, b = _pedido(ce, status='ready'), _pedido(agriao, status='ready')
    r = cli.get(_url(agriao, 'entregas/?dia=hoje'))
    assert r.status_code == 200 and r.data['loja_base']['slug'] == ce.slug
    assert {p['id'] for p in r.data['fila']} == {str(a.pk), str(b.pk)}
    assert r.data['pode_enviar'] is True and r.data['levados_pelo_app'] == 0
    assert [e['nome'] for e in r.data['entregadores']] == ['Felipe']
    assert len(r.data['recomendacao']['rotas']) == 1
    resumo = next(p for p in r.data['fila'] if p['id'] == str(b.pk))
    assert resumo['marca']['nome'] == 'Agrião Comida Saudável' and resumo['cobranca']['cobrar'] is True


def test_loja_de_outro_dono_e_404(cli, vizinha):
    assert cli.get(_url(vizinha, 'entregas/')).status_code == 404


def test_sem_login_e_401(ce):
    assert APIClient().get(_url(ce, 'entregas/')).status_code in (401, 403)


def test_enviar_com_pedido_de_outro_dono_e_400(cli, ce, felipe, vizinha):
    r = cli.post(_url(ce, 'entregas/rotas/'),
                 {'entregador': str(felipe.pk), 'paradas': [[str(_pedido(vizinha).pk)]]}, format='json')
    assert (r.status_code, r.data['detail']) == (400, 'Pedido não encontrado.')


def test_enviar_com_id_quebrado_e_400(cli, ce, felipe):
    r = cli.post(_url(ce, 'entregas/rotas/'), {'entregador': str(felipe.pk), 'paradas': [['abc']]}, format='json')
    assert (r.status_code, r.data['detail']) == (400, 'Pedido não encontrado.')


def test_enviar_e_iniciar_pelo_painel(cli, ce, felipe):
    p = _pedido(ce, status='ready')
    r = cli.post(_url(ce, 'entregas/rotas/'), {'entregador': str(felipe.pk), 'paradas': [[str(p.pk)]]}, format='json')
    assert r.status_code == 201 and r.data['numero'] == 1
    assert r.data['paradas'][0]['pedidos'][0]['marca']['nome'] == ce.name
    assert r.data['texto'].startswith('Rota 1 · 1 entrega')
    r = cli.post(_url(ce, f'entregas/rotas/{r.data["id"]}/iniciar/'))
    assert r.status_code == 200 and r.data['rota']['status'] == 'em_andamento' and r.data['em_preparo'] == 0
    p.refresh_from_db()
    assert p.status == 'out_for_delivery'


def test_entregue_e_nao_entregue_pelo_painel(cli, ce, felipe):
    a, b = _pedido(ce, status='ready'), _pedido(ce, status='ready')
    rota = enviar_rota(ce, felipe, [[a], [b]])
    iniciar_rota(rota)
    p1, p2 = rota.paradas.order_by('ordem')
    r = cli.post(_url(ce, f'entregas/paradas/{p1.pk}/entregue/'))
    assert r.status_code == 200 and r.data['paradas'][0]['status'] == 'entregue'
    assert cli.post(_url(ce, f'entregas/paradas/{p2.pk}/nao-entregue/'), {'motivo': ''}, format='json').status_code == 400
    r = cli.post(_url(ce, f'entregas/paradas/{p2.pk}/nao-entregue/'), {'motivo': 'Fechado'}, format='json')
    assert r.status_code == 200 and r.data['status'] == 'concluida'


def test_tirar_parada_pelo_painel(cli, ce, felipe):
    a, b = _pedido(ce, status='ready'), _pedido(ce, status='ready')
    rota = enviar_rota(ce, felipe, [[a], [b]])
    assert cli.delete(_url(ce, f'entregas/paradas/{rota.paradas.get(ordem=1).pk}/')).status_code == 204
    assert rota.paradas.count() == 1


def test_editar_e_cancelar(cli, ce, felipe, guilhermy):
    p = _pedido(ce, status='ready')
    rota = enviar_rota(ce, felipe, [[p]])
    r = cli.patch(_url(ce, f'entregas/rotas/{rota.pk}/'), {'entregador': str(guilhermy.pk)}, format='json')
    assert r.status_code == 200 and r.data['entregador']['nome'] == 'Guilhermy'
    r = cli.post(_url(ce, f'entregas/rotas/{rota.pk}/cancelar/'))
    assert r.status_code == 200 and r.data['status'] == 'cancelada'


def test_editar_rota_na_rua_e_400(cli, rota_na_rua):
    r = cli.patch(_url(rota_na_rua.loja, f'entregas/rotas/{rota_na_rua.pk}/'),
                  {'entregador': str(rota_na_rua.entregador.pk)}, format='json')
    assert (r.status_code, r.data['detail']) == (400, 'A rota já saiu.')


def test_rota_de_outra_casa_e_404(cli, ce, vizinha):
    alheio = Entregador.objects.create(store=vizinha, nome='Alheio', telefone='63977770000')
    rota = enviar_rota(vizinha, alheio, [[_pedido(vizinha, status='ready')]])
    assert cli.post(_url(ce, f'entregas/rotas/{rota.pk}/cancelar/')).status_code == 404


def test_turno(cli, ce, felipe):
    r = cli.post(_url(ce, f'entregadores/{felipe.pk}/turno/'), {'no_turno': False}, format='json')
    felipe.refresh_from_db()
    assert r.status_code == 200 and r.data['no_turno'] is False and felipe.no_turno is False


def test_turno_sem_booleano_e_400(cli, ce, felipe):
    assert cli.post(_url(ce, f'entregadores/{felipe.pk}/turno/'), {'no_turno': 'sim'}, format='json').status_code == 400


def test_turno_de_entregador_alheio_e_404(cli, ce, vizinha):
    alheio = Entregador.objects.create(store=vizinha, nome='Alheio', telefone='63977770000')
    r = cli.post(_url(ce, f'entregadores/{alheio.pk}/turno/'), {'no_turno': True}, format='json')
    assert r.status_code == 404


def test_amanha_nao_envia(cli, ce):
    assert cli.get(_url(ce, 'entregas/?dia=amanha')).data['pode_enviar'] is False


def test_recomendar_forca_o_calculo(cli, ce):
    with patch('apps.entregas.api.loja.recomendar', return_value={'rotas': []}) as rec:
        r = cli.post(_url(ce, 'entregas/recomendar/'), {'dia': 'hoje'}, format='json')
    assert r.status_code == 200 and rec.call_args.kwargs['forcar'] is True


def test_previa(cli, ce):
    p = _pedido(ce, status='ready')
    r = cli.post(_url(ce, 'entregas/previa/'), {'paradas': [[str(p.pk)]]}, format='json')
    assert r.status_code == 200 and r.data['paradas'][0]['pedidos'] == [str(p.pk)]


def test_get_nao_cresce_com_as_rotas(cli, ce, felipe):
    url = _url(ce, 'entregas/?dia=hoje')
    enviar_rota(ce, felipe, [[_pedido(ce, status='ready')], [_pedido(ce, status='ready')]])
    cli.get(url)
    with CaptureQueriesContext(connection) as uma:
        cli.get(url)
    for _ in range(2):
        enviar_rota(ce, felipe, [[_pedido(ce, status='ready')], [_pedido(ce, status='ready')]])
    cli.get(url)
    with CaptureQueriesContext(connection) as tres:
        cli.get(url)
    assert Rota.objects.count() == 3 and len(tres) == len(uma)
