"""
Store order models - StoreOrder, StoreOrderItem.
StoreOrderComboItem has been moved to order_combo_item.py.
"""
import uuid
import secrets
import logging
from decimal import Decimal
from django.conf import settings
from django.db import models
from django.contrib.auth import get_user_model
from django.utils import timezone
from apps.core.models import BaseModel
from apps.whatsapp.utils import get_default_whatsapp_account
from .base import Store

logger = logging.getLogger(__name__)
User = get_user_model()


def build_loyalty_status_line(store, user):
    """Linha de fidelidade anexada à mensagem de pagamento confirmado ('' se n/a)."""
    if not user or not store:
        return ''
    from apps.stores.services.loyalty_service import LoyaltyService
    status = LoyaltyService.get_status(store, user)
    if not status.get('enabled'):
        return ''
    label, label_plural = LoyaltyService.item_labels(store)
    if status['available_rewards'] > 0:
        count = status['available_rewards']
        item_word = label if count == 1 else label_plural
        return f"\n\n🎁 Você tem {count} {item_word} grátis para resgatar!"
    if status['qualified_salads'] > 0:
        return (f"\n\n🎁 Cartão fidelidade: {status['progress']}/{status['threshold']} — "
                f"faltam {status['remaining']} para o próximo {label} grátis!")
    return ''


def _telefone_do_pedido(bruto) -> str:
    """O número como a casa guarda: só dígitos, com o DDI.

    Nunca levanta e nunca inventa. Texto que não é telefone volta como veio —
    recusar um pedido pago por causa do formato do campo seria trocar um
    problema de relatório por uma venda perdida.
    """
    texto = (bruto or '').strip()
    if not texto:
        return ''
    try:
        # ENDEREÇO, não identidade. O aviso de status do pedido sai por este
        # número, e `normalize_phone_number` passou a acrescentar o nono dígito
        # (05/09) para colapsar cadastro duplicado.
        #
        # Medido nas 7.640 mensagens da base antes de decidir: enviando SEM o
        # nono dígito, 4.335 saíram e 65 falharam (1,5%); COM ele, 290 saíram e
        # 117 falharam (29%). Vinte vezes mais falha. O que garante entrega é o
        # DDI — esse sim entra, porque sem ele a Meta recusa e em agosto isso
        # calou todas as notificações da loja.
        #
        # Quem colapsa a identidade é a leitura (`normalize_phone_number` nas
        # comparações), sem tocar no endereço.
        from apps.core.utils import telefone_para_envio_e164
        return telefone_para_envio_e164(texto) or texto
    except Exception:
        return texto


class StoreOrder(BaseModel):
    """
    Order model for any store.
    Comprehensive order tracking with payment and delivery integration.
    """

    # O segundo elemento é o que `get_status_display()` devolve, e é o texto
    # que chega na home do painel, no app e no e-mail do cliente. Estava em
    # inglês: o dono via "Cancelled" e "Delivered" na própria loja.
    #
    # O VALOR (primeiro elemento) não muda — filtros da API, o kanban que casa
    # por `status`, os webhooks de pagamento e tudo já gravado no banco
    # continuam iguais. Traduzir o rótulo é apresentação; mudar o valor seria
    # migração de dados.
    class OrderStatus(models.TextChoices):
        PENDING = 'pending', 'Pendente'
        CONFIRMED = 'confirmed', 'Confirmado'
        PROCESSING = 'processing', 'Processando'
        PAID = 'paid', 'Pago'
        PREPARING = 'preparing', 'Em preparo'
        READY = 'ready', 'Pronto'
        SHIPPED = 'shipped', 'Despachado'
        OUT_FOR_DELIVERY = 'out_for_delivery', 'Saiu para entrega'
        DELIVERED = 'delivered', 'Entregue'
        COMPLETED = 'completed', 'Concluído'
        CANCELLED = 'cancelled', 'Cancelado'
        REFUNDED = 'refunded', 'Estornado'
        FAILED = 'failed', 'Falhou'

    class PaymentStatus(models.TextChoices):
        PENDING = 'pending', 'Pendente'
        PROCESSING = 'processing', 'Processando'
        PAID = 'paid', 'Pago'
        FAILED = 'failed', 'Falhou'
        REFUNDED = 'refunded', 'Estornado'
        PARTIALLY_REFUNDED = 'partially_refunded', 'Estornado em parte'
        # Pedido cancelado sem estorno pelo gateway: venda de balcão desfeita,
        # dinheiro devolvido na mão, PIX que nunca chegou a ser pago. Sem este
        # estado o pedido ficava 'paid' para sempre e entrava no faturamento.
        CANCELLED = 'cancelled', 'Cancelado'

    class DeliveryMethod(models.TextChoices):
        DELIVERY = 'delivery', 'Entrega'
        PICKUP = 'pickup', 'Retirada'
        DIGITAL = 'digital', 'Entrega digital'

    store = models.ForeignKey(
        Store,
        on_delete=models.CASCADE,
        related_name='orders'
    )

    # Order number
    order_number = models.CharField(max_length=50, unique=True, db_index=True)

    # Security token for public access
    access_token = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        default='',
        blank=True,
        help_text='Secure token for public order access'
    )

    # Customer
    customer = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='store_orders'
    )
    customer_name = models.CharField(max_length=255)
    customer_email = models.EmailField(blank=True)
    customer_phone = models.CharField(max_length=20)

    # Status
    status = models.CharField(
        max_length=20,
        choices=OrderStatus.choices,
        default=OrderStatus.PENDING
    )
    payment_status = models.CharField(
        max_length=20,
        choices=PaymentStatus.choices,
        default=PaymentStatus.PENDING
    )

    # Pricing
    subtotal = models.DecimalField(max_digits=10, decimal_places=2)
    discount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    coupon_code = models.CharField(max_length=50, blank=True)
    tax = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    delivery_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    # Acréscimo cobrado do cliente por pagar com vale. Coluna própria, não
    # `metadata`: é dinheiro, e dinheiro que o relatório precisa somar não pode
    # viver num JSON. Zero em todo pedido que não é vale.
    voucher_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    # Parte do `discount` que o app de entrega (99Food, iFood) bancou. Está
    # DENTRO de `discount` — `total` continua sendo o que o cliente paga, que é
    # o que o caixa e a cobrança conferem —, mas não reduz a receita da loja:
    # `metrics.valor_de_venda` soma de volta. Zero em pedido que não é de app.
    platform_discount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=10, decimal_places=2)

    # Payment
    payment_method = models.CharField(max_length=50, blank=True)
    payment_id = models.CharField(max_length=255, blank=True, db_index=True)
    payment_preference_id = models.CharField(max_length=255, blank=True)
    pix_code = models.TextField(blank=True)
    pix_qr_code = models.TextField(blank=True)
    pix_expires_at = models.DateTimeField(null=True, blank=True)
    pix_ticket_url = models.URLField(max_length=500, blank=True)
    # Troco do pagamento em dinheiro. `None` = ninguém perguntou; `0` = o
    # cliente disse que não precisa; `> 0` = "troco para" este valor (nunca
    # abaixo do total). Regra de entrada em `services/troco.py`.
    change_for = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    # Delivery
    delivery_method = models.CharField(
        max_length=20,
        choices=DeliveryMethod.choices,
        default=DeliveryMethod.DELIVERY
    )
    delivery_address = models.JSONField(default=dict, blank=True)
    delivery_notes = models.TextField(blank=True)
    scheduled_date = models.DateField(null=True, blank=True)
    scheduled_time = models.CharField(max_length=50, blank=True)

    # Tracking
    tracking_code = models.CharField(max_length=100, blank=True)
    tracking_url = models.URLField(blank=True)
    carrier = models.CharField(max_length=100, blank=True)

    # External delivery provider (e.g. toca-delivery SaaS)
    external_delivery_provider = models.CharField(max_length=50, blank=True, default='')
    external_delivery_id = models.CharField(max_length=100, blank=True, default='', db_index=True)
    external_delivery_code = models.CharField(max_length=30, blank=True, default='')
    external_delivery_status = models.CharField(max_length=30, blank=True, default='')
    external_delivery_url = models.URLField(max_length=500, blank=True, default='')

    # Notes
    customer_notes = models.TextField(blank=True)
    internal_notes = models.TextField(blank=True)

    # Timestamps for status tracking
    confirmed_at = models.DateTimeField(null=True, blank=True)
    processing_at = models.DateTimeField(null=True, blank=True)
    preparing_at = models.DateTimeField(null=True, blank=True)
    ready_at = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    shipped_at = models.DateTimeField(null=True, blank=True)
    out_for_delivery_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    picked_up_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    refunded_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=140, blank=True, default='')
    # Minutos de preparo previstos, FOTOGRAFADOS do `Store.default_prep_minutes`
    # quando o pedido entra em preparo. Mudar o padrão da loja depois não mexe
    # na previsão de quem já está no fogo. Previsão = preparing_at + isto.
    prep_minutes = models.PositiveSmallIntegerField(null=True, blank=True)

    # ── BI Fase 2: colunas denormalizadas (fonte: metadata/delivery_address) ──
    # Canal do pedido: web / whatsapp / pdv / app / instagram. Derivado no
    # save() do create a partir de metadata.source; indexável para relatórios.
    source = models.CharField(max_length=20, blank=True, default='', db_index=True)
    delivery_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    delivery_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)

    # PDV: desconto manual e acréscimo
    manual_discount_type = models.CharField(
        max_length=10,
        choices=[('percent', '%'), ('fixed', 'R$')],
        null=True,
        blank=True,
        verbose_name='Tipo de Desconto Manual',
    )
    manual_discount_value = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=0,
        verbose_name='Valor do Desconto Manual',
    )
    manual_discount_reason = models.CharField(
        max_length=255,
        blank=True,
        verbose_name='Motivo do Desconto',
    )
    surcharge_value = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=0,
        verbose_name='Valor do Acréscimo',
    )
    surcharge_reason = models.CharField(
        max_length=255,
        blank=True,
        verbose_name='Motivo do Acréscimo',
    )
    # Quem levou o pedido — atribuído no quadro, base do ranking de entregas.
    entregador = models.ForeignKey(
        'stores.Entregador', null=True, blank=True, on_delete=models.SET_NULL, related_name='entregas',
    )
    created_by_staff = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_orders',
        verbose_name='Criado por (staff)',
    )

    # Metadata
    metadata = models.JSONField(default=dict, blank=True)

    # Delivery provider tracking
    DELIVERY_PROVIDER_CHOICES = [
        ('none', 'None'),
        ('toca', 'Toca Delivery'),
        ('uber', 'Uber Eats'),
    ]
    delivery_provider = models.CharField(
        max_length=10,
        choices=DELIVERY_PROVIDER_CHOICES,
        default='none',
        db_index=True,
    )

    # Uber delivery fields
    uber_delivery_request_id = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        db_index=True,
        help_text="Uber's delivery request ID",
    )
    uber_driver_id = models.CharField(
        max_length=255,
        blank=True,
        null=True,
    )
    uber_driver_name = models.CharField(
        max_length=255,
        blank=True,
    )
    uber_driver_phone = models.CharField(
        max_length=20,
        blank=True,
    )
    uber_vehicle_info = models.CharField(
        max_length=255,
        blank=True,
    )
    uber_eta_minutes = models.IntegerField(
        blank=True,
        null=True,
    )
    uber_pickup_instructions = models.TextField(
        blank=True,
    )
    uber_created_at = models.DateTimeField(
        blank=True,
        null=True,
    )

    class Meta:
        db_table = 'store_orders'
        verbose_name = 'Store Order'
        verbose_name_plural = 'Store Orders'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['store', 'status']),
            models.Index(fields=['store', 'payment_status']),
            models.Index(fields=['customer_phone']),
            models.Index(fields=['customer_email']),
            models.Index(fields=['customer', 'store'], name='order_customer_store_idx'),
            models.Index(fields=['store', 'created_at'], name='order_store_created_idx'),
            # Dashboard filtra status + janela (pending/cancelled_7d) por loja.
            models.Index(fields=['store', 'status', 'created_at'], name='order_store_stat_created_idx'),
            models.Index(fields=['delivery_provider']),
            models.Index(fields=['uber_delivery_request_id']),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(subtotal__gte=0), name='order_subtotal_gte_0'),
            models.CheckConstraint(condition=models.Q(discount__gte=0), name='order_discount_gte_0'),
            models.CheckConstraint(condition=models.Q(total__gte=0), name='order_total_gte_0'),
            models.CheckConstraint(condition=models.Q(delivery_fee__gte=0), name='order_delivery_fee_gte_0'),
            models.CheckConstraint(condition=models.Q(tax__gte=0), name='order_tax_gte_0'),
        ]

    def __str__(self):
        return f"{self.store.name} - Order #{self.order_number}"

    # metadata.source cru → canal canônico da coluna `source`
    _SOURCE_MAP_PREFIXES = (('whatsapp', 'whatsapp'), ('dashboard', 'pdv'), ('pdv', 'pdv'))

    def save(self, *args, **kwargs):
        # O telefone entra em UM formato só, sempre.
        #
        # Aqui e não no checkout porque são SETE caminhos que criam pedido —
        # site, PDV, bot do WhatsApp, link de pagamento, painel, importação,
        # agente — e consertar um deixa os outros seis livres para recriar o
        # problema. Este `save` é o único ponto por onde todos passam.
        #
        # O estrago era invisível e caro: 121 dos 160 pedidos da Cê gravaram o
        # número sem o DDI, e sete clientes viraram duas pessoas cada. Toda
        # contagem por cliente passava a mentir — a melhor cliente da loja
        # aparecia com metade do que gastou e não subia em ranking nenhum.
        self.customer_phone = _telefone_do_pedido(self.customer_phone)
        if 'update_fields' in kwargs and kwargs['update_fields'] is not None:
            # `update_fields` não grava o que não está na lista: sem isto, um
            # save parcial de outro campo descartaria a normalização acima em
            # silêncio.
            campos = set(kwargs['update_fields'])
            if 'customer_phone' in campos:
                kwargs['update_fields'] = campos

        self._fotografar_tempo_de_preparo(kwargs)

        numero_sorteado = not self.order_number
        if numero_sorteado:
            self.order_number = self.generate_order_number()
        if not self.access_token:
            self.access_token = self.generate_access_token()
        if self._state.adding:
            # BI Fase 2: canal e coordenadas denormalizados no create — os
            # relatórios param de depender de JSON não indexável.
            if not self.source:
                raw = str((self.metadata or {}).get('source') or '')
                self.source = next(
                    (canonical for prefix, canonical in self._SOURCE_MAP_PREFIXES if raw.startswith(prefix)),
                    'web',
                )
            if self.delivery_lat is None or self.delivery_lng is None:
                addr = self.delivery_address or {}
                lat, lng = addr.get('lat'), addr.get('lng')
                if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
                    self.delivery_lat = lat
                    self.delivery_lng = lng
        if not (numero_sorteado and self._state.adding):
            super().save(*args, **kwargs)
            return
        # O sufixo tem 10 mil valores por loja/dia e `order_number` é único no
        # banco inteiro: uma colisão virava erro 500 no checkout. Sorteia de
        # novo dentro de um savepoint (o checkout já está numa transação).
        # Só para número sorteado aqui — quem informou o número recebe o erro.
        from django.db import IntegrityError, transaction
        for tentativa in range(5):
            try:
                with transaction.atomic():
                    super().save(*args, **kwargs)
                return
            except IntegrityError as erro:
                if 'order_number' not in str(erro) or tentativa == 4:
                    raise
                self.order_number = self.generate_order_number()

    def _fotografar_tempo_de_preparo(self, kwargs):
        """Entrou em preparo sem previsão: copia o tempo padrão da loja.

        No `save` e não no `update_status` porque há mais de um caminho que
        muda status (painel, KDS, bot). Só uma vez: com `prep_minutes`
        preenchido (inclusive 0 = loja sem tempo padrão), não relê a loja.
        """
        if (
            self.prep_minutes is not None
            or self.status != self.OrderStatus.PREPARING
            or not self.preparing_at
            or not self.store_id
        ):
            return
        try:
            self.prep_minutes = int(getattr(self.store, 'default_prep_minutes', 0) or 0)
        except (TypeError, ValueError):
            self.prep_minutes = 0
        if kwargs.get('update_fields') is not None:
            kwargs['update_fields'] = set(kwargs['update_fields']) | {'prep_minutes'}

    @property
    def amount_paid(self):
        """Total efetivamente recebido = soma dos StorePayment 'completed'.

        DERIVADO (sem campo físico) — fonte da verdade das cobranças é o
        StorePayment (Fase 3, Opção A). Usa a annotation `amount_paid_agg` do
        queryset quando presente (anti-N+1 em listas); senão agrega on-demand.
        """
        annotated = getattr(self, 'amount_paid_agg', None)
        if annotated is not None:
            return Decimal(annotated).quantize(Decimal('0.01'))
        total = self.payments.filter(status='completed').aggregate(
            t=models.Sum('amount')
        )['t']
        return (total or Decimal('0.00')).quantize(Decimal('0.01'))

    @property
    def amount_due(self):
        """Quanto ainda falta receber.

        O RÓTULO MANDA. `payment_status='paid'` é a fonte da verdade do
        dinheiro em todo o sistema — é o que a receita usa
        (`metrics/definicoes.py`) e o que o caixa usa (`models/cash.py`).
        Nenhum dos dois lê `StorePayment`.

        Sem isto, o pedido pago em DINHEIRO ficava devendo para sempre: a
        grana veio na mão, não passou por cobrança nenhuma, e `amount_paid`
        continuava zero. O modal anunciava "Falta receber R$ 41,32" num
        pedido entregue e já faturado — 91 pedidos em 5 lojas, R$ 9.243,79
        (medido em 09/09/2026).

        Fora o rótulo `paid`, o saldo sai das cobranças como sempre: é assim
        que o PIX parcial sabe pedir o resto.
        """
        # ...mas SÓ quando não houve cobrança nenhuma. `_sync_with_order`
        # marca `paid` já na primeira cobrança quitada, mesmo parcial: se o
        # rótulo zerasse o saldo aí, um PIX de R$ 30 num pedido de R$ 100
        # apagaria os R$ 70 e o dono perderia o "cobrar a diferença".
        # Havendo cobrança, ela é a verdade mais fina.
        if self.payment_status == self.PaymentStatus.PAID and self.amount_paid <= Decimal('0.00'):
            return Decimal('0.00')
        due = (self.total or Decimal('0.00')) - self.amount_paid
        if due < Decimal('0.00'):
            due = Decimal('0.00')
        return due.quantize(Decimal('0.01'))

    @property
    def is_fully_paid(self):
        """True quando o pedido está quitado — pelo rótulo ou pelas cobranças.

        `amount_paid` NÃO é ajustado junto: ele continua sendo o dinheiro que
        de fato passou por cobrança. Quem responde "está pago?" é o rótulo;
        quem responde "quanto entrou pelo gateway?" é o `amount_paid`. São
        perguntas diferentes e mentir num para fechar o outro esconderia,
        por exemplo, o PIX que nunca caiu.
        """
        if self.payment_status == self.PaymentStatus.PAID and self.amount_paid <= Decimal('0.00'):
            return True
        return self.amount_paid >= (self.total or Decimal('0.00'))

    def recalculate_totals(self, save=True):
        """Fonte da verdade do total. Soma os itens em subtotal e aplica a
        fórmula canônica: total = subtotal - discount + tax + delivery_fee
        + surcharge_value + voucher_fee, com piso em 0. Não aceita total do
        cliente.

        🚨 `voucher_fee` PRECISA estar aqui: sem ele, qualquer edição do pedido
        no painel (trocar item, ajustar frete) recalculava o total e APAGAVA o
        acréscimo do vale em silêncio — o pedido passava a valer menos do que
        a cobrança que já tinha saído."""
        from decimal import Decimal
        subtotal = sum((item.subtotal for item in self.items.all()), Decimal('0.00'))
        self.subtotal = subtotal
        total = (
            subtotal
            - (self.discount or Decimal('0.00'))
            + (self.tax or Decimal('0.00'))
            + (self.delivery_fee or Decimal('0.00'))
            + (self.surcharge_value or Decimal('0.00'))
            + (self.voucher_fee or Decimal('0.00'))
        )
        if total < Decimal('0.00'):
            total = Decimal('0.00')
        self.total = total
        if save:
            self.save(update_fields=['subtotal', 'total', 'updated_at'])
        return self.total

    def generate_order_number(self):
        """Generate unique order number using CSPRNG suffix (10k possibilities)."""
        prefix = self.store.slug[:3].upper() if self.store else 'ORD'
        timestamp = timezone.now().strftime('%y%m%d')
        random_suffix = f'{secrets.randbelow(10000):04d}'
        return f"{prefix}{timestamp}{random_suffix}"

    @staticmethod
    def generate_access_token():
        """Generate a secure random access token."""
        import secrets
        return secrets.token_urlsafe(32)

    def update_status(self, new_status: str, notify: bool = True):
        """Update order status and optionally send notifications."""
        old_status = self.status
        self.status = new_status

        # Set timestamp for each status
        if new_status == self.OrderStatus.CONFIRMED:
            self.confirmed_at = timezone.now()
        elif new_status == self.OrderStatus.PROCESSING:
            self.processing_at = timezone.now()
        elif new_status == self.OrderStatus.PAID:
            self.paid_at = timezone.now()
            self.payment_status = self.PaymentStatus.PAID
        elif new_status == self.OrderStatus.PREPARING:
            self.preparing_at = timezone.now()
        elif new_status == self.OrderStatus.READY:
            self.ready_at = timezone.now()
        elif new_status == self.OrderStatus.SHIPPED:
            self.shipped_at = timezone.now()
        elif new_status == self.OrderStatus.OUT_FOR_DELIVERY:
            self.out_for_delivery_at = timezone.now()
        elif new_status == self.OrderStatus.DELIVERED:
            self.delivered_at = timezone.now()
        elif new_status == self.OrderStatus.CANCELLED:
            self.cancelled_at = timezone.now()

        # Pagamento na entrega/retirada: pedidos em dinheiro nascem 'pending' e nunca
        # passam pelo status PAID; ao serem entregues/concluídos o dinheiro foi recebido
        # → marca pago p/ entrarem no faturamento (a receita filtra payment_status=paid,
        # então sem isto a venda em dinheiro zerava nos relatórios). NÃO toca pedidos
        # online (pix/cartão), que pagam via webhook antes da entrega.
        from apps.stores.formas_de_pagamento import PAGOS_NA_ENTREGA as OFFLINE_PAYMENT_METHODS
        RECEIVED_STATUSES = {self.OrderStatus.DELIVERED, self.OrderStatus.COMPLETED}
        if (
            new_status in RECEIVED_STATUSES
            and self.payment_method in OFFLINE_PAYMENT_METHODS
            and self.payment_status != self.PaymentStatus.PAID
        ):
            self.payment_status = self.PaymentStatus.PAID
            if not self.paid_at:
                self.paid_at = timezone.now()

        self.save()

        if notify:
            self.send_status_webhook(old_status, new_status)
            self._trigger_status_email_automation(new_status)
            # WhatsApp notification is dispatched via post_save signal → Celery task
            # (notify_order_status_change) to avoid duplicate sends. Do NOT call
            # _trigger_status_whatsapp_notification() here — it would fire twice
            # for stores that have AutoMessage templates configured.

        return self

    def _trigger_status_email_automation(self, new_status: str):
        """Trigger email automation based on status change."""
        try:
            from apps.stores.services.checkout_service import trigger_order_email_automation

            status_trigger_map = {
                self.OrderStatus.CONFIRMED: 'order_confirmed',
                self.OrderStatus.PAID: 'payment_confirmed',
                self.OrderStatus.SHIPPED: 'order_shipped',
                self.OrderStatus.OUT_FOR_DELIVERY: 'order_shipped',
                self.OrderStatus.DELIVERED: 'order_delivered',
                self.OrderStatus.CANCELLED: 'order_cancelled',
            }

            trigger_type = status_trigger_map.get(new_status)
            if trigger_type:
                extra_context = {}
                if new_status in [self.OrderStatus.SHIPPED, self.OrderStatus.OUT_FOR_DELIVERY]:
                    extra_context = {
                        'tracking_code': self.tracking_code or '',
                        'tracking_url': self.tracking_url or '',
                        'carrier': self.carrier or '',
                    }
                trigger_order_email_automation(self, trigger_type, extra_context)
        except Exception as e:
            logger.error(f"Failed to trigger email automation for order {self.order_number}: {e}")

    def _trigger_status_whatsapp_notification(self, new_status: str):
        """Trigger WhatsApp notification based on status change."""
        logger.info(f"[WhatsAppNotification] START - Order {self.order_number}, Status: {new_status}, notify_enabled={bool(new_status)}")
        
        if not self.customer_phone:
            logger.warning(f"[WhatsAppNotification] RETURN: No customer phone for order {self.order_number}")
            return

        # "Silenciar notificações" vale para TODOS os status do pedido, por
        # qualquer porta. Este caminho de reserva nunca olhou a flag: a loja
        # silenciava a venda de balcão e o cliente recebia assim mesmo.
        metadata = self.metadata if isinstance(self.metadata, dict) else {}
        if metadata.get('suppress_notifications'):
            logger.info(
                f"[WhatsAppNotification] RETURN: pedido {self.order_number} silenciado pela loja"
            )
            return

        default_message_map = {
            self.OrderStatus.PROCESSING: "⏳ *Pedido em Processamento!*\n\nOlá {customer_name}!\n\nSeu pedido #{order_number} está sendo processado!",
            self.OrderStatus.CONFIRMED: "✅ *Pedido Confirmado!*\n\nOlá {customer_name}! Seu pedido #{order_number} foi confirmado e logo começaremos a preparar. 🙌",
            self.OrderStatus.PAID: "💰 *Pagamento Confirmado!*\n\nOlá {customer_name}!\n\nO pagamento do pedido #{order_number} foi confirmado!",
            self.OrderStatus.PREPARING: "👨‍🍳 *Seu pedido está sendo preparado!*\n\nOlá {customer_name}! O pedido #{order_number} está na cozinha. Em breve estará pronto!",
            self.OrderStatus.READY: "📦 *Pedido Pronto!*\n\nOlá {customer_name}!\n\nSeu pedido #{order_number} está pronto!",
            self.OrderStatus.SHIPPED: "🚚 *Pedido Enviado!*\n\nOlá {customer_name}!\n\nSeu pedido #{order_number} foi enviado!",
            self.OrderStatus.OUT_FOR_DELIVERY: "🛵 *Pedido saiu para entrega!*\n\nOlá {customer_name}! Seu pedido #{order_number} saiu para entrega. Fique de olho! 👀",
            self.OrderStatus.DELIVERED: "📦 *Pedido entregue!*\n\nOlá {customer_name}! Seu pedido #{order_number} foi entregue. Não se esqueça de nos avaliar! Sua opinião é muito importante para nós. 🌟",
            self.OrderStatus.COMPLETED: "✨ *Pedido Finalizado!*\n\nOlá {customer_name}!\n\nObrigado pela sua compra #{order_number}!",
            self.OrderStatus.CANCELLED: "❌ *Pedido Cancelado*\n\nOlá {customer_name}!\n\nSeu pedido #{order_number} foi cancelado.",
            self.OrderStatus.REFUNDED: "💳 *Pedido Reembolsado!*\n\nOlá {customer_name}!\n\nSeu pedido #{order_number} foi reembolsado!",
        }

        # Allow store to override the 4 main delivery status messages
        custom_templates = {}
        if self.store and isinstance(self.store.metadata, dict):
            custom_templates = self.store.metadata.get('whatsapp_messages', {})

        status_message_map = {**default_message_map}
        template_key_map = {
            self.OrderStatus.PROCESSING: 'processing',
            self.OrderStatus.CONFIRMED: 'confirmed',
            self.OrderStatus.PAID: 'paid',
            self.OrderStatus.PREPARING: 'preparing',
            self.OrderStatus.READY: 'ready',
            self.OrderStatus.OUT_FOR_DELIVERY: 'out_for_delivery',
            self.OrderStatus.DELIVERED: 'delivered',
            self.OrderStatus.COMPLETED: 'completed',
            self.OrderStatus.CANCELLED: 'cancelled',
        }
        for status_val, tpl_key in template_key_map.items():
            if custom_templates.get(tpl_key, '').strip():
                status_message_map[status_val] = custom_templates[tpl_key].strip()

        message_template = status_message_map.get(new_status)
        if not message_template:
            logger.warning(f"[WhatsAppNotification] RETURN: No template for status: {new_status}")
            return

        notification_key = f'whatsapp_notification_{new_status}'
        if self.metadata.get(notification_key):
            logger.info(f"[WhatsAppNotification] RETURN: Notification already sent - order {self.order_number}, status {new_status}")
            return

        try:
            # Format message
            message_text = message_template.format(
                customer_name=self.customer_name or 'Cliente',
                order_number=self.order_number,
            )
            from apps.automation.textos_de_aviso import com_link_para_acompanhar
            message_text = com_link_para_acompanhar(message_text, self, new_status)
            if new_status == self.OrderStatus.PAID:
                message_text += build_loyalty_status_line(
                    self.store, self.customer if self.customer_id else None)
            logger.info(f"[WhatsAppNotification] ✓ Message template formatted successfully")

            # Normalize phone
            # Número de ENVIO (sem dígito inventado) — ver `_telefone_do_pedido`.
            from apps.core.utils import telefone_para_envio_e164
            phone = telefone_para_envio_e164(self.customer_phone or '')
            logger.info(f"[WhatsAppNotification] ✓ Phone normalization: {self.customer_phone} → {phone}")
            
            if not phone:
                logger.warning(f"[WhatsAppNotification] RETURN: Invalid phone number {self.customer_phone}")
                return

            # Get WhatsApp account
            from apps.whatsapp.services import MessageService

            account = None
            if self.store:
                logger.info(f"[WhatsAppNotification] → Checking store {self.store.id} for linked account...")
                account = self.store.get_whatsapp_account()
                if account:
                    logger.info(f"[WhatsAppNotification] ✓ Got account from store: {account.id}")
            
            if not account and self.store is None:
                # Default global SÓ para pedido sem loja (legado). Pedido de
                # loja sem conta vinculada NÃO pode sair pelo número de outro
                # tenant (o default aponta pro número de uma loja real).
                logger.info(f"[WhatsAppNotification] → No store, trying default...")
                account = get_default_whatsapp_account(create_if_missing=False)
                if account:
                    logger.info(f"[WhatsAppNotification] ✓ Got default account: {account.id}")

            if not account:
                logger.warning(f"[WhatsAppNotification] RETURN: No WhatsApp account found (store: {self.store}, default: None)")
                return
                
            if not getattr(account, 'phone_number_id', None):
                logger.warning(f"[WhatsAppNotification] RETURN: Account {account.id} missing phone_number_id")
                return

            # Send message
            logger.info(f"[WhatsAppNotification] → Sending message...")
            logger.info(f"  account_id={account.id}, to={phone}, store={self.store.slug if self.store else 'N/A'}")
            
            # Pelo canal das automáticas: ele grava a mensagem, marca como
            # automática (não tira o cliente da Fila humana) e aplica o modo
            # humano — atendente na conversa cala o aviso.
            from apps.automation.mensageiro import enviar_texto

            enviar_texto(
                account,
                phone,
                message_text,
                evento=f'order_{new_status}',
                extra={
                    'source': 'store_order_notification',
                    'order_id': str(self.id),
                    'order_number': self.order_number,
                    'customer_name': self.customer_name or '',
                },
            )
            
            logger.info(f"[WhatsAppNotification] ✓ Message sent successfully!")

            # Update metadata
            self.metadata[notification_key] = timezone.now().isoformat()
            self.save(update_fields=['metadata'])
            logger.info(f"[WhatsAppNotification] ✓ Metadata updated and saved")

        except Exception as e:
            logger.error(f"[WhatsAppNotification] ✗ EXCEPTION: {e}", exc_info=True)
            # Don't re-raise, just log it
            pass

    def send_status_webhook(self, old_status: str, new_status: str):
        """Send webhook notification for status change."""
        try:
            from apps.stores.services import webhook_service

            event_map = {
                self.OrderStatus.CONFIRMED: 'order.updated',
                self.OrderStatus.PAID: 'order.paid',
                self.OrderStatus.SHIPPED: 'order.shipped',
                self.OrderStatus.DELIVERED: 'order.delivered',
                self.OrderStatus.CANCELLED: 'order.cancelled',
            }

            event = event_map.get(new_status, 'order.updated')
            webhook_service.trigger_webhooks(self.store, event, {
                'order_id': str(self.id),
                'order_number': self.order_number,
                'old_status': old_status,
                'new_status': new_status,
            })
        except Exception as e:
            logger.error(f"Failed to send webhook for order {self.order_number}: {e}")


class StoreOrderItem(models.Model):
    """Individual items in an order."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey(
        StoreOrder,
        on_delete=models.CASCADE,
        related_name='items'
    )

    # Product reference
    product = models.ForeignKey(
        'stores.StoreProduct',
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )
    variant = models.ForeignKey(
        'stores.StoreProductVariant',
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )

    # Denormalized product info
    product_name = models.CharField(max_length=255)
    variant_name = models.CharField(max_length=255, blank=True)
    sku = models.CharField(max_length=100, blank=True)

    # Pricing
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    # Snapshot do cost_price do produto no momento da venda (BI Fase 2)
    unit_cost = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    quantity = models.PositiveIntegerField(default=1)
    subtotal = models.DecimalField(max_digits=10, decimal_places=2)

    # Options
    options = models.JSONField(default=dict, blank=True)
    notes = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'store_order_items'
        verbose_name = 'Order Item'
        verbose_name_plural = 'Order Items'

    def __str__(self):
        return f"{self.quantity}x {self.product_name}"

    def save(self, *args, **kwargs):
        self.subtotal = self.unit_price * self.quantity
        # Snapshot do custo no momento da venda — margem histórica exata,
        # imune a edições futuras do cost_price do produto.
        if self._state.adding and self.unit_cost is None and self.product_id:
            cost = getattr(self.product, 'cost_price', None)
            if cost:
                self.unit_cost = cost
        super().save(*args, **kwargs)
