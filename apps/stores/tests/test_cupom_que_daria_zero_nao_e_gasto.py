"""17/12: "por que o cupom da Elinete não deu desconto?" (CE-2612171712).

Ela ganhou RODA-MLD77 (10% OFF, mínimo R$ 40) na roleta e pediu 2 Queridinhas
na promoção de quinta (36,99 → 28,99). A regra de 09/12 tira a promoção do dia
da base do cupom: 10% de nada = R$ 0. Até aí, a regra do dono.

O defeito era o resto:
- o servidor respondia "válido, R$ 0" — a sacola pintava "-10%" em verde e o
  total não mudava, sem uma palavra do porquê;
- o checkout GASTAVA o cupom (used_count 1, resgate de R$ 0,00 e o código
  gravado no pedido, que trava o limite por cliente). Prêmio perdido.

Aconteceu igual com o Marcelo (15/12, Tilápia de terça) e a Leani (16/12,
Almôndega de quarta): a cliente gira, ganha e vai na salada do dia.

Agora: cupom que não desconta nada na sacola é RECUSADO com o motivo
(`sem_desconto`), e o checkout segue sem ele — sem cobrar a mais do que a tela
mostra e sem gastar o cupom, que continua valendo para o próximo pedido.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.stores.models import (
    Store, StoreCategory, StoreCoupon, StoreCouponRedemption, StoreProduct,
)
from apps.stores.services.cart_service import CartService
from apps.stores.services.checkout_service import CheckoutService

User = get_user_model()

TELEFONE = '5563984185572'


class CupomQueDariaZeroNaoEGastoTest(TestCase):
    def setUp(self):
        dono = User.objects.create_user(username='dono-cupom-1712', password='x')
        self.store = Store.objects.create(name='Loja', slug='loja-cupom-1712', owner=dono, status='active')
        self.saladas = StoreCategory.objects.create(store=self.store, name='Saladas Especiais', slug='saladas-especiais')
        self.bebidas = StoreCategory.objects.create(store=self.store, name='Bebidas', slug='bebidas')
        hoje = timezone.localtime().weekday()
        # A Queridinha de quinta: 36,99 → 28,99 hoje.
        self.queridinha = StoreProduct.objects.create(
            store=self.store, category=self.saladas, name='Queridinha', slug='queridinha',
            price=Decimal('36.99'), promo_price=Decimal('28.99'), promo_weekday=hoje,
            is_active=True, track_stock=False)
        self.file = StoreProduct.objects.create(
            store=self.store, category=self.saladas, name='Filé de Frango', slug='file',
            price=Decimal('41.99'), is_active=True, track_stock=False)
        self.suco = StoreProduct.objects.create(
            store=self.store, category=self.bebidas, name='Suco', slug='suco',
            price=Decimal('12.00'), is_active=True, track_stock=False)
        # O cupom da roleta como ele nasce: 1 uso, 1 por cliente, preso ao telefone.
        self.roleta = StoreCoupon.objects.create(
            store=self.store, code='RODA-MLD77', description='Roleta: 10% OFF',
            discount_type='percentage', discount_value=Decimal('10'), min_purchase=Decimal('40'),
            usage_limit=1, usage_limit_per_user=1, is_active=True,
            metadata={'origem': 'roleta', 'telefone': TELEFONE},
            valid_from=timezone.now() - timezone.timedelta(hours=1),
            valid_until=timezone.now() + timezone.timedelta(days=2),
        )

    def _carrinho(self, chave, produtos):
        carrinho = CartService.get_or_create_cart(self.store, None, chave)
        for produto, qtd in produtos:
            CartService.add_product(carrinho, produto, qtd)
        return carrinho

    def _validar(self, carrinho, codigo='RODA-MLD77'):
        return CheckoutService.validate_coupon(
            self.store, codigo, Decimal(str(carrinho.subtotal)), customer_phone=TELEFONE,
            items=CheckoutService._coupon_items(carrinho),
        )

    def _pedir(self, carrinho, codigo='RODA-MLD77'):
        return CheckoutService.create_order(
            cart=carrinho, customer_data={'name': 'Elinete', 'phone': TELEFONE},
            delivery_data={'method': 'pickup'}, coupon_code=codigo,
        )

    # --- a resposta da validação ------------------------------------------

    def test_so_promocao_do_dia_recusa_com_o_motivo(self):
        carrinho = self._carrinho('c-eli', [(self.queridinha, 2)])
        r = self._validar(carrinho)
        self.assertFalse(r['valid'], r)
        self.assertTrue(r.get('sem_desconto'), r)
        self.assertEqual(r['error'], 'Não vale para a promoção do dia')

    def test_fora_do_escopo_recusa_com_o_motivo(self):
        so_saladas = StoreCoupon.objects.create(
            store=self.store, code='SOSALADA', discount_type='percentage', discount_value=Decimal('5'),
            applicable_categories=[str(self.saladas.id)], is_active=True,
            valid_from=timezone.now() - timezone.timedelta(hours=1),
            valid_until=timezone.now() + timezone.timedelta(days=2),
        )
        carrinho = self._carrinho('c-suco', [(self.suco, 1)])
        r = self._validar(carrinho, so_saladas.code)
        self.assertFalse(r['valid'], r)
        self.assertTrue(r.get('sem_desconto'), r)
        self.assertEqual(r['error'], 'Não vale para os itens da sacola')

    def test_sacola_mista_continua_descontando_o_que_nao_e_promocao(self):
        carrinho = self._carrinho('c-mista', [(self.queridinha, 1), (self.file, 1)])
        r = self._validar(carrinho)
        self.assertTrue(r['valid'], r)
        # 10% só do Filé (41,99); a Queridinha do dia fica fora.
        self.assertEqual(Decimal(str(r['discount'])).quantize(Decimal('0.01')), Decimal('4.20'))

    def test_frete_gratis_da_roleta_nao_e_afetado(self):
        frete = StoreCoupon.objects.create(
            store=self.store, code='RODA-FRETE', discount_type='free_delivery', discount_value=Decimal('0'),
            min_purchase=Decimal('40'), usage_limit=1, usage_limit_per_user=1, is_active=True,
            metadata={'origem': 'roleta', 'telefone': TELEFONE},
            valid_from=timezone.now() - timezone.timedelta(hours=1),
            valid_until=timezone.now() + timezone.timedelta(days=2),
        )
        carrinho = self._carrinho('c-frete', [(self.queridinha, 2)])
        r = self._validar(carrinho, frete.code)
        self.assertTrue(r['valid'], r)
        self.assertTrue(r['frete_gratis'])

    def test_usar_agora_da_roleta_aplica_mesmo_com_promocao_na_sacola(self):
        """"Usar agora" e a faixa do cupom perguntam com subtotal 0: o cupom
        entra na sacola; quem diz "não vale" é a conta da sacola depois."""
        carrinho = self._carrinho('c-usar', [(self.queridinha, 2)])
        r = CheckoutService.validate_coupon(
            self.store, 'RODA-MLD77', Decimal('0'), customer_phone=TELEFONE,
            items=CheckoutService._coupon_items(carrinho),
        )
        self.assertTrue(r['valid'], r)

    def test_usar_agora_com_sacola_vazia_aplica(self):
        carrinho = self._carrinho('c-vazia', [])
        r = CheckoutService.validate_coupon(
            self.store, 'RODA-MLD77', Decimal('0'), customer_phone=TELEFONE,
            items=CheckoutService._coupon_items(carrinho),
        )
        self.assertTrue(r['valid'], r)

    def test_validacao_sem_itens_segue_como_antes(self):
        """PDV e edição de pedido no painel chamam sem `items`: base = subtotal."""
        r = CheckoutService.validate_coupon(
            self.store, 'RODA-MLD77', Decimal('57.98'), customer_phone=TELEFONE,
        )
        self.assertTrue(r['valid'], r)
        self.assertEqual(Decimal(str(r['discount'])).quantize(Decimal('0.01')), Decimal('5.80'))

    # --- o checkout ---------------------------------------------------------

    def test_pedido_da_elinete_sai_sem_cupom_e_o_cupom_nao_e_gasto(self):
        carrinho = self._carrinho('c-pedido', [(self.queridinha, 2)])
        pedido = self._pedir(carrinho)

        # Cobra o que a tela mostra: 2 × 28,99, sem desconto — e não trava.
        self.assertEqual(pedido.subtotal, Decimal('57.98'))
        self.assertEqual(pedido.discount, Decimal('0.00'))
        self.assertEqual(pedido.total, Decimal('57.98'))
        # O código NÃO vai para o pedido: é ele que conta no limite por cliente.
        self.assertEqual(pedido.coupon_code, '')

        self.roleta.refresh_from_db()
        self.assertEqual(self.roleta.used_count, 0)
        self.assertFalse(StoreCouponRedemption.objects.filter(coupon=self.roleta).exists())

    def test_cupom_guardado_vale_no_proximo_pedido(self):
        self._pedir(self._carrinho('c-1', [(self.queridinha, 2)]))

        outro = self._carrinho('c-2', [(self.file, 1)])
        r = self._validar(outro)
        self.assertTrue(r['valid'], r)

        pedido = self._pedir(outro)
        self.assertEqual(pedido.discount, Decimal('4.20'))
        self.assertEqual(pedido.coupon_code, 'RODA-MLD77')
        self.roleta.refresh_from_db()
        self.assertEqual(self.roleta.used_count, 1)

    def test_cupom_recusado_por_outro_motivo_ainda_para_o_checkout(self):
        """A trava de 03/09 (Leani) continua: cupom de outro número não passa calado."""
        carrinho = self._carrinho('c-outro', [(self.file, 1)])
        with self.assertRaisesMessage(ValueError, 'não pôde ser aplicado'):
            CheckoutService.create_order(
                cart=carrinho, customer_data={'name': 'Outra', 'phone': '5563900000001'},
                delivery_data={'method': 'pickup'}, coupon_code='RODA-MLD77',
            )
