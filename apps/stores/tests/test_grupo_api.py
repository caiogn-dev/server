"""GET /api/v1/stores/grupo/numeros/ — as lojas do dono somadas (17/12)."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from rest_framework.test import APITestCase

from apps.stores.models import Store, StoreOrder

User = get_user_model()
URL = '/api/v1/stores/grupo/numeros/'


class NumerosDoGrupoApiTest(APITestCase):
    def setUp(self):
        cache.clear()
        self.dono = User.objects.create_user(username='dono', email='d@t.com', password='x')
        self.outro = User.objects.create_user(username='outro', email='o@t.com', password='x')
        self.ce = Store.objects.create(name='Cê', slug='ce', owner=self.dono, status='active')
        self.agriao = Store.objects.create(name='Agrião', slug='agriao', owner=self.dono, status='active')
        Store.objects.create(name='Alheia', slug='alheia', owner=self.outro, status='active')
        StoreOrder.objects.create(
            store=self.ce, customer_name='C', customer_phone='5563999000001', subtotal=Decimal('40'),
            total=Decimal('40'), payment_status='paid', status='delivered',
        )
        self.client.force_authenticate(self.dono)

    def test_anonimo_401(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(URL).status_code, 401)

    def test_dono_com_uma_loja_grupo_false(self):
        self.client.force_authenticate(self.outro)
        r = self.client.get(URL)
        self.assertEqual((r.status_code, r.json()), (200, {'grupo': False}))

    def test_mes_e_o_padrao_e_traz_o_ritmo_no_campo(self):
        r = self.client.get(URL)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()['janela']['mes_corrente'])
        self.assertIn('ritmo_faturamento', r.json()['totais'])

    def test_periodo_7d_sem_ritmo(self):
        r = self.client.get(URL, {'period': '7d'})
        self.assertFalse(r.json()['janela']['mes_corrente'])
        self.assertIsNone(r.json()['totais']['ritmo_faturamento'])

    def test_lojas_alheias_ignoradas(self):
        r = self.client.get(URL, {'lojas': 'alheia,ce'})
        self.assertEqual(r.json()['lojas'], ['ce'])
        self.assertEqual(r.json()['totais']['faturamento'], '40.00')

    def test_marcas_fora_pela_query(self):
        r = self.client.get(URL, {'marcas_fora': 'loja:ce'})
        self.assertEqual(r.json()['totais']['faturamento'], '0.00')
