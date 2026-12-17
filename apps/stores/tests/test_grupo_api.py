"""GET /api/v1/stores/grupo/numeros/ — as lojas do dono somadas (17/12)."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from rest_framework.test import APITestCase

from apps.stores.models import Store, StoreOrder, StoreTeamMember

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

    def test_dono_pela_equipe_ve_o_grupo(self):
        # A conta do dia a dia do dono não é o `owner` do cadastro: está na equipe como Dono.
        socio = User.objects.create_user(username='socio', email='s@t.com', password='x')
        for loja in (self.ce, self.agriao):
            StoreTeamMember.objects.create(tenant=loja, user=socio, role='owner', is_active=True)
        self.client.force_authenticate(socio)
        r = self.client.get(URL)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()['grupo'])
        self.assertEqual(sorted(r.json()['lojas']), ['agriao', 'ce'])
        self.assertEqual(r.json()['totais']['faturamento'], '40.00')

    def test_gerente_e_staff_nao_veem_o_grupo(self):
        gerente = User.objects.create_user(username='gerente', email='g@t.com', password='x')
        for loja in (self.ce, self.agriao):
            StoreTeamMember.objects.create(tenant=loja, user=gerente, role='manager', is_active=True)
            loja.staff.add(gerente)
        self.client.force_authenticate(gerente)
        self.assertEqual(self.client.get(URL).json(), {'grupo': False})

    def test_dono_pela_equipe_desligado_nao_ve(self):
        socio = User.objects.create_user(username='socio', email='s@t.com', password='x')
        for loja in (self.ce, self.agriao):
            StoreTeamMember.objects.create(tenant=loja, user=socio, role='owner', is_active=False)
        self.client.force_authenticate(socio)
        self.assertEqual(self.client.get(URL).json(), {'grupo': False})

    def test_sou_dono_na_lista_de_lojas(self):
        socio = User.objects.create_user(username='socio', email='s@t.com', password='x')
        StoreTeamMember.objects.create(tenant=self.ce, user=socio, role='owner', is_active=True)
        StoreTeamMember.objects.create(tenant=self.agriao, user=socio, role='manager', is_active=True)
        for usuario, esperado in ((socio, {'ce': True, 'agriao': False}),
                                  (self.dono, {'ce': True, 'agriao': True})):
            self.client.force_authenticate(usuario)
            dados = self.client.get('/api/v1/stores/stores/').json()
            itens = dados.get('results', dados) if isinstance(dados, dict) else dados
            self.assertEqual({i['slug']: i['sou_dono'] for i in itens}, esperado)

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
