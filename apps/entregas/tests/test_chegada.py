"""O GPS do entregador manda na chegada (14/12).

Dono: "não é pro entregador marcar cheguei, é de acordo com a localização do
entregador com a localização da entrega — é automático tipo 99Food".

E no mesmo dia: Guilhermy marcou a Nair (Colégio Marista) e, 32 s depois, a
Elinete — a 2,7 km dali. Ela recebeu "Bom apetite! Recebeu certinho?" sem ter
recebido, e o cartão na entrega virou "pago". O app agora ouve do servidor
"você está longe" antes de marcar.
"""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest
from django.utils import timezone

from rest_framework.test import APIClient

from apps.entregas.services import chegada
from apps.entregas.services.acesso import entrar_com_codigo, gerar_codigo_app
from apps.entregas.services.andamento import Longe, iniciar_rota, marcar_entregue, registrar_posicao
from apps.entregas.services.fluxo import enviar_rota
from apps.entregas.tests.util import _pedido
from apps.stores.models import StoreOrder

pytestmark = pytest.mark.django_db

#: ~0,001° de latitude = 111 m.
GRAU_M = 111_000


def _na_rua(loja, entregador, *grupos):
    rota = enviar_rota(loja, entregador, [list(g) for g in grupos])
    iniciar_rota(rota)
    rota.refresh_from_db()
    return rota


def _onde(parada, metros_ao_norte=0, precisao=8, ha_s=0):
    return dict(lat=float(parada.lat) + metros_ao_norte / GRAU_M, lng=float(parada.lng), precisao_m=precisao,
                em=timezone.now() - timedelta(seconds=ha_s))


APP = '/api/v1/entregador/'


@pytest.fixture
def app():
    return APIClient()


@pytest.fixture
def token_de():
    return lambda entregador: entrar_com_codigo(gerar_codigo_app(entregador)[0])[1]


def _h(token):
    return {'HTTP_AUTHORIZATION': f'Entregador {token}'}


@pytest.fixture
def aviso(monkeypatch):
    tarefa = Mock()
    monkeypatch.setattr('apps.entregas.tasks.avisar_que_o_entregador_esta_chegando.delay', tarefa)
    return tarefa


def _andar(rota, django_capture_on_commit_callbacks, **posicao):
    registrar_posicao(rota, **posicao)
    with django_capture_on_commit_callbacks(execute=True):
        chegada.avisar_se_chegando(rota)


# ── Aviso automático de chegada ────────────────────────────────────────────


def test_perto_da_proxima_parada_avisa_o_cliente_uma_vez(ce, felipe, aviso, django_capture_on_commit_callbacks):
    pedido = _pedido(ce, status='ready')
    rota = _na_rua(ce, felipe, [pedido])
    parada = rota.paradas.get()

    _andar(rota, django_capture_on_commit_callbacks, **_onde(parada, metros_ao_norte=900))
    aviso.assert_not_called()

    _andar(rota, django_capture_on_commit_callbacks, **_onde(parada, metros_ao_norte=250))
    aviso.assert_called_once_with(str(pedido.pk))

    _andar(rota, django_capture_on_commit_callbacks, **_onde(parada, metros_ao_norte=40))
    aviso.assert_called_once()  # não repete na mesma entrega


def test_gps_impreciso_nao_avisa(ce, felipe, aviso, django_capture_on_commit_callbacks):
    rota = _na_rua(ce, felipe, [_pedido(ce, status='ready')])
    _andar(rota, django_capture_on_commit_callbacks, **_onde(rota.paradas.get(), metros_ao_norte=50, precisao=400))
    aviso.assert_not_called()


def test_so_a_proxima_parada_da_ordem_e_avisada(ce, felipe, aviso, django_capture_on_commit_callbacks):
    """Passar perto da 2ª a caminho da 1ª não avisa a 2ª antes da hora."""
    primeira = _pedido(ce, status='ready')
    segunda = _pedido(ce, status='ready', delivery_lat=primeira.delivery_lat - Decimal('0.03'))  # ~3 km
    rota = _na_rua(ce, felipe, [primeira], [segunda])
    p1, p2 = rota.paradas.order_by('ordem')
    _andar(rota, django_capture_on_commit_callbacks, **_onde(p2, metros_ao_norte=30))
    aviso.assert_not_called()

    marcar_entregue(p1)
    rota.refresh_from_db()
    _andar(rota, django_capture_on_commit_callbacks, **_onde(p2, metros_ao_norte=30, ha_s=-1))
    aviso.assert_called_once_with(str(p2.pedidos.get().pk))


def test_pedido_do_ifood_nao_recebe_nosso_aviso(ce, felipe, aviso, django_capture_on_commit_callbacks):
    rota = _na_rua(ce, felipe, [_pedido(ce, status='ready', source='ifood')])
    _andar(rota, django_capture_on_commit_callbacks, **_onde(rota.paradas.get(), metros_ao_norte=50))
    aviso.assert_not_called()


def test_tarefa_manda_o_texto_no_jeito_do_dono(ce, monkeypatch):
    pedido = _pedido(ce, status='out_for_delivery', customer_name='Elinete Souza')
    enviados = []
    monkeypatch.setattr('apps.entregas.tasks._conta_da_loja', lambda loja: object())
    monkeypatch.setattr('apps.automation.mensageiro.enviar_texto',
                        lambda conta, destino, texto, **kw: enviados.append((destino, texto, kw)) or object())
    from apps.entregas.tasks import avisar_que_o_entregador_esta_chegando
    avisar_que_o_entregador_esta_chegando(str(pedido.pk))

    assert len(enviados) == 1
    destino, texto, kw = enviados[0]
    assert destino.endswith(pedido.customer_phone[-8:])
    assert texto.startswith('Oii Elinete!') and 'chegando' in texto
    assert kw['evento'] == 'order_arriving'


@pytest.mark.parametrize('status', ['delivered', 'cancelled'])
def test_tarefa_nao_avisa_pedido_que_ja_acabou(ce, monkeypatch, status):
    pedido = _pedido(ce, status=status)
    enviar = Mock()
    monkeypatch.setattr('apps.entregas.tasks._conta_da_loja', lambda loja: object())
    monkeypatch.setattr('apps.automation.mensageiro.enviar_texto', enviar)
    from apps.entregas.tasks import avisar_que_o_entregador_esta_chegando
    avisar_que_o_entregador_esta_chegando(str(pedido.pk))
    enviar.assert_not_called()


# ── "Entreguei" longe do endereço ─────────────────────────────────────────


def test_entreguei_a_2_7_km_do_endereco_e_recusado(ce, guilhermy):
    pedido = _pedido(ce, status='ready')
    rota = _na_rua(ce, guilhermy, [pedido])
    parada = rota.paradas.get()
    registrar_posicao(rota, **_onde(parada, metros_ao_norte=2700))

    with pytest.raises(Longe) as erro:
        marcar_entregue(parada, conferir_distancia=True)
    assert 2600 <= erro.value.distancia_m <= 2800
    pedido.refresh_from_db()
    assert pedido.status == 'out_for_delivery' and pedido.payment_status == 'pending'


def test_mesmo_longe_marca_e_guarda_a_distancia(ce, guilhermy):
    pedido = _pedido(ce, status='ready')
    rota = _na_rua(ce, guilhermy, [pedido])
    parada = rota.paradas.get()
    registrar_posicao(rota, **_onde(parada, metros_ao_norte=2700))

    marcar_entregue(parada, conferir_distancia=False)
    pedido.refresh_from_db()
    assert pedido.status == 'delivered'
    assert 2600 <= pedido.metadata['entregue_longe_m'] <= 2800


@pytest.mark.parametrize('posicao', [
    {'metros_ao_norte': 120},                       # na porta (pino nunca é exato)
    {'metros_ao_norte': 2700, 'ha_s': 600},          # GPS velho não acusa ninguém
    {'metros_ao_norte': 2700, 'precisao': 900},      # GPS sem precisão também não
])
def test_perto_ou_sem_gps_confiavel_marca_normal(ce, guilhermy, posicao):
    pedido = _pedido(ce, status='ready')
    rota = _na_rua(ce, guilhermy, [pedido])
    parada = rota.paradas.get()
    registrar_posicao(rota, **_onde(parada, **posicao))
    marcar_entregue(parada, conferir_distancia=True)
    pedido.refresh_from_db()
    assert pedido.status == 'delivered' and 'entregue_longe_m' not in (pedido.metadata or {})


def test_sem_gps_marca_normal(ce, guilhermy):
    pedido = _pedido(ce, status='ready')
    rota = _na_rua(ce, guilhermy, [pedido])
    marcar_entregue(rota.paradas.get(), conferir_distancia=True)
    assert StoreOrder.objects.get(pk=pedido.pk).status == 'delivered'


def test_api_responde_409_longe_e_aceita_mesmo_longe(app, ce, guilhermy, token_de):
    pedido = _pedido(ce, status='ready')
    rota = _na_rua(ce, guilhermy, [pedido])
    parada = rota.paradas.get()
    registrar_posicao(rota, **_onde(parada, metros_ao_norte=2700))
    t = token_de(guilhermy)

    r = app.post(APP + f'paradas/{parada.pk}/entregue/', **_h(t))
    assert r.status_code == 409
    assert r.data['codigo'] == 'longe' and 2600 <= r.data['distancia_m'] <= 2800
    assert '2,7 km' in r.data['detail']
    assert StoreOrder.objects.get(pk=pedido.pk).status == 'out_for_delivery'

    r = app.post(APP + f'paradas/{parada.pk}/entregue/', {'mesmo_longe': True}, format='json', **_h(t))
    assert r.status_code == 200
    assert StoreOrder.objects.get(pk=pedido.pk).status == 'delivered'


def test_api_posicao_perto_dispara_o_aviso(app, ce, felipe, token_de, aviso, django_capture_on_commit_callbacks):
    pedido = _pedido(ce, status='ready')
    rota = _na_rua(ce, felipe, [pedido])
    corpo = {**_onde(rota.paradas.get(), metros_ao_norte=100)}
    corpo['em'] = corpo['em'].isoformat()
    with django_capture_on_commit_callbacks(execute=True):
        r = app.post(APP + 'posicao/', corpo, format='json', **_h(token_de(felipe)))
    assert r.status_code == 204
    aviso.assert_called_once_with(str(pedido.pk))


def test_painel_marca_entregue_de_qualquer_lugar(ce, guilhermy):
    """A trava é do toque do entregador; o dono no painel corrige o que quiser."""
    pedido = _pedido(ce, status='ready')
    rota = _na_rua(ce, guilhermy, [pedido])
    parada = rota.paradas.get()
    registrar_posicao(rota, **_onde(parada, metros_ao_norte=2700))
    marcar_entregue(parada)
    assert StoreOrder.objects.get(pk=pedido.pk).status == 'delivered'
