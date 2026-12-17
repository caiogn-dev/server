"""Metas do mês (17/12): o dono escreve a meta no próprio número e ela salva sozinha."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from rest_framework.test import APITestCase

from apps.stores.metrics import mes_corrente
from apps.stores.models import MarcaDaLoja, MetaDoMes, Store, StoreOrder

User = get_user_model()
URL = '/api/v1/stores/metas/'


class MetasApiTest(APITestCase):
    def setUp(self):
        cache.clear()
        self.mes = mes_corrente().inicio.strftime('%Y-%m')
        self.dono = User.objects.create_user(username='dono', email='d@t.com', password='x')
        self.outro = User.objects.create_user(username='outro', email='o@t.com', password='x')
        self.ce = Store.objects.create(name='Cê', slug='ce', owner=self.dono, status='active')
        self.agriao = Store.objects.create(name='Agrião', slug='agriao', owner=self.dono, status='active')
        Store.objects.create(name='Alheia', slug='alheia', owner=self.outro, status='active')
        self.sp = MarcaDaLoja.objects.create(store=self.agriao, nome='Santa Parmê', codigos=['sp'])
        StoreOrder.objects.create(
            store=self.ce, customer_name='C', customer_phone='5563999000001', subtotal=Decimal('40'),
            total=Decimal('40'), payment_status='paid', status='delivered',
        )
        self.client.force_authenticate(self.dono)

    def _put(self, **corpo):
        corpo.setdefault('mes', self.mes)
        corpo.setdefault('loja', None)
        corpo.setdefault('marca', None)
        return self.client.put(URL, corpo, format='json')

    def test_upsert_cria_e_altera(self):
        r = self._put(loja='ce', campo='faturamento', valor=30000)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()['faturamento'], r.json()['feito_faturamento']), ('30000.00', '40.00'))
        r = self._put(loja='ce', campo='faturamento', valor='35000,50')
        self.assertEqual(r.json()['faturamento'], '35000.50')
        self.assertEqual(MetaDoMes.objects.filter(dono=self.dono).count(), 1)
        r = self.client.get(URL, {'mes': self.mes})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()['lojas']['ce']['faturamento'], '35000.50')
        self.assertEqual({l['slug'] for l in r.json()['lojas_disponiveis']}, {'ce', 'agriao'})

    def test_null_apaga_e_remove_linha_vazia(self):
        self._put(campo='pedidos', valor=500)
        self._put(campo='objetivo', valor='Bater 500 pedidos')
        r = self._put(campo='pedidos', valor=None)
        self.assertEqual((r.json()['pedidos'], r.json()['objetivo']), (None, 'Bater 500 pedidos'))
        self.assertEqual(MetaDoMes.objects.count(), 1)
        self._put(campo='objetivo', valor='')
        self.assertEqual(MetaDoMes.objects.count(), 0)

    def test_zero_400(self):
        self.assertEqual(self._put(loja='ce', campo='faturamento', valor=0).status_code, 400)
        self.assertEqual(self._put(loja='ce', campo='pedidos', valor='abc').status_code, 400)
        self.assertEqual(self._put(loja='ce', campo='lucro', valor=10).status_code, 400)

    def test_loja_alheia_400(self):
        self.assertEqual(self._put(loja='alheia', campo='faturamento', valor=10).status_code, 400)

    def test_marca_de_outra_loja_400(self):
        r = self._put(loja='ce', marca=self.sp.chave, campo='pedidos', valor=10)
        self.assertEqual(r.status_code, 400)
        r = self._put(loja='agriao', marca=self.sp.chave, campo='pedidos', valor=10)
        self.assertEqual((r.status_code, r.json()['pedidos']), (200, 10))

    def test_mes_passado_sem_ritmo(self):
        r = self.client.get(URL, {'mes': '2026-01'})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()['mes'], '2026-01-01')
        self.assertIsNone(r.json()['grupo']['ritmo_faturamento'])

    def test_salvar_meta_invalida_o_cache(self):
        numeros = '/api/v1/stores/grupo/numeros/'
        self.assertIsNone(self.client.get(numeros).json()['metas']['grupo']['faturamento'])
        self._put(campo='faturamento', valor=90000)
        self.assertEqual(self.client.get(numeros).json()['metas']['grupo']['faturamento'], '90000.00')
