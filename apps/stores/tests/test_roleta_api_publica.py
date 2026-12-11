"""API pública da roleta de descontos (11/12): app-config, girar e vista."""
import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from apps.stores.models import RoletaVista, Store, StoreCoupon
from apps.stores.services.roleta_config import salvar_config

PREMIO = {'id': 'p10', 'tipo': 'percentual', 'valor': 10, 'texto_fatia': '10% OFF', 'pedido_minimo': 40,
          'peso': 7, 'ativo': True}


@pytest.fixture(autouse=True)
def _limpa_limites():
    # O giro tem limite próprio por IP (10/hora): sem limpar, os testes do
    # arquivo se somariam no mesmo balde.
    from django.core.cache import cache
    cache.clear()


@pytest.fixture
def loja(db):
    dono = get_user_model().objects.create_user(username='dono_roleta_api', password='x')
    loja = Store.objects.create(owner=dono, name='Loja API', slug='loja-roleta-api', status='active',
                                whatsapp_number='(63) 99211-7790')
    salvar_config(loja, {'ativo': True, 'premios': [PREMIO]})
    return loja


def _girar(loja, telefone='(63) 99999-6719', dispositivo='dev-1'):
    return APIClient().post(f'/api/v1/stores/{loja.slug}/roleta/girar/',
                            {'telefone': telefone, 'dispositivo': dispositivo}, format='json')


def test_app_config_traz_roleta_sem_peso(loja):
    r = APIClient().get(f'/api/v1/stores/{loja.slug}/app-config/')
    assert r.status_code == 200
    roleta = r.json()['roleta']
    assert roleta['fatias'] == [{'id': 'p10', 'texto': '10% OFF'}]
    assert roleta['whatsapp'] == '5563992117790'
    assert 'peso' not in str(roleta)


def test_app_config_roleta_desligada_e_null(loja):
    salvar_config(loja, {'ativo': False})
    assert APIClient().get(f'/api/v1/stores/{loja.slug}/app-config/').json()['roleta'] is None


def test_girar_devolve_cupom_e_whatsapp(loja):
    r = _girar(loja)
    assert r.status_code == 200, r.content
    corpo = r.json()
    assert corpo['fatia'] == 'p10'
    assert corpo['cupom']['codigo'].startswith('RODA-')
    assert corpo['cupom']['resumo'] == '10% OFF a partir de R$ 40,00'
    assert corpo['whatsapp'] == '5563992117790'


def test_segundo_giro_409_com_o_mesmo_cupom(loja):
    codigo = _girar(loja).json()['cupom']['codigo']
    r = _girar(loja)
    assert r.status_code == 409
    assert r.json()['motivo'] == 'ja_girou'
    assert r.json()['cupom']['codigo'] == codigo
    assert r.json()['pode_girar_em']


def test_desligada_entre_abrir_e_girar(loja):
    # A janela abriu com a roleta ligada (app-config deixa a loja em cache)...
    assert APIClient().get(f'/api/v1/stores/{loja.slug}/app-config/').json()['roleta'] is not None
    # ...o dono desliga no painel antes do toque em Girar.
    salvar_config(Store.objects.get(pk=loja.pk), {'ativo': False})
    r = _girar(loja)
    assert r.status_code == 400
    assert r.json()['motivo'] == 'roleta_desligada'
    assert StoreCoupon.objects.filter(store=loja).count() == 0
    assert APIClient().get(f'/api/v1/stores/{loja.slug}/app-config/').json()['roleta'] is None


def test_telefone_invalido_400(loja):
    r = _girar(loja, telefone='123')
    assert r.status_code == 400 and r.json()['motivo'] == 'telefone_invalido'


def test_vista_soma_um(loja):
    r = APIClient().post(f'/api/v1/stores/{loja.slug}/roleta/vista/')
    assert r.status_code == 204
    assert RoletaVista.objects.get(store=loja).total == 1


def test_vista_com_roleta_desligada_nao_conta(loja):
    salvar_config(loja, {'ativo': False})
    assert APIClient().post(f'/api/v1/stores/{loja.slug}/roleta/vista/').status_code == 204
    assert not RoletaVista.objects.filter(store=loja).exists()


def test_loja_inexistente_404(db):
    assert APIClient().post('/api/v1/stores/nao-existe/roleta/girar/', {'telefone': '63999996719'},
                            format='json').status_code == 404
