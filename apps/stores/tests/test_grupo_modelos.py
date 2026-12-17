"""Marcas do delivery e metas do mês (17/12): o que o banco garante sozinho."""
from datetime import date

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase

from apps.stores.models import MarcaDaLoja, MetaDoMes, Store

User = get_user_model()


class GrupoModelosTest(TestCase):
    def setUp(self):
        self.dono = User.objects.create_user(username='dono', email='d@t.com', password='x')
        self.loja = Store.objects.create(name='Agrião', slug='agriao', owner=self.dono, status='active')

    def test_meta_do_grupo_e_unica_por_mes(self):
        MetaDoMes.objects.create(dono=self.dono, store=None, marca=None, mes=date(2026, 12, 1))
        with self.assertRaises(IntegrityError), transaction.atomic():
            MetaDoMes.objects.create(dono=self.dono, store=None, marca=None, mes=date(2026, 12, 1))

    def test_meta_da_loja_e_do_grupo_convivem(self):
        MetaDoMes.objects.create(dono=self.dono, mes=date(2026, 12, 1))
        MetaDoMes.objects.create(dono=self.dono, store=self.loja, mes=date(2026, 12, 1))
        self.assertEqual(MetaDoMes.objects.count(), 2)

    def test_logo_url_vazia_sem_logo(self):
        marca = MarcaDaLoja.objects.create(store=self.loja, nome='Santa Parmê')
        self.assertEqual(marca.logo_url(), '')

    def test_chave_da_marca(self):
        marca = MarcaDaLoja.objects.create(store=self.loja, nome='Santa Parmê', codigos=['abc'])
        self.assertEqual(marca.chave, f'marca:{marca.pk}')
        self.assertEqual(list(self.loja.marcas_do_delivery.all()), [marca])
