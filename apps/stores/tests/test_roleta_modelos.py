"""Giros e aparições da roleta de descontos (11/12)."""
import pytest
from django.contrib.auth import get_user_model

from apps.stores.models import RoletaGiro, RoletaVista, Store
from apps.stores.services.roleta_config import salvar_config


@pytest.fixture
def loja(db):
    dono = get_user_model().objects.create_user(username='dono_roleta_mod', password='x')
    return Store.objects.create(owner=dono, name='Loja Giro', slug='loja-roleta-mod', status='active')


def test_vista_soma_no_mesmo_dia(loja):
    RoletaVista.contar(loja)
    RoletaVista.contar(loja)
    assert RoletaVista.objects.filter(store=loja).count() == 1
    assert RoletaVista.objects.get(store=loja).total == 2


def test_giro_guarda_copia_do_premio(loja):
    cfg = salvar_config(loja, {'premios': [{'tipo': 'percentual', 'valor': 10, 'texto_fatia': '10% OFF',
                                            'peso': 1, 'id': 'p1'}]})
    giro = RoletaGiro.objects.create(store=loja, telefone='5563999996719', dispositivo='dev-1',
                                     premio=cfg['premios'][0])
    salvar_config(loja, {'premios': [{'tipo': 'percentual', 'valor': 50, 'texto_fatia': '50% OFF',
                                      'peso': 1, 'id': 'p1'}]})
    giro.refresh_from_db()
    assert giro.premio['valor'] == 10
    assert giro.cupom is None
    assert giro.criado_em is not None
