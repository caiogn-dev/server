"""O nome digitado no SITE prevalece sobre o nome do perfil do WhatsApp.

30/11 (Cê): o perfil do WhatsApp dela é "Cacau" e virou o nome do
cadastro. No site ela digita "Maria Clara Souza" em todo pedido, mas o painel
mostrava "Cacau" — parecia outra cliente. Dono: "é o nome que o cliente cadastrou
no WhatsApp, não nosso; caso tenha no site, deixa o do site como prevalente,
pois alguns clientes não colocam o nome verdadeiro no WhatsApp".

Só pedido do site (`source='web'`): o do bot traz o próprio nome do WhatsApp, e
o do painel/iFood/99 traz o que o atendente ou a plataforma digitou.
"""
import pytest
from django.contrib.auth import get_user_model

from apps.stores.models import StoreOrder
from apps.stores.tests.factories import make_store
from apps.users.models import UnifiedUser

TEL = '+5563990000001'


@pytest.fixture
def loja(db):
    return make_store(name='Cê Saladas', city='Palmas', state='TO')


@pytest.fixture
def cliente(db):
    du = get_user_model().objects.create(username='cacau', first_name='Cacau', last_name='')
    return UnifiedUser.objects.create(phone_number=TEL, name='Cacau', django_user=du)


def _pedido(loja, nome, source='web'):
    return StoreOrder.objects.create(
        store=loja, total=40, subtotal=40, status='pending', payment_status='pending',
        payment_method='pix', customer_phone=TEL, customer_name=nome, source=source,
    )


@pytest.mark.django_db
def test_pedido_do_site_troca_o_nome_do_whatsapp(loja, cliente):
    _pedido(loja, 'Maria Clara Souza')
    cliente.refresh_from_db()
    assert cliente.name == 'Maria Clara Souza'
    cliente.django_user.refresh_from_db()
    assert (cliente.django_user.first_name, cliente.django_user.last_name) == ('Maria', 'Clara Souza')


@pytest.mark.django_db
@pytest.mark.parametrize('source', ['whatsapp', 'pdv', 'ifood', '99food'])
def test_outros_canais_nao_mexem_no_nome(loja, cliente, source):
    _pedido(loja, 'Outro Nome', source=source)
    cliente.refresh_from_db()
    assert cliente.name == 'Cacau'


@pytest.mark.django_db
def test_nome_reserva_do_site_nao_apaga_o_nome(loja, cliente):
    _pedido(loja, 'Cliente')
    _pedido(loja, '')
    cliente.refresh_from_db()
    assert cliente.name == 'Cacau'


@pytest.mark.django_db
def test_whatsapp_depois_nao_desfaz_o_nome_do_site(loja, cliente):
    _pedido(loja, 'Maria Clara Souza')
    UnifiedUser._maybe_update(cliente, name='Cacau')
    cliente.refresh_from_db()
    assert cliente.name == 'Maria Clara Souza'
