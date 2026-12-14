""""Saiu para entrega" leva o link do pedido — é por ele que o cliente vê o entregador.

11/12/2026, dono: "e como o cliente ia ver o entregador?". A página do pedido
já mostra "Saiu com Felipe · 2 entregas antes da sua" e o mapa quando é a vez
dele (web c100e91), mas o aviso de WhatsApp que chega na hora em que o
entregador sai ("Pedido #… a caminho! 📍 endereço") não tinha link nenhum:
só via o entregador quem ainda estava com a página aberta desde o pagamento.

Regra: no aviso de SAIU PARA ENTREGA vai o link da página do pedido. Se o
dono já pôs `{link_do_pedido}` no texto, ele sai onde o dono pôs, uma vez só.
Os outros avisos não ganham link.
"""
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache

from apps.automation.models import AutoMessage, CompanyProfile
from apps.automation.services.automation_service import AutomationService
from apps.automation.textos_de_aviso import variaveis_do_pedido
from apps.stores.models import Store, StoreOrder
from apps.whatsapp.models import WhatsAppAccount
from apps.whatsapp.tasks import automation_tasks

TEXTO = 'apps.whatsapp.services.whatsapp_api_service.WhatsAppAPIService.send_text_message'
JANELA = 'apps.automation.mensageiro.janela.aberta'
OK = {'messages': [{'id': 'wamid.aviso-link'}]}


@pytest.fixture(autouse=True)
def _limpo():
    cache.clear()
    with patch('apps.whatsapp.services.whatsapp_api_service.WhatsAppAPIService.__init__', return_value=None):
        yield
    cache.clear()


@pytest.fixture
def loja(db):
    dono = get_user_model().objects.create_user(username='dono-aviso-link', password='x')
    conta = WhatsAppAccount.objects.create(
        name='Conta Link', phone_number_id='pn-link', waba_id='wa-link',
        phone_number='+5563900000092', display_phone_number='+5563900000092',
        access_token_encrypted='x', webhook_verify_token='x', owner=dono,
        status=WhatsAppAccount.AccountStatus.ACTIVE,
    )
    loja = Store.objects.create(owner=dono, name='Cê Saladas', slug='loja-aviso-link', whatsapp_account=conta)
    perfil, _ = CompanyProfile.objects.get_or_create(store=loja)
    perfil.account = conta
    perfil.save()
    AutoMessage.objects.filter(company=perfil).delete()
    AutomationService().ensure_auto_messages(perfil)
    return loja


def _pedido(loja, **extra):
    dados = dict(
        store=loja, total=Decimal('71.98'), subtotal=Decimal('71.98'),
        status='preparing', payment_status='paid', payment_method='pix',
        customer_name='Elinete Souza', customer_phone='63981039494',
        delivery_method='delivery',
        delivery_address={'street': 'Quadra 104 Norte', 'number': '10', 'city': 'Palmas'},
    )
    dados.update(extra)
    return StoreOrder.objects.create(**dados)


def _texto_enviado(pedido, status):
    with patch(JANELA, return_value=True), patch(TEXTO, return_value=OK) as envio:
        automation_tasks.notify_order_status_change.apply(args=[str(pedido.id), status])
    envio.assert_called_once()
    return envio.call_args.kwargs.get('text') or envio.call_args.args[1]


def _link(pedido):
    return f'https://cardapidex.com.br/{pedido.store.slug}/orders/{pedido.access_token}'


@pytest.mark.django_db
def test_saiu_para_entrega_leva_o_link_do_pedido(loja):
    pedido = _pedido(loja)
    texto = _texto_enviado(pedido, 'out_for_delivery')

    assert pedido.access_token
    assert _link(pedido) in texto
    assert 'saiu pra entrega' in texto  # o texto do dono continua lá


@pytest.mark.django_db
def test_dono_que_pos_o_link_no_texto_recebe_uma_vez_so(loja):
    AutoMessage.objects.filter(company__store=loja, event_type='order_out_for_delivery').update(
        message_text='Saiu! Veja onde está: {link_do_pedido}\nObrigado',
    )
    pedido = _pedido(loja)
    texto = _texto_enviado(pedido, 'out_for_delivery')

    assert texto.count(_link(pedido)) == 1
    assert texto.startswith(f'Saiu! Veja onde está: {_link(pedido)}')


@pytest.mark.django_db
def test_outros_avisos_nao_ganham_link(loja):
    pedido = _pedido(loja, prep_minutes=30)
    texto = _texto_enviado(pedido, 'preparing')

    assert '/orders/' not in texto


@pytest.mark.django_db
def test_variavel_do_link_existe_para_o_painel(loja):
    pedido = _pedido(loja)
    assert variaveis_do_pedido(pedido)['link_do_pedido'] == _link(pedido)
