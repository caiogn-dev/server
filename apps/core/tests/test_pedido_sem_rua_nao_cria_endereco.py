"""Pedido de entrega sem rua não vira endereço "Palmas, TO" (10/12).

Pedido do WhatsApp/PDV sem rua chegava com o endereço vazio; o registro herdava
cidade e UF da loja e virava um endereço só "Palmas, TO". Sem rua não existe
chave de lugar, então nenhum era reconhecido como o mesmo: a cada pedido mais
uma cópia, e uma delas virava o padrão do cliente.
"""
from django.contrib.auth.models import User
from django.test import TestCase

from apps.core.services.customer_identity import CustomerIdentityService
from apps.stores.models import Store


class PedidoSemRuaTestCase(TestCase):
    def setUp(self):
        dono = User.objects.create_user('dono', 'dono@x.com', 'x')
        self.store = Store.objects.create(name='Cê', slug='ce', owner=dono, status=Store.StoreStatus.ACTIVE,
                                          city='Palmas', state='TO')

    def _pedido(self, endereco):
        return CustomerIdentityService.sync_checkout_customer(
            store=self.store, customer_name='Flávia', phone='+5563999990000',
            delivery_method='delivery', delivery_address=endereco,
        )['store_customer']

    def test_sem_rua_nao_cria_endereco(self):
        for endereco in ({}, {'city': 'Palmas', 'state': 'TO'}, {'latitude': -10.2, 'longitude': -48.3}):
            cliente = self._pedido(endereco)
        self.assertEqual(cliente.address_list.count(), 0)

    def test_sem_rua_nao_tira_o_padrao_do_endereco_bom(self):
        cliente = self._pedido({'street': 'Quadra 602 Sul', 'number': '9', 'neighborhood': 'Plano Diretor Sul'})
        self._pedido({})
        self.assertEqual([a.street for a in cliente.address_list.filter(is_default=True)], ['Quadra 602 Sul'])

    def test_com_rua_continua_criando_uma_vez(self):
        for _ in range(2):
            cliente = self._pedido({'street': 'Quadra 201 Sul', 'number': '401'})
        self.assertEqual(cliente.address_list.count(), 1)
