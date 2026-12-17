"""Carga inicial das marcas da Agrião (17/12): as 8 com logo, cor e códigos."""
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from apps.stores.models import MarcaDaLoja, Store
from apps.stores.models.ifood import StoreIfoodIntegration

User = get_user_model()


class SemearMarcasTest(TestCase):
    def setUp(self):
        dono = User.objects.create_user(username='dono', email='d@t.com', password='x')
        self.agriao = Store.objects.create(name='Agrião', slug='agriao', owner=dono, status='active')
        StoreIfoodIntegration.objects.create(
            store=self.agriao, merchant_id='principal',
            merchants_da_rede=[{'id': 'ifood-sp', 'nome': 'Santa Parmê'}, {'id': 'ifood-mk', 'nome': 'Mk Salgados'}],
        )

    def _rodar(self, **extra):
        call_command('semear_marcas_do_delivery', loja='agriao', stdout=open('/dev/null', 'w'), **extra)

    def test_cria_as_8_com_codigos(self):
        self._rodar()
        marcas = {m.nome: m for m in MarcaDaLoja.objects.filter(store=self.agriao)}
        self.assertEqual(len(marcas), 8)
        self.assertEqual(marcas['Santa Parmê'].codigos, ['ifood-sp', '5764616521264138598'])
        self.assertEqual(marcas['MK Salgados'].codigos, ['ifood-mk', '5764616419778758979'])
        self.assertEqual(marcas['Las Quecas'].codigos, [])
        self.assertEqual(marcas['Santa Parmê'].cor, '#8E1111')
        self.assertTrue(marcas['Santa Parmê'].logo_url().endswith('.jpg'))

    def test_rodar_duas_vezes_nao_duplica_nem_sobrescreve(self):
        self._rodar()
        MarcaDaLoja.objects.filter(nome='Santa Parmê').update(cor='#000001', codigos=['so-esse'])
        self._rodar()
        self.assertEqual(MarcaDaLoja.objects.filter(store=self.agriao).count(), 8)
        sp = MarcaDaLoja.objects.get(nome='Santa Parmê')
        self.assertEqual((sp.cor, sp.codigos), ('#000001', ['so-esse']))

    def test_dry_run_nao_grava(self):
        self._rodar(dry_run=True)
        self.assertFalse(MarcaDaLoja.objects.exists())
