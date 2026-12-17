"""09/12: "testei no cardápio, cupom TAPAJOS e não descontou nada" + GRUPOVIP saiu R$ 0.

Duas causas, as duas em `CheckoutService._coupon_items`:

1. A regra de 26/11 ("não empilhar desconto em oferta") tratava como oferta
   qualquer item com `compare_at_price` — o "de R$ 42,99 por R$ 39,99" que fica
   cadastrado o ano todo. Na Cê eram 6 produtos e 2 combos fora de QUALQUER
   cupom. Decisão do dono em 09/12: só a promoção do dia (preço do dia da
   semana) e a sobra do dia (`regras_de_venda.so_hoje`) ficam fora.

2. Combo montado nunca entrava em cupom restrito por categoria: `_coupon_items`
   só lia `cart.items`. O GRUPOVIP vale em "Combos Especiais" e o combo
   "Queridinha + Especial Filé de Frango" não tem categoria — no cardápio ele
   mora na seção "Combos". Decisão do dono: combo sem categoria conta como a
   categoria de combos da loja.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.stores.models import Store, StoreCategory, StoreCombo, StoreCoupon, StoreProduct
from apps.stores.services.cart_service import CartService
from apps.stores.services.checkout_service import CheckoutService

User = get_user_model()


def _cupom(store, code, pct, categorias=None):
    return StoreCoupon.objects.create(
        store=store, code=code, discount_type='percentage', discount_value=Decimal(pct),
        is_active=True, applicable_categories=[str(c.id) for c in (categorias or [])],
        valid_from=timezone.now() - timezone.timedelta(days=1),
        valid_until=timezone.now() + timezone.timedelta(days=1),
    )


class CupomSoPromoDoDiaFicaForaTest(TestCase):
    def setUp(self):
        dono = User.objects.create_user(username='dono-cupom-0912', password='x')
        self.store = Store.objects.create(name='Loja', slug='loja-cupom-0912', owner=dono, status='active')
        self.saladas = StoreCategory.objects.create(store=self.store, name='Saladas Especiais', slug='saladas-especiais')
        self.combos = StoreCategory.objects.create(store=self.store, name='Combos Especiais', slug='combos-especiais')
        hoje = timezone.localtime().weekday()
        # "de R$ 42,99 por R$ 39,99" o ano todo — preço âncora, não promoção.
        self.de_por = StoreProduct.objects.create(
            store=self.store, category=self.saladas, name='Filé de Frango', slug='file',
            price=Decimal('39.99'), compare_at_price=Decimal('42.99'), is_active=True, track_stock=False)
        # Promoção do dia: hoje sai a 30,75 em vez de 44,99.
        self.promo_do_dia = StoreProduct.objects.create(
            store=self.store, category=self.saladas, name='Almôndega', slug='almondega',
            price=Decimal('44.99'), promo_price=Decimal('30.75'), promo_weekday=hoje,
            is_active=True, track_stock=False)
        # Sobra do dia: "só hoje", vendida abaixo do preço.
        self.sobra = StoreProduct.objects.create(
            store=self.store, category=self.saladas, name='Sobra', slug='sobra',
            price=Decimal('20.00'), compare_at_price=Decimal('39.99'),
            regras_de_venda={'so_hoje': True}, is_active=True, track_stock=False)
        self.combo = StoreCombo.objects.create(
            store=self.store, name='Queridinha + Filé', slug='queridinha-file',
            price=Decimal('59.90'), compare_at_price=Decimal('76.80'), is_active=True)

    def _carrinho(self, chave, produtos=(), combos=()):
        carrinho = CartService.get_or_create_cart(self.store, None, chave)
        for produto, qtd in produtos:
            CartService.add_product(carrinho, produto, qtd)
        for combo, qtd in combos:
            CartService.add_combo(carrinho, combo, qtd)
        return carrinho

    def _desconto(self, carrinho, codigo):
        r = CheckoutService.validate_coupon(
            self.store, codigo, Decimal(str(carrinho.subtotal)),
            items=CheckoutService._coupon_items(carrinho),
        )
        # Desde 17/12, cupom que daria R$ 0 volta recusado com o motivo
        # (test_cupom_que_daria_zero_nao_e_gasto.py): aqui conta como zero.
        if r.get('sem_desconto'):
            return Decimal('0.00')
        self.assertTrue(r['valid'], r)
        return Decimal(str(r['discount'])).quantize(Decimal('0.01'))

    # --- regra de oferta -------------------------------------------------

    def test_item_de_por_fixo_ganha_cupom(self):
        _cupom(self.store, 'TAPAJOS', '10')
        carrinho = self._carrinho('c-depor', produtos=[(self.de_por, 1)])
        self.assertEqual(self._desconto(carrinho, 'TAPAJOS'), Decimal('4.00'))

    def test_promocao_do_dia_continua_fora(self):
        _cupom(self.store, 'TAPAJOS', '10')
        carrinho = self._carrinho('c-promo', produtos=[(self.promo_do_dia, 1)])
        # O subtotal do carrinho é o preço do dia — antes somava os 44,99 cheios
        # e sobrava uma "base" de 14,24 que virava R$ 1,42 de cupom fantasma.
        self.assertEqual(carrinho.subtotal, Decimal('30.75'))
        self.assertEqual(self._desconto(carrinho, 'TAPAJOS'), Decimal('0.00'))

    def test_sobra_do_dia_continua_fora(self):
        _cupom(self.store, 'TAPAJOS', '10')
        carrinho = self._carrinho('c-sobra', produtos=[(self.sobra, 1)])
        self.assertEqual(self._desconto(carrinho, 'TAPAJOS'), Decimal('0.00'))

    def test_sacola_do_dono_em_09_12(self):
        """A sacola real do teste: Almôndega (promo do dia) + Filé (de/por)."""
        _cupom(self.store, 'TAPAJOS', '10')
        carrinho = self._carrinho('c-dono', produtos=[(self.promo_do_dia, 1), (self.de_por, 1)])
        # 10% só do Filé: 3,999 → 4,00. A Almôndega do dia fica fora.
        self.assertEqual(self._desconto(carrinho, 'TAPAJOS'), Decimal('4.00'))

    def test_pedido_cobra_o_desconto_do_item_de_por(self):
        _cupom(self.store, 'TAPAJOS', '10')
        carrinho = self._carrinho('c-pedido', produtos=[(self.de_por, 1)])
        pedido = CheckoutService.create_order(
            cart=carrinho, customer_data={'name': 'Cliente', 'phone': '5563900000009'},
            delivery_data={'method': 'pickup'}, coupon_code='TAPAJOS',
        )
        self.assertEqual(pedido.discount, Decimal('4.00'))
        self.assertEqual(pedido.total, Decimal('35.99'))

    def test_sacola_marca_so_promo_do_dia_e_sobra(self):
        from apps.stores.api.serializers import StoreCartSerializer
        carrinho = self._carrinho('c-serial', produtos=[(self.de_por, 1), (self.promo_do_dia, 1), (self.sobra, 1)])
        dados = StoreCartSerializer(carrinho).data
        por_nome = {i['product_name']: i['em_oferta'] for i in dados['items']}
        self.assertEqual(por_nome, {'Filé de Frango': False, 'Almôndega': True, 'Sobra': True})

    # --- combo em cupom por categoria -----------------------------------

    def test_grupovip_vale_no_combo_sem_categoria(self):
        """CE-2612081893: 2x combo 59,90, GRUPOVIP 5% → saiu R$ 0,00."""
        _cupom(self.store, 'GRUPOVIP', '5', categorias=[self.combos, self.saladas])
        carrinho = self._carrinho('c-gv', combos=[(self.combo, 2)])
        self.assertEqual(self._desconto(carrinho, 'GRUPOVIP'), Decimal('5.99'))

    def test_combo_com_categoria_propria_segue_a_categoria(self):
        cafe = StoreCategory.objects.create(store=self.store, name='Coffee Break', slug='coffee-break')
        self.combo.category = cafe
        self.combo.save()
        _cupom(self.store, 'SOSALADA', '5', categorias=[self.saladas])
        _cupom(self.store, 'CAFE', '10', categorias=[cafe])
        carrinho = self._carrinho('c-cat', combos=[(self.combo, 1)])
        self.assertEqual(self._desconto(carrinho, 'SOSALADA'), Decimal('0.00'))
        self.assertEqual(self._desconto(carrinho, 'CAFE'), Decimal('5.99'))

    def test_cupom_so_de_saladas_nao_pega_combo(self):
        _cupom(self.store, 'SOSALADA', '5', categorias=[self.saladas])
        carrinho = self._carrinho('c-sal', combos=[(self.combo, 1)])
        self.assertEqual(self._desconto(carrinho, 'SOSALADA'), Decimal('0.00'))

    def test_cupom_sem_escopo_com_combo_nao_conta_o_combo_duas_vezes(self):
        _cupom(self.store, 'TAPAJOS', '10')
        carrinho = self._carrinho('c-mix', produtos=[(self.de_por, 1)], combos=[(self.combo, 1)])
        # 10% de (39,99 + 59,90) = 9,989 → 9,99
        self.assertEqual(self._desconto(carrinho, 'TAPAJOS'), Decimal('9.99'))
