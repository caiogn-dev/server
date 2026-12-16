"""Boas-vindas do cadastro saem SÓ em nome da loja onde a pessoa se cadastrou.

Antes, cadastro sem `store_slug` (ou com slug de loja que não existe) caía na
loja 'pastita' e, sem ela, na primeira loja ativa: o cliente da Cê recebia o
e-mail de boas-vindas de outra marca. Sem loja conhecida, não sai e-mail.
"""
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model

from apps.core.auth_views import RegisterView
from apps.stores.models import Store

pytestmark = pytest.mark.django_db

ALVO = 'apps.marketing.services.email_automation_service.email_automation_service.on_new_user'


@pytest.fixture
def lojas(django_user_model):
    dono = django_user_model.objects.create_user(username='dono-bv', email='dono-bv@exemplo.invalid', password='x')
    pastita = Store.objects.create(name='Pastita', slug='pastita', owner=dono, status='active')
    ce = Store.objects.create(name='Cê Saladas', slug='ce-saladas-bv', owner=dono, status='active')
    return pastita, ce


@pytest.fixture
def pessoa():
    return get_user_model().objects.create_user(
        username='cliente-bv', email='cliente-bv@exemplo.invalid', password='x', first_name='Ana',
    )


def test_com_a_loja_certa_sai_em_nome_dela(lojas, pessoa):
    _, ce = lojas
    with patch(ALVO, return_value={}) as enviar:
        RegisterView()._trigger_new_user_automation(pessoa, ce.slug)
    enviar.assert_called_once()
    assert enviar.call_args.kwargs['store_id'] == str(ce.id)


@pytest.mark.parametrize('slug', [None, '', 'loja-que-nao-existe'])
def test_sem_loja_conhecida_nao_manda_em_nome_de_outra(lojas, pessoa, slug):
    with patch(ALVO, return_value={}) as enviar:
        RegisterView()._trigger_new_user_automation(pessoa, slug)
    enviar.assert_not_called()
