"""Capa do catálogo do WhatsApp por loja (dono, 23/12).

"No catálogo da Cê Saladas está em inglês, só 'View catalog', e a foto está
horrível, foto de um combo feio."

Medido: o robô mandava `catalog_message` SEM `thumbnail_product_retailer_id`,
e aí a Meta põe na capa a foto do primeiro item do catálogo (o combo). A capa
agora vem da loja: `Store.metadata['atendimento']['capa_do_catalogo']` = SKU
(o "Content ID" do item no catálogo do WhatsApp).

O botão "View catalog" a Meta desenha e não deixa trocar o texto, então a
mensagem não manda mais tocar em "*Ver catálogo*" — manda tocar no botão.

Se a Meta recusar a capa (SKU saiu do catálogo), vai sem capa: cair na lista
de opções por causa da foto seria perder o carrinho nativo.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from apps.whatsapp.intents.detector import IntentType
from apps.whatsapp.intents.handlers.catalog import MenuRequestHandler, capa_do_catalogo

from .test_bot_flow_streamline import _Base


class CapaDoCatalogoTest(_Base):

    def _capa(self, sku):
        self.store.metadata = {**(self.store.metadata or {}), 'atendimento': {'voz': 'ligado', 'capa_do_catalogo': sku}}
        self.store.save(update_fields=['metadata'])
        self.profile.refresh_from_db()

    def _cardapio(self):
        handler = MenuRequestHandler(self.account, self.conversation, self.profile)
        return handler.handle({'intent': IntentType.MENU_REQUEST, 'original_message': 'manda o cardápio'})

    def test_loja_sem_capa_segue_sem_capa(self):
        result = self._cardapio()
        self.assertIsNone(result.interactive_data['thumbnail_product_retailer_id'])

    def test_capa_da_loja_vai_na_mensagem(self):
        self._capa('CS-QUE')
        result = self._cardapio()
        self.assertEqual(result.interactive_type, 'catalog_message')
        self.assertEqual(result.interactive_data['thumbnail_product_retailer_id'], 'CS-QUE')

    def test_adicionar_mais_itens_tambem_leva_a_capa(self):
        self._capa('CS-QUE')
        result = self._interactive().handle({'reply_id': 'add_more_items', 'reply_title': 'Adicionar mais'})
        self.assertEqual(result.interactive_data['thumbnail_product_retailer_id'], 'CS-QUE')

    def test_texto_manda_tocar_no_botao_e_nao_em_ver_catalogo(self):
        for result in (
            self._cardapio(),
            self._interactive().handle({'reply_id': 'add_more_items', 'reply_title': 'Adicionar mais'}),
        ):
            corpo = result.interactive_data['body']
            self.assertNotIn('Ver catálogo', corpo)
            self.assertIn('botão abaixo', corpo)


def test_capa_vazia_ou_com_espaco():
    assert capa_do_catalogo(None) is None
    assert capa_do_catalogo(SimpleNamespace(metadata=None)) is None
    assert capa_do_catalogo(SimpleNamespace(metadata={'atendimento': {'capa_do_catalogo': '  '}})) is None
    assert capa_do_catalogo(SimpleNamespace(metadata={'atendimento': {'capa_do_catalogo': ' CS-QUE '}})) == 'CS-QUE'


def _envio(configura, capa='CS-QUE'):
    from apps.automation.services.unified_service import ResponseSource, UnifiedResponse
    from apps.whatsapp.services.webhook_service import WebhookService

    resposta = UnifiedResponse(
        content='CATALOG_SENT', source=ResponseSource.HANDLER,
        interactive_type='catalog_message',
        interactive_data={
            'body': 'Aqui está nosso cardápio', 'footer': 'rodapé',
            'thumbnail_product_retailer_id': capa,
            'fallback_sections': [{'title': 'Saladas', 'rows': [{'id': 'product_1', 'title': 'Queridinha'}]}],
        },
    )
    event = SimpleNamespace(account=SimpleNamespace(id='acc-1'))
    message = SimpleNamespace(from_number='5563999999999', whatsapp_message_id='wamid.X', id='m1')
    svc = MagicMock()
    configura(svc)
    with patch('apps.whatsapp.services.message_service.MessageService', return_value=svc):
        WebhookService.__new__(WebhookService)._send_unified_interactive(event, message, resposta)
    return svc


def test_webhook_manda_a_capa():
    svc = _envio(lambda s: None)
    svc.send_catalog_message.assert_called_once()
    assert svc.send_catalog_message.call_args.kwargs['thumbnail_product_retailer_id'] == 'CS-QUE'
    svc.send_interactive_list.assert_not_called()


def test_meta_recusou_a_capa_vai_sem_capa_e_nao_cai_na_lista():
    def _recusa_com_capa(s):
        def _envia(**kw):
            if kw.get('thumbnail_product_retailer_id'):
                raise RuntimeError('(#131009) Parameter value is not valid')
            return object()
        s.send_catalog_message.side_effect = _envia

    svc = _envio(_recusa_com_capa)
    chamadas = svc.send_catalog_message.call_args_list
    assert [c.kwargs['thumbnail_product_retailer_id'] for c in chamadas] == ['CS-QUE', None]
    svc.send_interactive_list.assert_not_called()


def test_sem_capa_e_meta_recusou_cai_na_lista_como_antes():
    def _recusa(s):
        s.send_catalog_message.side_effect = RuntimeError('catálogo desligado')

    svc = _envio(_recusa, capa=None)
    assert svc.send_catalog_message.call_count == 1
    svc.send_interactive_list.assert_called_once()
