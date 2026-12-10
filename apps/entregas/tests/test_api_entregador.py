import re
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from apps.entregas.services.acesso import entrar_com_codigo, entregador_do_token, gerar_codigo_app
from apps.entregas.services.andamento import iniciar_rota
from apps.entregas.services.fluxo import enviar_rota
from apps.entregas.tests.util import _pedido
from apps.stores.models import Entregador

pytestmark = pytest.mark.django_db

APP = '/api/v1/entregador/'


@pytest.fixture
def app():
    return APIClient()


@pytest.fixture
def cli_dono(ce):
    c = APIClient()
    c.force_authenticate(ce.owner)
    return c


@pytest.fixture
def dono_token(ce):
    return Token.objects.create(user=ce.owner).key


@pytest.fixture
def token_de():
    def _token(entregador):
        codigo, _ = gerar_codigo_app(entregador)
        return entrar_com_codigo(codigo)[1]
    return _token


def _na_rua(loja, entregador, *grupos):
    rota = enviar_rota(loja, entregador, [list(g) for g in grupos] or [[_pedido(loja, status='ready')]])
    iniciar_rota(rota)
    rota.refresh_from_db()
    return rota


@pytest.fixture
def rota_na_rua(ce, felipe):
    return _na_rua(ce, felipe)


@pytest.fixture
def rota_na_rua_de_guilhermy(ce, guilhermy):
    return _na_rua(ce, guilhermy)


def _h(token):
    return {'HTTP_AUTHORIZATION': f'Entregador {token}'}


def test_codigo_entra_de_novo_enquanto_vale(cli_dono, app, ce, felipe):
    """10/12: o entregador saiu do app (reinstalou, tocou em Sair) e o mesmo
    código não servia mais — o dono tinha de gerar outro a cada vez. Agora o
    código vale os 30 min inteiros; entrar de novo ainda derruba o celular anterior."""
    r = cli_dono.post(f'/api/v1/stores/{ce.slug}/entregadores/{felipe.pk}/codigo-app/')
    codigo = r.data['codigo']
    assert re.fullmatch(r'\d{6}', codigo) and r.data['expira_em']
    r = app.post(APP + 'entrar/', {'codigo': codigo}, format='json')
    assert r.status_code == 200 and r.data['entregador']['nome'] == 'Felipe' and r.data['loja']['nome'] == ce.name
    primeiro = r.data['token']
    r = app.post(APP + 'entrar/', {'codigo': codigo}, format='json')
    assert r.status_code == 200
    assert entregador_do_token(primeiro) is None and entregador_do_token(r.data['token']) == felipe


def test_codigo_novo_mata_o_anterior(app, felipe):
    velho, _ = gerar_codigo_app(felipe)
    novo, _ = gerar_codigo_app(felipe)
    if velho != novo:
        assert app.post(APP + 'entrar/', {'codigo': velho}, format='json').status_code == 400
    assert app.post(APP + 'entrar/', {'codigo': novo}, format='json').status_code == 200


def test_codigo_vencido(app, felipe):
    codigo, _ = gerar_codigo_app(felipe)
    Entregador.objects.filter(pk=felipe.pk).update(codigo_app_expira=timezone.now() - timedelta(seconds=1))
    r = app.post(APP + 'entrar/', {'codigo': codigo}, format='json')
    assert (r.status_code, r.data['detail']) == (400, 'Código inválido ou vencido.')


def test_codigo_de_outra_casa_nao_e_gerado_pelo_dono(cli_dono, vizinha):
    alheio = Entregador.objects.create(store=vizinha, nome='Alheio', telefone='63977770000')
    assert cli_dono.post(f'/api/v1/stores/{vizinha.slug}/entregadores/{alheio.pk}/codigo-app/').status_code == 404


def test_entrar_de_novo_derruba_o_celular_antigo(felipe, token_de):
    antigo = token_de(felipe)
    novo = token_de(felipe)
    assert entregador_do_token(antigo) is None and entregador_do_token(novo) == felipe


def test_ultimo_acesso_nao_grava_a_cada_chamada(felipe, token_de):
    t = token_de(felipe)
    antes = timezone.now() - timedelta(minutes=1)
    Entregador.objects.filter(pk=felipe.pk).update(app_ultimo_acesso=antes)
    entregador_do_token(t)
    assert Entregador.objects.get(pk=felipe.pk).app_ultimo_acesso == antes
    Entregador.objects.filter(pk=felipe.pk).update(app_ultimo_acesso=antes - timedelta(minutes=10))
    entregador_do_token(t)
    assert Entregador.objects.get(pk=felipe.pk).app_ultimo_acesso > antes


def test_sem_token_e_401_e_token_de_usuario_nao_serve(app, dono_token):
    assert app.get(APP + 'rotas/').status_code == 401
    assert app.get(APP + 'rotas/', HTTP_AUTHORIZATION=f'Token {dono_token}').status_code == 401


def test_token_errado_e_401(app):
    assert app.get(APP + 'rotas/', **_h('nao-existe')).status_code == 401


def test_entregador_desligado_perde_o_acesso(app, felipe, token_de):
    t = token_de(felipe)
    Entregador.objects.filter(pk=felipe.pk).update(is_active=False)
    assert app.get(APP + 'rotas/', **_h(t)).status_code == 401


def test_ve_as_rotas_dos_dois_cadastros_e_nao_as_dos_outros(app, ce, agriao, token_de):
    g_ce = Entregador.objects.create(store=ce, nome='Guilhermy', telefone='63999990000')
    g_ag = Entregador.objects.create(store=agriao, nome='Guilhermy', telefone='63999990000')
    felipe = Entregador.objects.create(store=ce, nome='Felipe', telefone='63988880000')
    r1 = enviar_rota(ce, g_ag, [[_pedido(agriao, status='ready', delivery_notes='Portão azul')]])
    enviar_rota(ce, felipe, [[_pedido(ce, status='ready')]])
    rotas = app.get(APP + 'rotas/', **_h(token_de(g_ce))).data['rotas']
    assert [r['id'] for r in rotas] == [str(r1.pk)]
    parada = rotas[0]['paradas'][0]
    pedido = parada['pedidos'][0]
    assert set(pedido) == {'id', 'marca', 'cliente', 'telefone', 'cobranca', 'em_preparo'}
    assert parada['referencia'] == 'Portão azul' and rotas[0]['origem']['nome'] == ce.name
    assert pedido['marca']['nome'] == 'Agrião Comida Saudável'


def test_iniciar_entregar_e_nao_entregar_pelo_app(app, ce, felipe, token_de):
    a, b = _pedido(ce, status='ready'), _pedido(ce, status='preparing')
    rota = enviar_rota(ce, felipe, [[a], [b]])
    t = token_de(felipe)
    r = app.post(APP + f'rotas/{rota.pk}/iniciar/', **_h(t))
    assert r.status_code == 200 and r.data['rota']['status'] == 'em_andamento' and r.data['em_preparo'] == 1
    p1, p2 = rota.paradas.order_by('ordem')
    r = app.post(APP + f'paradas/{p1.pk}/entregue/', **_h(t))
    assert r.status_code == 200 and r.data['rota']['paradas'][0]['status'] == 'entregue'
    assert app.post(APP + f'paradas/{p2.pk}/nao-entregue/', {'motivo': ''}, format='json', **_h(t)).status_code == 400
    r = app.post(APP + f'paradas/{p2.pk}/nao-entregue/', {'motivo': 'Fechado'}, format='json', **_h(t))
    assert r.status_code == 200 and r.data['rota']['status'] == 'concluida'


def test_parada_de_outro_entregador_e_404(app, token_de, felipe, rota_na_rua_de_guilhermy):
    parada = rota_na_rua_de_guilhermy.paradas.first()
    assert app.post(APP + f'paradas/{parada.pk}/entregue/', **_h(token_de(felipe))).status_code == 404


def test_rota_de_outro_entregador_e_404(app, ce, guilhermy, felipe, token_de):
    rota = enviar_rota(ce, guilhermy, [[_pedido(ce, status='ready')]])
    assert app.post(APP + f'rotas/{rota.pk}/iniciar/', **_h(token_de(felipe))).status_code == 404


def test_posicao_409_sem_rota_na_rua(app, felipe, token_de):
    r = app.post(APP + 'posicao/', {'lat': -10.2, 'lng': -48.3, 'precisao_m': 8, 'em': timezone.now().isoformat()},
                 format='json', **_h(token_de(felipe)))
    assert (r.status_code, r.data['detail']) == (409, 'Nenhuma rota em andamento.')


def test_posicao_grava_na_rota_na_rua(app, token_de, rota_na_rua):
    r = app.post(APP + 'posicao/', {'lat': -10.21, 'lng': -48.31, 'precisao_m': 8, 'em': timezone.now().isoformat()},
                 format='json', **_h(token_de(rota_na_rua.entregador)))
    rota_na_rua.refresh_from_db()
    assert r.status_code == 204 and float(rota_na_rua.pos_lat) == -10.21


@pytest.mark.parametrize('corpo', [
    {'lat': -91, 'lng': -48.3, 'em': '2026-12-09T12:00:00-03:00'},
    {'lat': -10.2, 'lng': 181, 'em': '2026-12-09T12:00:00-03:00'},
    {'lat': -10.2, 'lng': -48.3},
    {'lat': -10.2, 'lng': -48.3, 'em': 'ontem'},
])
def test_posicao_invalida_e_400(app, token_de, rota_na_rua, corpo):
    assert app.post(APP + 'posicao/', corpo, format='json', **_h(token_de(rota_na_rua.entregador))).status_code == 400


def test_forca_bruta_no_codigo_e_barrada(app):
    for _ in range(10):
        app.post(APP + 'entrar/', {'codigo': '000000'}, format='json')
    assert app.post(APP + 'entrar/', {'codigo': '000000'}, format='json').status_code == 429
