"""Lixeirinha em cada endereço da ficha do cliente (10/12).

O dono não conseguia apagar endereço repetido: a ficha só mostrava, e o
"Remover" ficava escondido dentro de "Editar". A rota apaga UM endereço do
cliente da loja; se era o padrão, o mais recente que sobrou vira o padrão.
"""
from django.contrib.auth import get_user_model
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase

from apps.stores.models import Store, StoreCustomer
from apps.stores.models.customer import StoreCustomerAddress

User = get_user_model()


class ExcluirEnderecoDoClienteTestCase(APITestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='dono', email='dono@x.com', password='x')
        self.store = Store.objects.create(name='Cê', slug='ce', owner=self.owner, status='active')
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {Token.objects.create(user=self.owner).key}')
        self.cliente = self._cliente('Flávia', '63999990000')
        self.casa = self._endereco(self.cliente, 'Quadra 602 Sul', default=True)
        self.copia = self._endereco(self.cliente, 'Quadra 602 Sul')
        self.trabalho = self._endereco(self.cliente, 'Quadra 201 Sul')

    def _cliente(self, nome, telefone, store=None):
        r = self.client.post(f'/api/v1/stores/customers/?store={(store or self.store).slug}',
                             {'name': nome, 'phone': telefone}, format='json')
        assert r.status_code == 201, r.content
        return StoreCustomer.objects.get(pk=r.data['id'])

    def _endereco(self, cliente, rua, default=False):
        return StoreCustomerAddress.objects.create(customer=cliente, street=rua, number='1',
                                                   city='Palmas', state='TO', is_default=default)

    def _excluir(self, cliente, endereco):
        return self.client.delete(f'/api/v1/stores/customers/{cliente.pk}/enderecos/{endereco.pk}/')

    def test_apaga_so_aquele_endereco_e_devolve_a_ficha(self):
        r = self._excluir(self.cliente, self.copia)
        self.assertEqual(r.status_code, 200, r.content)
        ids = {a['id'] for a in r.data['address_list']}
        self.assertEqual(ids, {str(self.casa.pk), str(self.trabalho.pk)})
        self.assertFalse(StoreCustomerAddress.objects.filter(pk=self.copia.pk).exists())

    def test_apagar_o_padrao_passa_o_padrao_para_outro(self):
        r = self._excluir(self.cliente, self.casa)
        self.assertEqual(r.status_code, 200, r.content)
        padroes = [a for a in r.data['address_list'] if a['is_default']]
        self.assertEqual(len(padroes), 1)
        self.assertEqual(StoreCustomerAddress.objects.filter(customer=self.cliente, is_default=True).count(), 1)

    def test_endereco_de_outro_cliente_da_404(self):
        outro = self._cliente('Outro', '63988887777')
        dele = self._endereco(outro, 'Rua do outro')
        self.assertEqual(self._excluir(self.cliente, dele).status_code, 404)
        self.assertTrue(StoreCustomerAddress.objects.filter(pk=dele.pk).exists())

    def test_cliente_de_outra_loja_da_404(self):
        estranho = User.objects.create_user(username='x', email='x@x.com', password='x')
        loja = Store.objects.create(name='Outra', slug='outra', owner=estranho, status='active')
        cliente = StoreCustomer.objects.create(store=loja, user=User.objects.create_user(username='c', password='x'))
        dele = self._endereco(cliente, 'Rua alheia')
        self.assertEqual(self._excluir(cliente, dele).status_code, 404)
        self.assertTrue(StoreCustomerAddress.objects.filter(pk=dele.pk).exists())
