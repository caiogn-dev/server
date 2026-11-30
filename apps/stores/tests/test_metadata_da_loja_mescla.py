"""PATCH de metadata da loja MESCLA, não substitui.

Auditoria 27/10 + varredura 30/11: 10+ telas do painel mandavam o metadata
inteiro de uma cópia velha; salvar a Promoção apagava o que a Fidelidade
tinha acabado de gravar. Agora cada tela manda só a sua chave e o servidor
mescla por cima do que está no banco. `null` apaga a chave.
"""
import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from apps.stores.models import Store

User = get_user_model()


@pytest.fixture
def dono(db):
    return User.objects.create_user(username='dono-meta', password='x')


@pytest.fixture
def loja(dono):
    return Store.objects.create(
        owner=dono, name='Loja Meta', slug='loja-meta', store_type='food', status='active',
        metadata={'fidelidade': {'meta': 10}, 'promo': {'ativo': True}, 'raio': 5},
    )


@pytest.fixture
def api(dono):
    c = APIClient()
    c.force_authenticate(user=dono)
    return c


def _patch(api, loja, metadata):
    return api.patch(f'/api/v1/stores/stores/{loja.id}/', {'metadata': metadata}, format='json')


@pytest.mark.django_db
class TestMescla:
    def test_chave_nova_nao_apaga_as_outras(self, api, loja):
        r = _patch(api, loja, {'recuperador': {'ativo': True}})
        assert r.status_code == 200, r.content
        loja.refresh_from_db()
        assert loja.metadata == {
            'fidelidade': {'meta': 10}, 'promo': {'ativo': True}, 'raio': 5,
            'recuperador': {'ativo': True},
        }

    def test_troca_so_a_chave_mandada(self, api, loja):
        _patch(api, loja, {'promo': {'ativo': False}})
        loja.refresh_from_db()
        assert loja.metadata['promo'] == {'ativo': False}
        assert loja.metadata['fidelidade'] == {'meta': 10}

    def test_null_apaga_a_chave(self, api, loja):
        _patch(api, loja, {'raio': None})
        loja.refresh_from_db()
        assert 'raio' not in loja.metadata

    def test_mescla_por_cima_do_banco_nao_da_copia_do_serializer(self, api, loja):
        # Outra tela gravou depois que esta abriu.
        Store.objects.filter(id=loja.id).update(metadata={**loja.metadata, 'fatos': ['abre 11h']})
        _patch(api, loja, {'promo': {'ativo': False}})
        loja.refresh_from_db()
        assert loja.metadata['fatos'] == ['abre 11h']
