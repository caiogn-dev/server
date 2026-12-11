"""
Store coupon model.
"""
import uuid
from decimal import Decimal
from django.db import models
from django.utils import timezone


class StoreCoupon(models.Model):
    """Discount coupons for a store."""

    class DiscountType(models.TextChoices):
        PERCENTAGE = 'percentage', 'Percentage'
        FIXED = 'fixed', 'Fixed Amount'
        # Zera o frete no checkout; não desconta nada do subtotal (roleta, 11/12).
        FREE_DELIVERY = 'free_delivery', 'Frete grátis'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(
        'stores.Store',
        on_delete=models.CASCADE,
        related_name='coupons'
    )
    code = models.CharField(max_length=50, db_index=True)
    description = models.TextField(blank=True)
    discount_type = models.CharField(
        max_length=20,
        choices=DiscountType.choices,
        default=DiscountType.PERCENTAGE
    )
    discount_value = models.DecimalField(max_digits=10, decimal_places=2)
    min_purchase = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    max_discount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    usage_limit = models.PositiveIntegerField(null=True, blank=True)
    usage_limit_per_user = models.PositiveIntegerField(null=True, blank=True)
    used_count = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    # Uso livre (ex.: indicação: {'type': 'referral', 'referrer_phone': ...})
    metadata = models.JSONField(default=dict, blank=True)
    valid_from = models.DateTimeField()
    valid_until = models.DateTimeField()
    first_order_only = models.BooleanField(default=False)
    is_featured = models.BooleanField(default=False, help_text='Exibir como banner no cardápio')
    applicable_categories = models.JSONField(default=list, blank=True)
    applicable_products = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'store_coupons'
        verbose_name = 'Store Coupon'
        verbose_name_plural = 'Store Coupons'
        unique_together = ['store', 'code']
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.store.name} - {self.code}"

    @property
    def telefone_do_cupom(self) -> str:
        """Telefone dono do cupom (prêmio da roleta). Vazio = vale para qualquer um."""
        return str((self.metadata or {}).get('telefone') or '')

    def _recusa_por_telefone(self, customer_phone):
        """Cupom preso a um número recusa qualquer outro — e a falta de número.

        Sem isso o prêmio da roleta, que é "só dele", vaza no grupo da família.
        """
        dono = self.telefone_do_cupom
        if not dono:
            return None
        from apps.core.utils import normalize_phone_number, phone_variants
        recusa = f'Este cupom é do número final {"".join(filter(str.isdigit, dono))[-4:]}'
        if not customer_phone:
            return recusa
        informado = set(phone_variants(customer_phone))
        normalizado = normalize_phone_number(customer_phone)
        if normalizado:
            informado.add(normalizado)
        if informado & set(phone_variants(dono)):
            return None
        return recusa

    def _identity_filter(self, user=None, customer_phone=None):
        """Filtro de pedidos do mesmo cliente (logado OU guest por telefone).

        🚨 O telefone entra por VARIANTES, nunca por igualdade. O pedido grava
        `5563991112222` (o `save` do StoreOrder normaliza com o DDI) e o
        checkout valida o cupom com o que o cliente digitou — `63991112222`.
        Comparando direto, as duas formas nunca casavam: `first_order_only` e
        `usage_limit_per_user` deixavam de bloquear qualquer guest, e o cupom
        de primeira compra virava reutilizável para sempre.

        É a mesma armadilha que sumiu com o cashback de um lote em 09/set.
        `phone_variants` é a fonte única disso — o docstring dela manda usar
        em QUALQUER lookup por telefone.
        """
        from django.db.models import Q
        from apps.core.utils import phone_variants
        q = Q()
        if user is not None and getattr(user, 'is_authenticated', False):
            q |= Q(customer=user)
        if customer_phone:
            variantes = phone_variants(customer_phone)
            if variantes:
                q |= Q(customer_phone__in=variantes)
        return q

    def pedidos_de_verdade(self, user=None, customer_phone=None):
        """Pedidos reais deste cliente na loja (None sem identidade)."""
        identity = self._identity_filter(user=user, customer_phone=customer_phone)
        if not identity:
            return None
        from django.db.models import Q
        from .order import StoreOrder
        # metrics-ok: regra de VALIDADE de cupom, nao calculo de faturamento.
        return StoreOrder.objects.filter(identity, store=self.store).filter(
            Q(payment_status='paid') | ~Q(status__in=['pending', 'cancelled', 'failed'])
        )

    def cliente_ja_comprou(self, user=None, customer_phone=None) -> bool:
        """Banner de boas-vindas some para quem já é cliente (28/10)."""
        pedidos = self.pedidos_de_verdade(user=user, customer_phone=customer_phone)
        return bool(pedidos is not None and pedidos.exists())

    def validade_basica(self, subtotal=None):
        """Ativo, dentro da data, com vaga e acima do mínimo — sem olhar QUEM usa.

        É o que `calculate_discount` e o "válido agora" do painel precisam. Eles
        não conhecem o cliente; se chamassem `is_valid()` sem telefone, a trava
        do cupom da roleta recusaria e o desconto sairia R$ 0 com o cupom gasto
        (achado da revisão final, 11/12).
        """
        now = timezone.now()
        if not self.is_active:
            return False, "Cupom inativo"
        if now < self.valid_from:
            return False, "Cupom ainda não está válido"
        if now > self.valid_until:
            return False, "Cupom expirado"
        if self.usage_limit and self.used_count >= self.usage_limit:
            return False, "Limite de uso atingido"
        if subtotal and subtotal < self.min_purchase:
            return False, f"Valor mínimo de R$ {self.min_purchase:.2f}"
        return True, None

    def is_valid(self, subtotal=None, user=None, customer_phone=None):
        """Check if coupon is valid for use.

        `customer_phone` identifica o guest — o checkout do storefront é
        guest-first, então limites por cliente precisam funcionar sem login.
        """
        valido, erro = self.validade_basica(subtotal)
        if not valido:
            return False, erro
        recusa = self._recusa_por_telefone(customer_phone)
        if recusa:
            return False, recusa

        # Pedido "de verdade": pago, ou já andou no funil — pending
        # abandonado, cancelado e FALHO não contam contra o cliente.
        #
        # `failed` entrou aqui depois de um caso real: a cliente aplicou o
        # BEMVINDO10, o pagamento falhou, e três minutos depois ela refez o
        # mesmo pedido — o cupom de primeira compra já estava queimado pela
        # tentativa que nunca virou venda. Tentativa frustrada de pagar não
        # é compra; quem perde é sempre o cliente, que paga a diferença sem
        # entender o motivo.
        real_orders = self.pedidos_de_verdade(user=user, customer_phone=customer_phone)
        if real_orders is not None:
            if self.first_order_only and real_orders.exists():
                return False, "Cupom válido apenas para primeira compra"
            if self.usage_limit_per_user:
                uses = real_orders.filter(coupon_code__iexact=self.code).count()
                if uses >= self.usage_limit_per_user:
                    return False, "Você já usou este cupom o máximo de vezes"

        return True, None

    def _eligible_subtotal(self, subtotal, items=None):
        """Base do desconto respeitando applicable_products/applicable_categories.

        `items`: [{'product_id', 'category_id', 'total'}]. Sem escopo definido
        (ou sem items pra avaliar), a base é o subtotal inteiro.
        """
        product_ids = {str(p) for p in (self.applicable_products or [])}
        category_ids = {str(c) for c in (self.applicable_categories or [])}
        if items is None:
            return subtotal
        # Item já em oferta não ganha cupom por cima (26/11).
        if not product_ids and not category_ids:
            em_oferta = sum((Decimal(str(i.get('total') or 0)) for i in items if i.get('em_oferta')),
                            Decimal('0'))
            return max(subtotal - em_oferta, Decimal('0'))
        eligible = Decimal('0')
        for item in items:
            if item.get('em_oferta'):
                continue
            pid = str(item.get('product_id') or '')
            cid = str(item.get('category_id') or '')
            # Combo sem categoria traz as categorias de combo da loja (09/12).
            extras = {str(c) for c in (item.get('category_ids') or [])}
            if (pid and pid in product_ids) or (cid and cid in category_ids) or (extras & category_ids):
                eligible += Decimal(str(item.get('total') or 0))
        return eligible

    def calculate_discount(self, subtotal, items=None):
        """Calculate discount amount for a given subtotal."""
        if self.discount_type == self.DiscountType.FREE_DELIVERY:
            return Decimal('0.00')
        valid, _ = self.validade_basica(subtotal)
        if not valid:
            return Decimal('0.00')

        base = self._eligible_subtotal(subtotal, items=items)
        if base <= 0:
            return Decimal('0.00')

        if self.discount_type == self.DiscountType.PERCENTAGE:
            discount = base * (self.discount_value / 100)
        else:
            discount = min(self.discount_value, base)

        if self.max_discount:
            discount = min(discount, self.max_discount)

        return min(discount, subtotal)

    def increment_usage(self) -> bool:
        """Atomically increment usage count."""
        from django.db.models import F

        if self.usage_limit:
            updated = StoreCoupon.objects.filter(
                id=self.id, used_count__lt=self.usage_limit
            ).update(used_count=F('used_count') + 1, updated_at=timezone.now())
            return updated > 0
        else:
            StoreCoupon.objects.filter(id=self.id).update(
                used_count=F('used_count') + 1, updated_at=timezone.now()
            )
            return True

    def decrement_usage(self) -> None:
        """Devolve a vaga reservada por `increment_usage()`.

        A reserva acontece no checkout, ANTES do pagamento. Quando o pagamento
        falha, o pedido morre mas a vaga ficava presa: num cupom com
        `usage_limit`, cada tentativa frustrada consumia uma unidade que ninguém
        usou. `used_count__gt=0` no WHERE impede contador negativo se dois
        caminhos de falha chamarem isto para o mesmo pedido.
        """
        from django.db.models import F

        StoreCoupon.objects.filter(id=self.id, used_count__gt=0).update(
            used_count=F('used_count') - 1, updated_at=timezone.now()
        )


class StoreCouponRedemption(models.Model):
    """Trilha cupom×pedido (BI Fase 2). Antes o vínculo era só a string
    coupon_code no pedido — sem FK, sem valor, sem timestamp de resgate."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey('stores.Store', on_delete=models.CASCADE, related_name='coupon_redemptions')
    coupon = models.ForeignKey(StoreCoupon, on_delete=models.SET_NULL, null=True, related_name='redemptions')
    order = models.OneToOneField('stores.StoreOrder', on_delete=models.CASCADE, related_name='coupon_redemption')
    code = models.CharField(max_length=50)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    customer_phone = models.CharField(max_length=20, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'store_coupon_redemptions'
        indexes = [
            models.Index(fields=['store', 'code', '-created_at']),
        ]

    def __str__(self):
        return f"{self.code} → pedido {self.order_id}"
