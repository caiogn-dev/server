"""Cardápio no WhatsApp leva também o link do site (dono, 14/12).

"O robô deve lançar o pedido no WhatsApp caso o cliente esteja decidido ou
enviar itens pelo catálogo do WhatsApp; se não, jogar ele para o site e
informar o link, e qualquer dúvida estará à disposição." Depois: "deixa o
catálogo do WhatsApp ainda, mas quero enviar para o site também".

Então o cardápio continua sendo o catálogo oficial (carrinho nativo), e a
mesma mensagem traz o link do site. Quem já está montando o pedido aqui e
toca em "adicionar mais itens" recebe só o catálogo — o link ali desviaria.
"""
from apps.stores.services.links_da_vitrine import link_da_vitrine
from apps.whatsapp.intents.detector import IntentType
from apps.whatsapp.intents.handlers.catalog import MenuRequestHandler

from .test_bot_flow_streamline import _Base


class CardapioTambemMandaOSiteTest(_Base):

    def test_tocar_em_cardapio_manda_catalogo_e_link_do_site(self):
        result = self._interactive().handle({'reply_id': 'view_menu', 'reply_title': '📋 Cardápio'})

        self.assertEqual(result.interactive_type, 'catalog_message')
        corpo = result.interactive_data['body']
        self.assertIn(link_da_vitrine(self.store), corpo)
        self.assertIn('botão abaixo', corpo)
        self.assertIn('à disposição', corpo)

    def test_pedir_o_cardapio_escrevendo_tambem_leva_o_link(self):
        handler = MenuRequestHandler(self.account, self.conversation, self.profile)
        result = handler.handle({'intent': IntentType.MENU_REQUEST, 'original_message': 'manda o cardápio'})

        self.assertEqual(result.interactive_type, 'catalog_message')
        self.assertIn(link_da_vitrine(self.store), result.interactive_data['body'])

    def test_quem_ja_esta_pedindo_aqui_recebe_so_o_catalogo(self):
        result = self._interactive().handle({'reply_id': 'add_more_items', 'reply_title': 'Adicionar mais'})

        self.assertEqual(result.interactive_type, 'catalog_message')
        self.assertNotIn(link_da_vitrine(self.store), result.interactive_data['body'])


class QueroFazerUmPedidoCumprimentaTest(_Base):
    """Izabel, 14/12: "Ola! Quero fazer um pedido na Cê Saladas." — quem chega
    dizendo oi recebe o oi de volta, pelo nome, antes do cardápio."""

    def _pedir(self, texto):
        from apps.whatsapp.intents.handlers.order import CreateOrderHandler
        self.conversation.contact_name = 'Izabel Reis'
        self.conversation.save(update_fields=['contact_name'])
        return CreateOrderHandler(self.account, self.conversation, self.profile).handle(
            {'intent': IntentType.CREATE_ORDER, 'original_message': texto},
        )

    def test_oi_mais_pedido_cumprimenta_pelo_nome_e_abre_o_cardapio(self):
        result = self._pedir('Ola! Quero fazer um pedido na Cê Saladas.')

        self.assertEqual(result.interactive_type, 'catalog_message')
        corpo = result.interactive_data['body']
        self.assertTrue(corpo.startswith('Oii Izabel, '), corpo)
        self.assertIn(link_da_vitrine(self.store), corpo)

    def test_pedido_sem_oi_vai_direto_ao_cardapio(self):
        corpo = self._pedir('quero fazer um pedido').interactive_data['body']
        self.assertTrue(corpo.startswith('Aqui está nosso cardápio'), corpo)
