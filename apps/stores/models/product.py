"""
Store product models - StoreProduct, StoreProductVariant, StoreProductType, StoreWishlist.
"""
import uuid
from django.db import models
from apps.core.utils import build_absolute_media_url
from apps.core.models import BaseModel
from .base import Store
from .category import StoreCategory


class StoreProductType(models.Model):
    """
    Dynamic product type definitions for a store.
    Allows stores to define custom product types (like Molho, Carne, Rondelli).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(
        Store,
        on_delete=models.CASCADE,
        related_name='product_types'
    )

    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=100)
    description = models.TextField(blank=True)

    # Icon/image for this type
    icon = models.CharField(max_length=50, blank=True, help_text="Icon name or emoji")
    image = models.ImageField(upload_to='stores/product_types/', blank=True, null=True)

    # Field definitions for this product type
    custom_fields = models.JSONField(
        default=list,
        blank=True,
        help_text="Custom field definitions for products of this type"
    )

    # Display settings
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    show_in_menu = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'store_product_types'
        verbose_name = 'Product Type'
        verbose_name_plural = 'Product Types'
        unique_together = ['store', 'slug']
        ordering = ['store', 'sort_order', 'name']

    def __str__(self):
        return f"{self.store.name} - {self.name}"


class StoreProduct(BaseModel):
    """
    Generic product model for any store type.
    Supports variants, stock management, dynamic product types, and rich metadata.
    """

    class ProductStatus(models.TextChoices):
        ACTIVE = 'active', 'Active'
        INACTIVE = 'inactive', 'Inactive'
        OUT_OF_STOCK = 'out_of_stock', 'Out of Stock'
        DISCONTINUED = 'discontinued', 'Discontinued'
        # Salvo pela metade (do Prefiro): fora do cardápio como os outros não-ativos.
        DRAFT = 'draft', 'Rascunho'

    store = models.ForeignKey(
        Store,
        on_delete=models.CASCADE,
        related_name='products'
    )
    category = models.ForeignKey(
        StoreCategory,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='products'
    )
    product_type = models.ForeignKey(
        StoreProductType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='products',
        help_text="Product type defines custom fields for this product"
    )
    type_attributes = models.JSONField(
        default=dict,
        blank=True,
        help_text="Values for custom fields defined by the product type"
    )

    # Basic Info
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255)
    description = models.TextField(blank=True)
    short_description = models.CharField(max_length=500, blank=True)

    # SKU and Barcode
    sku = models.CharField(max_length=100, blank=True, db_index=True)
    barcode = models.CharField(max_length=100, blank=True)

    # Pricing
    price = models.DecimalField(max_digits=10, decimal_places=2)
    compare_at_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    cost_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    # Stock
    track_stock = models.BooleanField(default=True)
    stock_quantity = models.IntegerField(default=0)
    low_stock_threshold = models.PositiveIntegerField(default=5)
    allow_backorder = models.BooleanField(default=False)
    # Tira o item do cardápio sozinho quando o estoque zera (e devolve quando
    # repõe). Desligado por padrão: quem não pediu continua vendo "esgotado".
    pausar_ao_zerar = models.BooleanField(default=False)
    # Brinde: preço R$ 0,00 de propósito. Sem isto, produto ativo a zero é erro.
    is_brinde = models.BooleanField(default=False)

    # Status
    status = models.CharField(
        max_length=20,
        choices=ProductStatus.choices,
        default=ProductStatus.ACTIVE
    )
    featured = models.BooleanField(default=False)

    # Promoção que se repete toda semana ("Quarta da Almôndega").
    #
    # O `price` NUNCA é alterado por isto. A alternativa óbvia — uma tarefa que
    # troca o preço no dia e devolve no dia seguinte — é justamente o bug que
    # motivou a feature: em 12/08 a Almôndega Premium ficou a R$ 42,99 depois
    # que a quarta acabou, e ninguém percebeu por dois dias. Se a tarefa que
    # devolve falhar, o preço fica errado indefinidamente.
    #
    # Calculando na leitura não há estado para travar: se nada rodar, nada
    # quebra, porque não há nada rodando.
    promo_price = models.DecimalField(
        'Preço promocional', max_digits=10, decimal_places=2,
        null=True, blank=True,
    )
    promo_weekday = models.PositiveSmallIntegerField(
        'Dia da promoção', null=True, blank=True,
        choices=[(0, 'Segunda'), (1, 'Terça'), (2, 'Quarta'), (3, 'Quinta'),
                 (4, 'Sexta'), (5, 'Sábado'), (6, 'Domingo')],
        help_text='A promoção vale toda semana neste dia.',
    )

    # Pausa rápida (item esgotado): produto fica indisponível até este horário
    paused_until = models.DateTimeField(null=True, blank=True)
    # Quando vende, como sai e quanto por pedido — ver services/regras_de_venda.py.
    regras_de_venda = models.JSONField(default=dict, blank=True)


    def preco_vigente(self):
        """O preço que vale AGORA. Fonte única — vitrine, bot, PDV e checkout.

        O risco desta feature nunca foi o cálculo: é mostrar R$ 30,75 na
        vitrine e cobrar R$ 44,90 no checkout. Por isso existe um método só, e
        quem lê `price` direto para cobrar está errado.

        Cadastro pela metade (promo sem dia, ou dia sem promo) não vale — e
        promo MAIOR que o preço normal não pode aumentar o valor do cliente.
        """
        from django.utils import timezone

        if self.promo_price is None or self.promo_weekday is None:
            return self.price
        if timezone.localtime().weekday() != self.promo_weekday:
            return self.price
        return self.promo_price if self.promo_price < self.price else self.price

    @property
    def em_promocao(self) -> bool:
        return self.preco_vigente() < self.price

    @property
    def em_oferta_do_dia(self) -> bool:
        """Já está em promoção HOJE: cupom e desconto de retirada não entram por cima.

        Promoção do dia da semana ou sobra do dia (`so_hoje`). O "de R$ X" fixo
        (`compare_at_price`) NÃO conta: até 09/12 contava, e o cupom sumia de
        todo item com preço âncora cadastrado (na Cê, 6 produtos e 2 combos) —
        o dono testou o TAPAJOS e não descontou nada.
        """
        return self.em_promocao or bool((self.regras_de_venda or {}).get('so_hoje'))

    def preco_de_referencia(self):
        """O "de R$ X" que acompanha o preço vigente num anúncio, ou None.

        Promoção do dia → o preço normal; senão `compare_at_price` acima do
        vigente → ele. Mora aqui, ao lado de `preco_vigente`, para quem
        ANUNCIA preço (bot, prompt do LLM) nunca precisar ler `price` direto —
        é essa leitura que a peneira de apps/whatsapp/tests/
        test_bot_apresenta_preco_da_promocao.py proíbe.
        """
        vigente = self.preco_vigente()
        if vigente < self.price:
            return self.price
        if self.compare_at_price and self.compare_at_price > vigente:
            return self.compare_at_price
        return None

    @classmethod
    def disponiveis(cls, store=None):
        """A ÚNICA pergunta sobre disponibilidade de produto.

        Existe porque havia duas, e elas discordavam. `status` é o campo que o
        painel escreve; `is_active` vem de `BaseModel` com default=True e
        praticamente ninguém o seta — então filtrar só por `is_active` mostra
        produto que o dono desativou.

        Apontado pelo dono em 13/ago com o "suco 1": desativado no painel,
        oferecido pelo bot. Medido: 24 produtos assim em produção (12 na
        Ivoneth, 6 na Cê Saladas, 4 na Pastita).

        `paused_until` entra junto porque é a pausa de item esgotado que o dono
        usa no meio do expediente — indisponível é indisponível, seja por
        decisão ou por acabar o estoque.
        """
        from django.db.models import Q
        from django.utils import timezone

        qs = cls.objects.filter(is_active=True, status=cls.ProductStatus.ACTIVE)
        if store is not None:
            qs = qs.filter(store=store)
        from apps.stores.services.regras_de_venda import filtro_vende_agora

        # Fora do dia/horário de venda é indisponível para o bot também — ele
        # não pode oferecer o almoço às 20h.
        return qs.filter(
            Q(paused_until__isnull=True) | Q(paused_until__lte=timezone.now())
        ).filter(filtro_vende_agora(timezone.localtime()))

    # Images
    main_image = models.ImageField(upload_to='stores/products/', blank=True, null=True)
    main_image_url = models.URLField(blank=True)
    images = models.JSONField(default=list, blank=True, help_text="List of additional image URLs")

    # SEO
    meta_title = models.CharField(max_length=255, blank=True)
    meta_description = models.TextField(blank=True)

    # Physical properties
    weight = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)
    weight_unit = models.CharField(max_length=10, default='kg')
    dimensions = models.JSONField(default=dict, blank=True)

    # Attributes and Tags
    attributes = models.JSONField(default=dict, blank=True)
    tags = models.JSONField(default=list, blank=True)
    # Dado interno, fora do formulário do produto (que regrava `attributes`
    # inteiro). `apelidos`: como o cliente chama o produto no WhatsApp,
    # ensinado pela tela "O bot não entendeu".
    metadata = models.JSONField(default=dict, blank=True)

    # Sort order and Stats
    sort_order = models.PositiveIntegerField(default=0)
    view_count = models.PositiveIntegerField(default=0)
    sold_count = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = 'store_products'
        verbose_name = 'Store Product'
        verbose_name_plural = 'Store Products'
        unique_together = ['store', 'slug']
        ordering = ['store', 'sort_order', '-created_at']
        indexes = [
            models.Index(fields=['store', 'status']),
            models.Index(fields=['store', 'category']),
            models.Index(fields=['store', 'sku']),
            models.Index(fields=['store', 'category', 'status'], name='product_store_cat_status_idx'),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(price__gte=0), name='product_price_gte_0'),
        ]

    def __str__(self):
        return f"{self.store.name} - {self.name}"

    def get_main_image_url(self):
        if self.main_image:
            return build_absolute_media_url(self.main_image.url)
        return build_absolute_media_url(self.main_image_url or '')

    @property
    def is_on_sale(self):
        return self.compare_at_price and self.compare_at_price > self.price

    @property
    def discount_percentage(self):
        if self.is_on_sale:
            return int(((self.compare_at_price - self.price) / self.compare_at_price) * 100)
        return 0

    @property
    def is_low_stock(self):
        return self.track_stock and self.stock_quantity <= self.low_stock_threshold

    @property
    def is_paused(self):
        if not self.paused_until:
            return False
        from django.utils import timezone
        return self.paused_until > timezone.now()

    @property
    def is_in_stock(self):
        if self.is_paused:
            return False
        if not self.track_stock:
            return True
        return self.stock_quantity > 0 or self.allow_backorder

    def decrement_stock(self, quantity: int = 1):
        """Safely decrement stock quantity."""
        if self.track_stock:
            from django.db.models import F
            StoreProduct.objects.filter(id=self.id).update(
                stock_quantity=F('stock_quantity') - quantity,
                sold_count=F('sold_count') + quantity
            )
            from apps.stores.services.pausa_por_estoque import pausar_se_zerou
            pausar_se_zerou([self.id])
            self.refresh_from_db()


class StoreProductVariant(models.Model):
    """Product variants (size, color, etc.)"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    product = models.ForeignKey(
        StoreProduct,
        on_delete=models.CASCADE,
        related_name='variants'
    )

    name = models.CharField(max_length=255)
    sku = models.CharField(max_length=100, blank=True)
    barcode = models.CharField(max_length=100, blank=True)

    # Pricing
    price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    compare_at_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    # Stock
    stock_quantity = models.IntegerField(default=0)

    # Options — atributos que diferenciam a variante (tamanho, cor, sabor).
    # blank=True: variantes simples (ex.: sabores de molho) não precisam preencher.
    options = models.JSONField(default=dict, blank=True)

    # Image
    image = models.ImageField(upload_to='stores/variants/', blank=True, null=True)
    image_url = models.URLField(blank=True)

    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'store_product_variants'
        verbose_name = 'Product Variant'
        verbose_name_plural = 'Product Variants'
        # sort_order desempata por created_at: quando todas as variantes têm
        # sort_order=0 (dashboard não seta), preserva a ordem de cadastro em vez
        # da ordem arbitrária de UUID do Postgres.
        ordering = ['product', 'sort_order', 'created_at']

    def __str__(self):
        return f"{self.product.name} - {self.name}"

    def get_price(self):
        return self.price if self.price is not None else self.product.price

    def preco_vigente(self):
        """O preço que vale AGORA para este sabor/tamanho — carrinho e robô.

        Sabor com preço próprio manda; sem preço (ou zero), vale o preço
        vigente do produto, com a promoção do dia. Mesma regra que o
        StoreCartItem.unit_price sempre usou — agora num lugar só.
        """
        if self.price:
            return self.price
        return self.product.preco_vigente()

    def get_image_url(self):
        if self.image:
            return build_absolute_media_url(self.image.url)
        if self.image_url:
            return build_absolute_media_url(self.image_url)
        return self.product.get_main_image_url()


class StoreWishlist(models.Model):
    """Customer wishlist for a store."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(
        Store,
        on_delete=models.CASCADE,
        related_name='wishlists'
    )
    customer_phone = models.CharField(max_length=20, db_index=True, blank=True, default='')
    customer_email = models.EmailField(blank=True)
    product = models.ForeignKey(
        StoreProduct,
        on_delete=models.CASCADE,
        related_name='wishlisted_by'
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'store_wishlists'
        verbose_name = 'Wishlist Item'
        verbose_name_plural = 'Wishlist Items'
        unique_together = ['store', 'customer_phone', 'product']

    def __str__(self):
        return f"{self.customer_phone} - {self.product.name}"
