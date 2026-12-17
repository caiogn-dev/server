"""Números do grupo (17/12): várias lojas do dono somadas, por loja e por marca.

A marca vem do CÓDIGO do app no pedido (iFood merchant_id, 99 app_shop_id).
O dinheiro vem da régua única: pago, não cancelado, não teste, venda sem frete.
"""
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.stores.metrics import Janela, hoje_local
from apps.stores.models import MarcaDaLoja, MetaDoMes, Store, StoreOrder
from apps.stores.services.grupo import numeros_do_grupo, ritmo

User = get_user_model()
SP = ZoneInfo('America/Sao_Paulo')


def _janela():
    hoje = hoje_local()
    return Janela(inicio=hoje - timedelta(days=1), fim=hoje)


class NumerosDoGrupoTest(TestCase):
    def setUp(self):
        self.dono = User.objects.create_user(username='dono', email='d@t.com', password='x')
        outro = User.objects.create_user(username='outro', email='o@t.com', password='x')
        self.agriao = Store.objects.create(name='Agrião', slug='agriao', owner=self.dono, status='active')
        self.ce = Store.objects.create(name='Cê Saladas', slug='ce', owner=self.dono, status='active')
        self.ivo = Store.objects.create(name='Ivoneth', slug='ivo', owner=self.dono, status='active')
        self.alheia = Store.objects.create(name='Alheia', slug='alheia', owner=outro, status='active')
        self.sp = MarcaDaLoja.objects.create(store=self.agriao, nome='Santa Parmê', codigos=['IFOOD-SP', '99-sp'])

    def _pedido(self, loja, total, frete=0, source='web', metadata=None, **extra):
        return StoreOrder.objects.create(
            store=loja, customer_name='Cliente', customer_phone='5563999000001',
            subtotal=Decimal(total), total=Decimal(total), delivery_fee=Decimal(frete),
            payment_status=extra.pop('payment_status', 'paid'), status=extra.pop('status', 'delivered'),
            source=source, metadata=metadata or {}, **extra,
        )

    def _linha(self, lista, chave, campo='chave'):
        return next(x for x in lista if x[campo] == chave)

    def test_soma_por_loja_e_marca_pela_regua(self):
        self._pedido(self.agriao, 50, frete=5, source='ifood', metadata={'ifood': {'merchant_id': 'ifood-sp'}})
        self._pedido(self.agriao, 30, source='99food', metadata={'99food': {'app_shop_id': '99-sp'}})
        self._pedido(self.agriao, 40)
        self._pedido(self.agriao, 999, status='cancelled')
        self._pedido(self.agriao, 888, metadata={'is_test': True})
        self._pedido(self.alheia, 777)

        n = numeros_do_grupo(self.dono, None, _janela())

        self.assertTrue(n['grupo'])
        sp = self._linha(n['por_marca'], self.sp.chave)
        self.assertEqual((sp['faturamento'], sp['pedidos'], sp['ticket_medio']), ('75.00', 2, '37.50'))
        principal = self._linha(n['por_marca'], 'loja:agriao')
        self.assertEqual((principal['faturamento'], principal['pedidos']), ('40.00', 1))
        self.assertEqual(self._linha(n['por_loja'], 'agriao', 'slug')['faturamento'], '115.00')
        self.assertEqual(n['totais']['faturamento'], '115.00')
        self.assertEqual(n['totais']['pedidos'], 3)
        self.assertNotIn('alheia', [loja['slug'] for loja in n['lojas_disponiveis']])

    def test_codigo_sem_cadastro_cai_na_loja(self):
        self._pedido(self.agriao, 20, source='ifood', metadata={'ifood': {'merchant_id': 'ifood-novo'}})
        self._pedido(self.agriao, 10, source='ifood', metadata={'ifood': {'merchant_id': 'ifood-sp'}})

        n = numeros_do_grupo(self.dono, ['agriao'], _janela())

        self.assertEqual(self._linha(n['por_marca'], 'loja:agriao')['faturamento'], '20.00')
        da_loja = [m for m in n['por_marca'] if m['loja'] == 'agriao']
        soma = sum(Decimal(m['faturamento']) for m in da_loja)
        self.assertEqual(soma, Decimal(self._linha(n['por_loja'], 'agriao', 'slug')['faturamento']))

    def test_marcas_fora_saem_dos_totais(self):
        self._pedido(self.agriao, 75, source='ifood', metadata={'ifood': {'merchant_id': 'ifood-sp'}})
        self._pedido(self.agriao, 40)

        n = numeros_do_grupo(self.dono, None, _janela(), marcas_fora=[self.sp.chave])

        self.assertEqual(n['totais']['faturamento'], '40.00')
        self.assertEqual(self._linha(n['por_loja'], 'agriao', 'slug')['faturamento'], '40.00')
        self.assertNotIn(self.sp.chave, [m['chave'] for m in n['por_marca']])

    def test_ticket_sem_pedido_e_none(self):
        self._pedido(self.agriao, 40)

        n = numeros_do_grupo(self.dono, None, _janela())

        ce = self._linha(n['por_loja'], 'ce', 'slug')
        self.assertEqual((ce['pedidos'], ce['faturamento'], ce['ticket_medio']), (0, '0.00', None))

    def test_ritmo(self):
        dezembro = Janela(inicio=date(2026, 12, 1), fim=date(2026, 12, 17))
        self.assertEqual(ritmo(Decimal('1650'), dezembro, datetime(2026, 12, 17, 12, 0, tzinfo=SP)), Decimal('3100.00'))
        dia_1 = Janela(inicio=date(2026, 12, 1), fim=date(2026, 12, 1))
        self.assertIsNone(ritmo(Decimal('500'), dia_1, datetime(2026, 12, 1, 0, 30, tzinfo=SP)))
        sete_dias = Janela(inicio=date(2026, 12, 11), fim=date(2026, 12, 17))
        self.assertIsNone(ritmo(Decimal('1650'), sete_dias, datetime(2026, 12, 17, 12, 0, tzinfo=SP)))

    def test_meta_do_grupo_soma_lojas_quando_nao_tem_propria(self):
        mes = hoje_local().replace(day=1)
        MetaDoMes.objects.create(dono=self.dono, store=self.ivo, mes=mes, faturamento=Decimal('25000'))
        MetaDoMes.objects.create(dono=self.dono, store=self.ce, mes=mes, faturamento=Decimal('13000'))

        n = numeros_do_grupo(self.dono, None, _janela())
        self.assertEqual((n['metas']['grupo']['faturamento'], n['metas']['grupo']['propria']), ('38000.00', False))

        MetaDoMes.objects.create(dono=self.dono, mes=mes, faturamento=Decimal('60000'), objetivo='Passar de 60 mil')
        n = numeros_do_grupo(self.dono, None, _janela())
        self.assertEqual((n['metas']['grupo']['faturamento'], n['metas']['grupo']['propria']), ('60000.00', True))
        self.assertEqual(n['metas']['grupo']['objetivo'], 'Passar de 60 mil')

        n = numeros_do_grupo(self.dono, ['ce', 'agriao'], _janela())
        self.assertEqual((n['metas']['grupo']['faturamento'], n['metas']['grupo']['propria']), ('13000.00', False))
        self.assertEqual(n['metas']['lojas']['ce']['faturamento'], '13000.00')

    def test_meta_propria_do_grupo_vale_campo_a_campo(self):
        # Escrever só o objetivo (ou só pedidos) no grupo não apaga a soma das
        # lojas nos outros campos (revisão 17/12).
        mes = hoje_local().replace(day=1)
        MetaDoMes.objects.create(dono=self.dono, store=self.ivo, mes=mes, faturamento=Decimal('25000'), pedidos=50)
        MetaDoMes.objects.create(dono=self.dono, store=self.ce, mes=mes, faturamento=Decimal('13000'), pedidos=150)
        grupo = MetaDoMes.objects.create(dono=self.dono, mes=mes, objetivo='Passar de 60 mil')

        g = numeros_do_grupo(self.dono, None, _janela())['metas']['grupo']
        self.assertEqual((g['faturamento'], g['pedidos'], g['ticket_medio']), ('38000.00', 200, '190.00'))
        self.assertEqual((g['objetivo'], g['proprios']), ('Passar de 60 mil', []))

        grupo.pedidos = 400
        grupo.save()
        g = numeros_do_grupo(self.dono, None, _janela())['metas']['grupo']
        self.assertEqual((g['faturamento'], g['pedidos'], g['ticket_medio']), ('38000.00', 400, '95.00'))
        self.assertEqual(g['proprios'], ['pedidos'])

    def test_slug_alheio_ignorado(self):
        n = numeros_do_grupo(self.dono, ['alheia', 'ce'], _janela())
        self.assertEqual(n['lojas'], ['ce'])

    def test_dono_de_uma_loja_so_nao_tem_grupo(self):
        sozinho = User.objects.create_user(username='so', email='s@t.com', password='x')
        Store.objects.create(name='Única', slug='unica', owner=sozinho, status='active')
        self.assertEqual(numeros_do_grupo(sozinho, None, _janela()), {'grupo': False})
