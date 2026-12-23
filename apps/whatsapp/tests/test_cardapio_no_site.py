"""Cardápio pelo WhatsApp com foto nossa e botão "Ver cardápio" para o site (dono, 23/12).

O catálogo nativo (`catalog_message`) tinha dois defeitos que a API não deixa
consertar: o botão "View catalog" é texto fixo da Meta, em inglês, e a capa é
a miniatura da foto do catálogo do WhatsApp, que saiu "estourada" em todos os
itens. Prévia mandada à Wanny: `cta_url` com a foto da Queridinha em alta e o
botão "Ver cardápio" levando ao site. Dono: "SIM, FICOU BOM COM O DA
QUERIDINHA AGORA, E LEVANDO DIRETO PRO SITE".

Por loja: `Store.metadata['atendimento']['cardapio'] = 'site'` e
`['foto_do_cardapio']` = URL de um JPEG/PNG (o WhatsApp não aceita WebP no
cabeçalho). Quem está montando o pedido aqui e toca em "Adicionar mais" segue
no catálogo do WhatsApp: o carrinho dele está lá.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from apps.stores.services.links_da_vitrine import link_da_vitrine
from apps.whatsapp.intents.detector import IntentType
from apps.whatsapp.intents.handlers.base import HandlerResult
from apps.whatsapp.intents.handlers.catalog import MenuRequestHandler

from .test_bot_flow_streamline import _Base

FOTO = 'https://backend.pastita.com.br/media/stores/whatsapp/ce-saladas-cardapio-1.jpg'


class CardapioNoSiteTest(_Base):

    def _no_site(self, foto=FOTO):
        self.store.metadata = {**(self.store.metadata or {}), 'atendimento': {
            'voz': 'ligado', 'cardapio': 'site', 'foto_do_cardapio': foto,
        }}
        self.store.save(update_fields=['metadata'])
        self.profile.refresh_from_db()

    def _cardapio(self):
        handler = MenuRequestHandler(self.account, self.conversation, self.profile)
        return handler.handle({'intent': IntentType.MENU_REQUEST, 'original_message': 'manda o cardápio'})

    def test_loja_sem_a_opcao_segue_no_catalogo_do_whatsapp(self):
        self.assertEqual(self._cardapio().interactive_type, 'catalog_message')

    def test_loja_no_site_manda_foto_e_botao_ver_cardapio(self):
        self._no_site()
        result = self._cardapio()
        self.assertEqual(result.interactive_type, 'cta_url')
        dados = result.interactive_data
        self.assertEqual(dados['url'], link_da_vitrine(self.store))
        self.assertEqual(dados['display_text'], 'Ver cardápio')
        self.assertEqual(dados['header_image_url'], FOTO)
        self.assertIn('botão', dados['body'])
        self.assertNotIn('http', dados['body'])
        # Canal que só manda texto (ou a Meta recusou): vai o texto com o link.
        self.assertIn(link_da_vitrine(self.store), result.response_text)

    def test_sem_foto_vai_sem_cabecalho(self):
        self._no_site(foto='')
        result = self._cardapio()
        self.assertEqual(result.interactive_type, 'cta_url')
        self.assertIsNone(result.interactive_data['header_image_url'])

    def test_quem_esta_montando_o_pedido_aqui_segue_no_catalogo(self):
        self._no_site()
        result = self._interactive().handle({'reply_id': 'add_more_items', 'reply_title': 'Adicionar mais'})
        self.assertEqual(result.interactive_type, 'catalog_message')

    def test_oi_mais_pedido_cumprimenta_pelo_nome(self):
        from apps.whatsapp.intents.handlers.order import CreateOrderHandler
        self._no_site()
        self.conversation.contact_name = 'Izabel Reis'
        self.conversation.save(update_fields=['contact_name'])
        result = CreateOrderHandler(self.account, self.conversation, self.profile).handle(
            {'intent': IntentType.CREATE_ORDER, 'original_message': 'Ola! Quero fazer um pedido na Cê Saladas.'},
        )
        self.assertEqual(result.interactive_type, 'cta_url')
        self.assertTrue(result.interactive_data['body'].startswith('Oii Izabel, '), result.interactive_data['body'])


def test_handler_result_do_cardapio_no_site():
    r = HandlerResult.cardapio_no_site(body='corpo', url='https://x/loja', foto='https://x/f.jpg')
    assert r.use_interactive is True
    assert r.interactive_type == 'cta_url'
    assert r.interactive_data == {
        'body': 'corpo', 'url': 'https://x/loja', 'display_text': 'Ver cardápio',
        'header_image_url': 'https://x/f.jpg', 'footer': None,
    }
    assert r.response_text == 'corpo\nhttps://x/loja'


def test_api_monta_o_payload_da_cloud_api():
    from apps.whatsapp.services.whatsapp_api_service import WhatsAppAPIService

    api = WhatsAppAPIService.__new__(WhatsAppAPIService)
    api.phone_number_id = 'PH1'
    with patch.object(WhatsAppAPIService, '_make_request', return_value={'messages': [{'id': 'w1'}]}) as req:
        api.send_cta_url(to='5563999999999', body_text='corpo', url='https://x/loja',
                         display_text='Ver cardápio', header_image_url='https://x/f.jpg', reply_to='wamid.X')
    payload = req.call_args.kwargs['data']
    assert payload['type'] == 'interactive'
    assert payload['interactive'] == {
        'type': 'cta_url',
        'header': {'type': 'image', 'image': {'link': 'https://x/f.jpg'}},
        'body': {'text': 'corpo'},
        'action': {'name': 'cta_url', 'parameters': {'display_text': 'Ver cardápio', 'url': 'https://x/loja'}},
    }
    assert payload['context'] == {'message_id': 'wamid.X'}


def test_api_sem_foto_nao_manda_cabecalho_e_corta_o_botao_em_20():
    from apps.whatsapp.services.whatsapp_api_service import WhatsAppAPIService

    api = WhatsAppAPIService.__new__(WhatsAppAPIService)
    api.phone_number_id = 'PH1'
    with patch.object(WhatsAppAPIService, '_make_request', return_value={}) as req:
        api.send_cta_url(to='5563', body_text='corpo', url='https://x', display_text='Ver o cardápio completo da loja')
    inter = req.call_args.kwargs['data']['interactive']
    assert 'header' not in inter
    assert len(inter['action']['parameters']['display_text']) <= 20


def _envio(configura):
    from apps.automation.services.unified_service import ResponseSource, UnifiedResponse
    from apps.whatsapp.services.webhook_service import WebhookService

    resposta = UnifiedResponse(
        content='corpo\nhttps://x/loja', source=ResponseSource.HANDLER,
        interactive_type='cta_url',
        interactive_data={'body': 'corpo', 'url': 'https://x/loja', 'display_text': 'Ver cardápio',
                          'header_image_url': FOTO, 'footer': None},
    )
    event = SimpleNamespace(account=SimpleNamespace(id='acc-1'))
    message = SimpleNamespace(from_number='5563999999999', whatsapp_message_id='wamid.X', id='m1')
    svc = MagicMock()
    configura(svc)
    with patch('apps.whatsapp.services.message_service.MessageService', return_value=svc):
        WebhookService.__new__(WebhookService)._send_unified_interactive(event, message, resposta)
    return svc


def test_webhook_manda_foto_e_botao():
    svc = _envio(lambda s: None)
    svc.send_cta_url.assert_called_once()
    kw = svc.send_cta_url.call_args.kwargs
    assert kw['url'] == 'https://x/loja'
    assert kw['header_image_url'] == FOTO
    assert kw['display_text'] == 'Ver cardápio'
    svc.send_text_message.assert_not_called()


def test_meta_recusou_vai_o_texto_com_o_link():
    def _falha(s):
        s.send_cta_url.side_effect = RuntimeError('(#131009) Parameter value is not valid')
    svc = _envio(_falha)
    svc.send_text_message.assert_called_once()
    assert svc.send_text_message.call_args.kwargs['text'] == 'corpo\nhttps://x/loja'


def test_tela_testar_mostra_o_botao():
    from apps.automation.api.views.unified_views import _acao_do_whatsapp
    assert _acao_do_whatsapp('cta_url', {'display_text': 'Ver cardápio'}) == 'Ver cardápio'
