"""
Checkout Service - Unified checkout for all stores.
Handles order creation, payment processing, and stock management.
"""
import logging
import re
import uuid
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlparse
from django.db import models, transaction
from django.db.models import F, Q
from django.utils import timezone
from django.conf import settings
from django.core.validators import validate_email
from django.core.exceptions import ValidationError

from apps.core.services.customer_identity import CustomerIdentityService

_PLACEHOLDER_EMAIL_DOMAINS = ('@local.invalid', '@whatsapp.bot', '@cliente.pastita.com.br')


def is_placeholder_email(email: str) -> bool:
    if not email:
        return True
    return any(email.endswith(d) for d in _PLACEHOLDER_EMAIL_DOMAINS)
from apps.stores.models import (
    Store, StoreCart, StoreOrder, StoreOrderItem, StoreOrderComboItem,
    StoreProduct, StoreProductVariant, StoreIntegration,
    StoreCoupon
)
from apps.stores.services.delivery_quote_service import DeliveryQuoteService
from apps.stores.services.frete_promocional import aplicar_frete_gratis
from .cart_service import cart_service
from . import estoque_das_escolhas

logger = logging.getLogger(__name__)


def _invalidate_agent_menu_safe(store_id) -> None:
    """Invalida o cardápio cacheado do agente sem nunca quebrar o checkout.

    Import tardio p/ evitar ciclo (langchain_service importa models de stores).
    """
    try:
        from apps.agents.services.langchain_service import invalidate_menu_context
        invalidate_menu_context(store_id)
    except Exception as e:
        logger.warning("Falha ao invalidar menu_ctx do agente no checkout: %s", e)


def _normalize_address_text(value: str) -> str:
    if not value:
        return ''
    import unicodedata
    normalized = unicodedata.normalize('NFD', str(value).lower())
    normalized = ''.join(ch for ch in normalized if unicodedata.category(ch) != 'Mn')
    return re.sub(r'[^a-z0-9\s]', ' ', normalized)


def _extract_quadra_numbers(value: str) -> set[str]:
    text = _normalize_address_text(value)
    numbers = set()
    patterns = [
        r'\bq(?:uadra)?\s*\.?\s*(\d{2,4})\s*(?:sul|norte)?\b',
        r'\b(\d{2,4})\s*(?:sul|norte)\b',
    ]
    for pattern in patterns:
        for match in re.findall(pattern, text):
            quadra = str(match).lstrip('0')
            if quadra:
                numbers.add(quadra)
    return numbers


def _sanitize_delivery_address_coordinates(delivery_address: dict) -> dict:
    """
    Drop stale coordinates/raw geocode data when the typed address conflicts
    with the reverse-geocoded label. Prevents "203 Sul" orders carrying a
    persisted Maps pin/raw address for "912 Sul".
    """
    if not isinstance(delivery_address, dict):
        return delivery_address

    raw_address = (
        delivery_address.get('raw_address')
        or delivery_address.get('formatted_address')
        or delivery_address.get('display_name')
    )
    if not raw_address:
        return delivery_address

    typed_address = ' '.join(
        str(delivery_address.get(key) or '')
        for key in ('street', 'number', 'complement', 'neighborhood', 'city', 'state', 'zip_code')
    )
    typed_quadra = _extract_quadra_numbers(typed_address)
    raw_quadra = _extract_quadra_numbers(raw_address)

    if not typed_quadra or not raw_quadra or typed_quadra & raw_quadra:
        return delivery_address

    sanitized = dict(delivery_address)
    for key in ('lat', 'lng', 'latitude', 'longitude', 'formatted_address', 'display_name'):
        sanitized.pop(key, None)
    sanitized['raw_address'] = ', '.join(
        part for part in [
            sanitized.get('street'),
            sanitized.get('number'),
            sanitized.get('complement'),
            sanitized.get('neighborhood'),
            sanitized.get('city'),
            sanitized.get('state'),
            sanitized.get('zip_code'),
        ]
        if part
    )
    logger.warning(
        "Sanitized conflicting delivery geocode: typed_quadra=%s raw_quadra=%s raw_address=%s",
        sorted(typed_quadra),
        sorted(raw_quadra),
        raw_address,
    )
    return sanitized


def get_valid_email_for_payment(order: StoreOrder) -> str:
    """
    Get a valid email for payment processing.
    Mercado Pago doesn't accept emails with .local domains.
    """
    email = order.customer_email
    if email and not is_placeholder_email(email):
        domain = email.split('@')[-1].lower()
        if not domain.endswith('.local') and not domain.endswith('.test') and not domain.endswith('.invalid'):
            return email
    
    # Try to get email from store owner
    if order.store and order.store.owner and order.store.owner.email:
        return order.store.owner.email
    
    # Fallback to a noreply address using the store's domain if available
    store_domain = 'noreply.com'
    if order.store and getattr(order.store, 'website_url', ''):
        from urllib.parse import urlparse
        parsed = urlparse(order.store.website_url)
        if parsed.netloc:
            store_domain = parsed.netloc
    return f"cliente@{store_domain}"


def trigger_order_email_automation(order: StoreOrder, trigger_type: str, extra_context: dict = None):
    """Trigger email automation for order events."""
    try:
        from apps.marketing.services.email_automation_service import email_automation_service

        metadata = order.metadata or {}
        if metadata.get('source') == 'whatsapp' or is_placeholder_email(order.customer_email):
            logger.debug(f"Placeholder/WhatsApp email for order {order.order_number}, skipping email automation")
            return

        if not order.customer_email:
            logger.debug(f"No customer email for order {order.order_number}, skipping automation")
            return
        
        store_id = str(order.store.id) if order.store else None
        if not store_id:
            logger.debug(f"No store for order {order.order_number}, skipping automation")
            return
        
        context = {
            'order_number': order.order_number,
            'order_total': f'{order.total:.2f}',
            'order_status': order.status,
            'delivery_method': order.delivery_method,
            **(extra_context or {})
        }
        
        result = email_automation_service.trigger(
            store_id=store_id,
            trigger_type=trigger_type,
            recipient_email=order.customer_email,
            recipient_name=order.customer_name or '',
            context=context
        )
        logger.info(f"Email automation triggered for order {order.order_number}: {trigger_type} -> {result}")
        
    except Exception as e:
        logger.error(f"Failed to trigger email automation for order {order.order_number}: {e}")


class CheckoutService:
    """Service for processing checkouts."""

    @staticmethod
    def build_combo_selection_snapshot(combo_item) -> dict:
        """Resolve combo variant UUID selections into an order-time display snapshot."""
        return CheckoutService.build_combo_selection_snapshots([combo_item])[combo_item.id]

    @staticmethod
    def _normalize_group_selections(combo_item) -> dict:
        group_selections = combo_item.group_selections or combo_item.customizations.get('selections', {})
        return {
            str(group_id): [
                str(variant_id)
                for variant_id in (variant_ids if isinstance(variant_ids, list) else [variant_ids])
                if variant_id
            ]
            for group_id, variant_ids in (group_selections or {}).items()
        }

    @staticmethod
    def build_combo_selection_snapshots(combo_items) -> dict:
        """Versão em lote do snapshot: resolve grupos/variantes/produtos de
        TODOS os combo_items em nº constante de queries (serialização do
        carrinho é O(1) em relação ao nº de combos)."""
        from apps.stores.models.combo_group import ComboProductGroup

        combo_items = list(combo_items)
        normalized_by_item = {
            combo_item.id: CheckoutService._normalize_group_selections(combo_item)
            for combo_item in combo_items
        }
        all_selected_ids = sorted({
            variant_id
            for normalized in normalized_by_item.values()
            for variant_ids in normalized.values()
            for variant_id in variant_ids
        })
        combo_ids = {ci.combo_id for ci in combo_items if ci.combo_id}

        groups_by_combo = {}
        if combo_ids:
            for group in ComboProductGroup.objects.filter(combo_id__in=combo_ids).select_related('product'):
                groups_by_combo.setdefault(group.combo_id, {})[str(group.id)] = group

        variants = StoreProductVariant.objects.filter(id__in=all_selected_ids).select_related('product')
        variants_by_id = {str(variant.id): variant for variant in variants}
        # IDs que NÃO são variantes -> resolver como PRODUTO (opções de produto
        # no grupo). UUID de variante e de produto não colidem, então dá pra
        # misturar no mesmo group_selections sem quebrar combos de variante.
        product_only_ids = [i for i in all_selected_ids if i not in variants_by_id]
        products_by_id = {
            str(p.id): p for p in StoreProduct.objects.filter(id__in=product_only_ids)
        }

        return {
            combo_item.id: CheckoutService._assemble_selection_snapshot(
                normalized_by_item[combo_item.id],
                groups_by_combo.get(combo_item.combo_id, {}),
                variants_by_id,
                products_by_id,
            )
            for combo_item in combo_items
        }

    @staticmethod
    def _assemble_selection_snapshot(normalized_groups, groups_by_id, variants_by_id, products_by_id) -> dict:
        selected_variant_ids = [
            variant_id
            for variant_ids in normalized_groups.values()
            for variant_id in variant_ids
        ]

        def _group_label(grp):
            if not grp:
                return ''
            return (grp.title or (grp.product.name if grp.product_id else '')) or ''

        selected_variants_data = []
        display_groups = []
        for group_id, sel_ids in normalized_groups.items():
            group = groups_by_id.get(group_id)
            counts = {}
            for sid in sel_ids:
                counts[sid] = counts.get(sid, 0) + 1

            group_items = []
            for sid, quantity in counts.items():
                variant = variants_by_id.get(sid)
                if variant is not None:
                    item_data = {
                        'group_id': group_id,
                        'group_name': _group_label(group),
                        'variant_id': sid,
                        'variant_name': variant.name,
                        'product_id': str(variant.product_id),
                        'product_name': variant.product.name if variant.product else '',
                        'quantity': quantity,
                        'sku': variant.sku,
                    }
                else:
                    prod = products_by_id.get(sid)
                    item_data = {
                        'group_id': group_id,
                        'group_name': _group_label(group),
                        'variant_id': '',
                        'variant_name': '',
                        'product_id': sid if prod else '',
                        'product_name': prod.name if prod else '',
                        'quantity': quantity,
                        'sku': getattr(prod, 'sku', '') if prod else '',
                    }
                selected_variants_data.append(item_data)
                group_items.append(item_data)

            display_groups.append({
                'group_id': group_id,
                'group_name': _group_label(group),
                'items': group_items,
            })

        # selected_variant_ids fica só com variantes REAIS (compat downstream);
        # produtos escolhidos vão em selected_product_ids.
        real_variant_ids = [i for i in selected_variant_ids if i in variants_by_id]
        selected_product_ids = [i for i in selected_variant_ids if i in products_by_id]

        return {
            'group_selections': normalized_groups,
            'selected_variant_ids': real_variant_ids,
            'selected_product_ids': selected_product_ids,
            'selected_variants_data': selected_variants_data,
            'display_groups': display_groups,
        }

    @staticmethod
    def _normalize_base_url(raw_url: str) -> str:
        """Return scheme + host only for a storefront or app deep link base URL."""
        if not raw_url:
            return ''

        candidate = str(raw_url).strip()
        if not candidate:
            return ''

        # A env pode trazer uma LISTA no estilo de origens permitidas —
        # FRONTEND_URL em produção vale
        # 'https://cardapidex.com.br,https://painel.pastita.com.br'. Sem
        # separar, o host virava 'cardapidex.com.br,https:' e o link ia
        # quebrado para o cliente: é a mesma função que monta o redirect
        # pós-pagamento e o link de avaliação do pedido no WhatsApp.
        if ',' in candidate:
            for parte in candidate.split(','):
                normalizada = CheckoutService._normalize_base_url(parte)
                if normalizada:
                    return normalizada
            return ''

        if candidate.startswith('//'):
            candidate = f'https:{candidate}'
        elif not re.match(r'^[a-z][a-z0-9+.-]*://', candidate, re.IGNORECASE):
            candidate = f'https://{candidate}'

        parsed = urlparse(candidate)
        if not parsed.scheme or not parsed.netloc:
            return ''

        return f'{parsed.scheme}://{parsed.netloc}'

    @staticmethod
    def record_coupon_redemption(order, coupon) -> None:
        """Trilha cupom×pedido (BI Fase 2). Idempotente: OneToOne com o pedido."""
        from apps.stores.models import StoreCouponRedemption
        if not order or not coupon:
            return
        try:
            StoreCouponRedemption.objects.get_or_create(
                order=order,
                defaults={
                    'store': order.store,
                    'coupon': coupon,
                    'code': (order.coupon_code or coupon.code or '').upper(),
                    # Cupom de frete grátis não desconta subtotal: o valor do
                    # resgate é o frete que ele zerou.
                    'amount': (order.metadata or {}).get('frete_pelo_cupom') or order.discount or 0,
                    'customer_phone': order.customer_phone or '',
                },
            )
        except Exception:
            logger.warning('Falha ao registrar resgate de cupom do pedido %s', order.id, exc_info=True)

    @staticmethod
    def get_storefront_base_url(store: Store, payment_payload: dict = None) -> str:
        """
        Resolve the correct storefront base URL for post-payment redirects.

        Priority:
        1. Explicit redirect URL passed by the current storefront request
        2. Store metadata URLs
        3. Linked automation profile URLs
        4. Global FRONTEND_URL fallback
        """
        candidates = []
        payload = payment_payload or {}

        for key in ('redirect_base_url', '_redirect_base_url', 'frontend_url', 'storefront_url'):
            value = payload.get(key)
            if value:
                candidates.append(value)

        metadata = getattr(store, 'metadata', {}) or {}
        for key in ('frontend_url', 'website_url', 'storefront_url', 'order_url', 'menu_url'):
            value = metadata.get(key)
            if value:
                candidates.append(value)

        automation_profile = getattr(store, 'automation_profile', None)
        if automation_profile:
            for attr_name in ('order_url', 'menu_url', 'website_url'):
                value = getattr(automation_profile, attr_name, '')
                if value:
                    candidates.append(value)

        candidates.append(getattr(settings, 'FRONTEND_URL', ''))

        for candidate in candidates:
            normalized = CheckoutService._normalize_base_url(candidate)
            if normalized:
                return normalized.rstrip('/')

        return 'http://localhost:3000'
    
    @staticmethod
    def calculate_delivery_fee(store: Store, distance_km: Decimal = None, zip_code: str = None) -> dict:
        """Calculate delivery fee based on distance.
        
        Uses dynamic distance-based calculation for consistent pricing.
        Configured zones are only used if they have proper min_km/max_km ranges.
        """
        return DeliveryQuoteService.calculate_for_distance(store, distance_km=distance_km, zip_code=zip_code)
    
    @staticmethod
    def _calculate_dynamic_fee(store: Store, distance_km: Decimal = None, subtotal: Decimal = None) -> dict:
        """Calculate delivery fee dynamically based on distance.

        Delega a DeliveryQuoteService.calculate_dynamic_fee — a fonte única da
        matemática de taxa dinâmica.

        Pricing:
          - base plana até 4 km (delivery_flat_km)
          - base + (dist - 4) × R$ 1,00 acima de 4 km
          - Acima de 16 km: fee=None (a combinar)
          base = metadata['delivery_base_fee'] OU store.default_delivery_fee OU 9.00.

        Overridable via store.metadata keys:
          delivery_base_fee      (default: store.default_delivery_fee, senão 9.00)
          delivery_fee_per_km    (default 1.00)
          delivery_flat_km       (default 4.0 — distância onde a taxa é plana)
          delivery_free_km       (legacy alias for delivery_flat_km)
          delivery_max_km        (default 16.0 — acima disso retorna fee=None)
          delivery_max_fee       (optional legacy cap; when present, caps fee instead of out-of-range)
        """
        return DeliveryQuoteService.calculate_dynamic_fee(store, distance_km, subtotal)

    @staticmethod
    def normalize_delivery_quote(info: dict, route: dict = None) -> dict:
        """Return a stable delivery quote while preserving legacy response keys."""
        return DeliveryQuoteService.normalize(info, route)

    @staticmethod
    def _ponto(lat, lng):
        """(lat, lng) em float se for um ponto de verdade no mapa; senão (None, None).

        Texto, NaN, (0, 0) e coordenada fora do globo não são pino: contam como
        "sem pino" e o frete sai do endereço escrito.
        """
        import math
        try:
            la, ln = float(lat), float(lng)
        except (TypeError, ValueError):
            return None, None
        if not (math.isfinite(la) and math.isfinite(ln)):
            return None, None
        if not (-90 <= la <= 90 and -180 <= ln <= 180) or (la == 0 and ln == 0):
            return None, None
        return la, ln

    @staticmethod
    def calculate_delivery_fee_for_payload(store: Store, delivery_payload: dict) -> dict:
        """Resolve a delivery fee from distance, coordinates, or address text.

        Delegated to UnifiedDeliveryService — single source of truth for all delivery fees.
        """
        from apps.stores.services.unified_delivery_service import UnifiedDeliveryService
        import logging
        logger = logging.getLogger(__name__)

        payload = delivery_payload or {}

        # Convert address dict to string if needed
        address_obj = payload.get('address')
        address_text = None

        if isinstance(address_obj, str):
            address_text = address_obj
        elif isinstance(address_obj, dict):
            # Sem rua estruturada, o que o cliente escreveu está em `raw_address`
            # (bot do WhatsApp, PDV). Ignorá-lo deixava só "Palmas, TO" para
            # geocodificar — centro genérico, recusado por `localizar`.
            # Contrato anterior a 03967153: DeliveryQuoteService.delivery_address_text.
            parts = [
                address_obj.get('street') or address_obj.get('raw_address') or '',
                address_obj.get('number', ''),
                address_obj.get('neighborhood', ''),
                address_obj.get('city', ''),
                address_obj.get('state', ''),
            ]
            address_text = ', '.join(str(p).strip() for p in parts if str(p or '').strip()) or None

        # O PINO É O ENDEREÇO DE ENTREGA (dono, 19/11 — Emmanuel, R$ 40 a 6,75 km).
        # Não existe mais checagem do pino contra o texto: o Google erra o
        # texto (pôs "ACSU SO 40, Plano Diretor Sul" em Taquaralto) e a trava
        # jogava fora o pino certo. Pino velho com endereço novo se resolve no
        # checkout — digitar rua/bairro apaga o pino — e não adivinhando aqui.
        # O texto só calcula quando não há pino.
        lat, lng = CheckoutService._ponto(payload.get('lat'), payload.get('lng'))
        if lat is None and isinstance(address_obj, dict):
            # O bot e o site gravam o pin DENTRO do endereço.
            lat, lng = CheckoutService._ponto(
                address_obj.get('lat', address_obj.get('latitude')),
                address_obj.get('lng', address_obj.get('longitude')),
            )

        logger.info(f"calculate_delivery_fee_for_payload: lat={lat}, lng={lng}, address_text={address_text}")
        result = UnifiedDeliveryService.calculate_delivery_fee(
            store=store,
            delivery_method=payload.get('method', 'delivery'),
            address_text=address_text,
            lat=lat,
            lng=lng,
            rain_surcharge=payload.get('rain_surcharge', False),
        )

        # Normalize to DeliveryQuoteService contract for backwards compatibility
        return {
            'fee': result.get('fee'),
            'distance_km': result.get('distance_km'),
            'duration_minutes': result.get('duration_minutes'),
            'is_valid': result.get('success', False),
            'available': result.get('success', False),
            'message': result.get('reason', 'OK' if result.get('success') else 'Erro'),
            'zone_name': result.get('zone_name', 'Dinâmica'),
            # O ponto usado no cálculo — o pedido sem pino adota este (ver
            # _create_order_atomic). Antes este recorte o jogava fora.
            'lat': result.get('lat'),
            'lng': result.get('lng'),
            'coordinate_source': result.get('coordinate_source'),
            # Frete cotado pelo iFood Entrega: o quoteId viaja até o pedido.
            **({'provider': result['provider'], 'ifood_quote_id': result.get('ifood_quote_id')}
               if result.get('provider') else {}),
        }

    @staticmethod
    def normalize_custom_salad_payload(customizations: dict, combo_name: str, unit_price=None) -> dict:
        """Validate and normalize mobile salad-builder customizations."""
        data = dict(customizations or {})
        ingredients_raw = data.get('ingredients') or []
        if isinstance(ingredients_raw, str):
            ingredients = [part.strip() for part in ingredients_raw.split('·') if part.strip()]
        elif isinstance(ingredients_raw, list):
            ingredients = []
            for part in ingredients_raw:
                if isinstance(part, dict):
                    label = part.get('name') or part.get('label') or part.get('ingredient_name')
                    if label:
                        ingredients.append(part)
                    continue
                value = str(part).strip()
                if value:
                    ingredients.append(value)
        else:
            ingredients = []

        custom_name = str(data.get('custom_name') or combo_name or 'Monte sua Salada').strip()
        if not ingredients:
            raise ValueError('Salada personalizada precisa informar ingredientes')

        normalized = {
            **data,
            'type': 'custom_salad',
            'is_salad_builder': True,
            'custom_name': custom_name,
            'ingredients': ingredients,
        }
        if unit_price is not None:
            normalized['unit_price'] = str(unit_price)
        if 'total_price' not in normalized and unit_price is not None:
            normalized['total_price'] = str(unit_price)
        return normalized

    @staticmethod
    def _is_salad_order_item(item: StoreOrderItem) -> bool:
        text_parts = [item.product_name or '', item.variant_name or '']
        if item.product:
            text_parts.extend([
                getattr(item.product.category, 'name', '') if item.product.category else '',
                getattr(item.product.category, 'slug', '') if item.product.category else '',
                getattr(item.product.product_type, 'name', '') if item.product.product_type else '',
                getattr(item.product.product_type, 'slug', '') if item.product.product_type else '',
            ])
        options = item.options if isinstance(item.options, dict) else {}
        if options.get('is_salad_builder') or options.get('type') == 'custom_salad':
            return True
        blob = ' '.join(text_parts).lower()
        return 'salada' in blob or 'salad' in blob

    @staticmethod
    def _is_salad_cart_item(item) -> bool:
        product = getattr(item, 'product', None)
        if product:
            blob = ' '.join([
                getattr(product, 'name', '') or '',
                getattr(getattr(product, 'category', None), 'name', '') or '',
                getattr(getattr(product, 'category', None), 'slug', '') or '',
                getattr(getattr(product, 'product_type', None), 'name', '') or '',
                getattr(getattr(product, 'product_type', None), 'slug', '') or '',
            ]).lower()
            return 'salada' in blob or 'salad' in blob
        customizations = getattr(item, 'customizations', {}) or {}
        return bool(customizations.get('is_salad_builder') or customizations.get('type') == 'custom_salad')

    @staticmethod
    def get_loyalty_status(store: Store, user=None) -> dict:
        """Status de fidelidade lendo do saldo persistido (StoreLoyaltyAccount).

        Na primeira leitura de um cliente sem conta, faz backfill do histórico
        de pedidos (lógica legada) para a trilha persistida — depois disso toda
        leitura é O(1) e os créditos novos chegam via OrderService/checkout.
        """
        from apps.stores.services.loyalty_service import LoyaltyService

        if user and getattr(user, 'is_authenticated', False):
            CheckoutService._ensure_loyalty_backfilled(store, user)
        status = LoyaltyService.get_status(store, user)
        available = status['available_rewards']
        status['remaining'] = 0 if available else status['remaining']
        _, item_label_plural = LoyaltyService.item_labels(store)
        status['label'] = f"A cada {status['threshold']} {item_label_plural}, 1 grátis"
        return status

    @staticmethod
    def _ensure_loyalty_backfilled(store: Store, user) -> None:
        from apps.stores.models import StoreLoyaltyAccount
        from apps.stores.services.loyalty_service import LoyaltyService

        if StoreLoyaltyAccount.objects.filter(store=store, user=user).exists():
            return
        legacy = CheckoutService._compute_loyalty_from_history(store, user)
        # Cria a conta mesmo zerada para não re-escanear a cada request
        LoyaltyService._get_account(store, user)
        if legacy['qualified_salads']:
            for order_id, qty in legacy.get('per_order_qualified', {}).items():
                order = StoreOrder.objects.filter(id=order_id).first()
                if order and qty:
                    LoyaltyService.credit_qualified(store, user, order, qty)
        if legacy['rewards_redeemed']:
            LoyaltyService.backfill_redeemed(store, user, legacy['rewards_redeemed'])

    @staticmethod
    def _compute_loyalty_from_history(store: Store, user=None) -> dict:
        from apps.stores.services.loyalty_service import LoyaltyService

        threshold = int((store.metadata or {}).get('loyalty_salads_required', 10) or 10)
        threshold = max(1, threshold)
        enabled = bool((store.metadata or {}).get('loyalty_enabled', True))

        if not user or not getattr(user, 'is_authenticated', False):
            return {
                'enabled': enabled,
                'threshold': threshold,
                'qualified_salads': 0,
                'rewards_earned': 0,
                'rewards_redeemed': 0,
                'available_rewards': 0,
                'progress': 0,
                'remaining': threshold,
                'can_redeem': False,
            }

        orders = (
            StoreOrder.objects
            .filter(store=store, customer=user)
            .exclude(status__in=[
                StoreOrder.OrderStatus.CANCELLED,
                StoreOrder.OrderStatus.FAILED,
                StoreOrder.OrderStatus.REFUNDED,
            ])
            .filter(Q(payment_status=StoreOrder.PaymentStatus.PAID) | Q(status__in=[
                StoreOrder.OrderStatus.PAID,
                StoreOrder.OrderStatus.DELIVERED,
                StoreOrder.OrderStatus.COMPLETED,
            ]))
            .prefetch_related('items__product__category', 'items__product__product_type')
        )

        qualified = 0
        redeemed = 0
        per_order_qualified = {}
        for order in orders:
            loyalty_meta = (order.metadata or {}).get('loyalty_reward') or {}
            if loyalty_meta.get('applied'):
                redeemed += int(loyalty_meta.get('count') or 1)
            order_qty = LoyaltyService.order_qualified_units(store, order)
            if order_qty:
                per_order_qualified[str(order.id)] = order_qty
                qualified += order_qty

        earned = qualified // threshold
        available = max(0, earned - redeemed)
        progress = qualified % threshold
        return {
            'enabled': enabled,
            'threshold': threshold,
            'qualified_salads': qualified,
            'rewards_earned': earned,
            'rewards_redeemed': redeemed,
            'available_rewards': available,
            'progress': progress,
            'remaining': 0 if available else max(0, threshold - progress),
            'can_redeem': enabled and available > 0,
            'label': f'A cada {threshold} saladas, 1 grátis',
            'per_order_qualified': per_order_qualified,
        }

    @staticmethod
    def _cart_salad_discount(cart: StoreCart) -> Decimal:
        from apps.stores.services.loyalty_service import LoyaltyService

        prices = []
        for item in cart.items.select_related('product__category', 'product__product_type', 'variant').all():
            if LoyaltyService.cart_item_qualifies(cart.store, item):
                prices.extend([Decimal(str(item.unit_price))] * int(item.quantity or 0))
        for item in cart.combo_items.all():
            if LoyaltyService.cart_item_qualifies(cart.store, item):
                prices.extend([Decimal(str(item.effective_price))] * int(item.quantity or 0))
                continue
            # A salada ESCOLHIDA dentro do combo também pode ser a grátis
            # (07/10, CE-2610073719: só o combo Queridinha+Suco+Sobremesa na
            # sacola e "nada foi abatido"). Vale o preço da própria salada,
            # limitado ao valor do combo — nunca abate suco nem sobremesa.
            salada = CheckoutService._salada_do_combo(cart.store, item)
            if salada is not None:
                prices.append(min(salada, Decimal(str(item.effective_price))))
        return min(prices) if prices else Decimal('0')

    @staticmethod
    def _salada_do_combo(store, combo_item):
        """Preço da salada que qualifica mais barata escolhida no combo, ou None."""
        from types import SimpleNamespace
        from apps.stores.services.loyalty_service import LoyaltyService

        ids = {
            str(i)
            for escolhas in (CheckoutService._normalize_group_selections(combo_item) or {}).values()
            for i in escolhas
        }
        if not ids:
            return None
        variantes = {str(v.id): v.product for v in StoreProductVariant.objects.filter(id__in=ids).select_related('product__category')}
        produtos = list(variantes.values()) + list(
            StoreProduct.objects.filter(id__in=ids - set(variantes)).select_related('category')
        )
        precos = [
            Decimal(str(p.price))
            for p in produtos
            if p is not None and LoyaltyService.cart_item_qualifies(store, SimpleNamespace(product=p))
        ]
        return min(precos) if precos else None
    
    @staticmethod
    def _coupon_items(cart: StoreCart) -> list:
        """Itens do carrinho no formato que o cupom usa pra escopo por
        produto/categoria.

        Combo entra também (09/12): o GRUPOVIP vale em "Combos Especiais" e o
        combo montado saía R$ 0 de desconto (CE-2612081893). Combo sem
        categoria mora na seção "Combos" do cardápio, então conta como as
        categorias de combo da loja (slug ou nome com "combo").
        """
        items = []
        for item in cart.items.select_related('product').all():
            product = item.product
            items.append({
                'product_id': str(item.product_id) if item.product_id else '',
                'category_id': str(product.category_id) if product and product.category_id else '',
                'total': Decimal(str(item.unit_price)) * int(item.quantity or 0),
                # Promoção do dia e sobra não ganham cupom nem retirada (26/11);
                # o "de R$ X" fixo ganha (09/12).
                'em_oferta': bool(product and product.em_oferta_do_dia),
            })

        combos = list(cart.combo_items.select_related('combo').all())
        if combos:
            from django.db.models import Q
            from apps.stores.models import StoreCategory
            categorias_de_combo = [
                str(c) for c in StoreCategory.objects.filter(store_id=cart.store_id).filter(
                    Q(slug__icontains='combo') | Q(name__icontains='combo')
                ).values_list('id', flat=True)
            ]
            for combo_item in combos:
                combo = combo_item.combo
                categoria = str(combo.category_id) if combo and combo.category_id else ''
                items.append({
                    'product_id': '',
                    'combo_id': str(combo_item.combo_id) if combo_item.combo_id else '',
                    'category_id': categoria,
                    'category_ids': [] if categoria else categorias_de_combo,
                    'total': combo_item.subtotal,
                    'em_oferta': False,
                })
        return items

    @staticmethod
    def validate_coupon(store: Store, code: str, subtotal: Decimal, user=None,
                        customer_phone: str = None, items: list = None) -> dict:
        """Validate a coupon code for a store using the unified StoreCoupon model."""
        try:
            # Find coupon for this store
            coupon = StoreCoupon.objects.filter(
                store=store,
                code__iexact=code,
                is_active=True
            ).first()

            if not coupon:
                return {'valid': False, 'error': 'Cupom nao encontrado'}

            # Use the model's is_valid method which handles all validation
            is_valid, error_message = coupon.is_valid(
                subtotal=subtotal, user=user, customer_phone=customer_phone,
            )
            if not is_valid:
                return {'valid': False, 'error': error_message}

            discount = coupon.calculate_discount(subtotal, items=items)

            # Cupom que não desconta NADA nesta sacola é recusado com o motivo
            # (17/12, Elinete CE-2612171712: 2 Queridinhas da promoção do dia e
            # o 10% da roleta). Antes saía "válido, R$ 0": a sacola pintava
            # "-10%" sem mexer no total e o checkout gastava o prêmio.
            # `sem_desconto` avisa o checkout para seguir sem ele, sem gastar.
            # Só numa sacola de verdade (itens e subtotal): o "Usar agora" da
            # roleta e a faixa do cupom em destaque perguntam com subtotal 0,
            # às vezes de sacola vazia — ali o cupom ainda tem que entrar.
            if (items and subtotal and subtotal > 0 and discount <= 0
                    and coupon.discount_type != StoreCoupon.DiscountType.FREE_DELIVERY):
                sem_a_regra_da_oferta = [{**i, 'em_oferta': False} for i in items]
                culpa_da_promocao = coupon._eligible_subtotal(subtotal, items=sem_a_regra_da_oferta) > 0
                return {
                    'valid': False,
                    'sem_desconto': True,
                    'error': ('Não vale para a promoção do dia' if culpa_da_promocao
                              else 'Não vale para os itens da sacola'),
                }

            return {
                'valid': True,
                'coupon_id': str(coupon.id),
                'code': coupon.code,
                'discount': float(discount),
                'discount_type': coupon.discount_type,
                'discount_value': float(coupon.discount_value),
                'frete_gratis': coupon.discount_type == StoreCoupon.DiscountType.FREE_DELIVERY,
            }
        
        except Exception as e:
            logger.error(f"Coupon validation error: {e}")
            return {'valid': False, 'error': 'Erro ao validar cupom'}
    
    @staticmethod
    def calculate_totals(
        cart: StoreCart,
        delivery_fee: Decimal = Decimal('0'),
        discount: Decimal = Decimal('0'),
        payment_method: str = '',
    ) -> dict:
        """Calculate order totals.

        cart.subtotal already aggregates both regular items and combo items,
        so there is no need to iterate over combo_items separately.

        `payment_method` entra porque pagar com vale tem acréscimo: a operadora
        fica com uma fatia que não existe no PIX, e quem escolhe pagar assim
        paga esse custo. Ver `apps.stores.services.acrescimo_do_vale` — lá está
        a regra, aqui só a soma.
        """
        from apps.stores.services.acrescimo_do_vale import acrescimo_do_vale

        subtotal = Decimal(str(cart.subtotal))

        # A base do acréscimo é o que o cliente pagaria SEM ele: incidir sobre
        # o subtotal puro cobraria a mais de quem usou cupom.
        base = max(subtotal + delivery_fee - discount, Decimal('0'))
        voucher_fee = acrescimo_do_vale(cart.store, base, payment_method)

        total = base + voucher_fee

        return {
            'subtotal': float(subtotal),
            'delivery_fee': float(delivery_fee),
            'tax': 0,
            'discount': float(discount),
            'voucher_fee': float(voucher_fee),
            'total': float(max(total, Decimal('0'))),
        }
    
    @staticmethod
    def create_order(
        cart: StoreCart,
        customer_data: dict,
        delivery_data: dict = None,
        coupon_code: str = None,
        notes: str = '',
        use_loyalty_reward: bool = False,
        use_cashback: bool = False,
        telefone_verificado: bool = False,
        indicado_por: str = '',
        trusted_delivery_fee: "Decimal | None" = None,
        scheduled_date=None,
        scheduled_time='',
        # Precisa entrar AQUI, não só na hora de cobrar: pagar com vale tem
        # acréscimo, então o meio de pagamento muda o TOTAL do pedido.
        payment_method: str = '',
    ) -> StoreOrder:
        """Create an order from a cart.

        A taxa de entrega (que pode disparar geocode/route HTTP no
        UnifiedDeliveryService) é calculada AQUI, FORA de qualquer transação,
        para não segurar a conexão do banco durante I/O de rede. A escrita
        (estoque + pedido) roda em `_create_order_atomic`, que recebe a taxa
        já pronta via `precomputed_delivery_info`.
        """
        store = cart.store
        delivery_payload = dict(delivery_data or {})

        # A segunda porta. O cardápio já esconde a opção desligada, mas o bot
        # do WhatsApp e o app montam o payload por conta própria — sem esta
        # linha, "só retirada" valia apenas para quem usa a tela.
        from apps.stores.services.modo_de_recebimento import exigir_modo_permitido
        exigir_modo_permitido(store, delivery_payload.get('method') or '')

        # Cada campo recebe o que é dele ANTES de gravar. Alguns caminhos
        # mandam o endereço formatado inteiro dentro de `street`, e limpar
        # depois só conserta a tela — etiqueta, roteirização e relatório por
        # bairro continuam lendo a sopa.
        # Link do Maps / par de coordenadas vira nome de lugar ANTES de
        # estruturar — link não é endereço para quem lê a comanda.
        from apps.stores.services.nome_do_lugar import nomear_se_for_so_um_ponto
        from apps.stores.services.endereco_estruturado import estruturar_no_payload
        if isinstance(delivery_payload.get('address'), dict):
            delivery_payload = dict(delivery_payload)
            delivery_payload['address'] = nomear_se_for_so_um_ponto(delivery_payload['address'])
        delivery_payload = estruturar_no_payload(delivery_payload)

        precomputed_delivery_info = None
        needs_fee_calc = (
            trusted_delivery_fee is None
            and delivery_payload.get('method') == 'delivery'
            and delivery_payload.get('fee') is None
        )
        if needs_fee_calc:
            # Espelha a sanitização/defaults do corpo atômico só para computar a
            # taxa; o endereço definitivo é re-sanitizado lá dentro.
            addr = _sanitize_delivery_address_coordinates(dict(delivery_payload.get('address') or {}))
            if store.city and not addr.get('city'):
                addr['city'] = store.city
            if store.state and not addr.get('state'):
                addr['state'] = store.state
            info = CheckoutService.calculate_delivery_fee_for_payload(
                store, {**delivery_payload, 'address': addr},
            )
            precomputed_delivery_info = CheckoutService.normalize_delivery_quote(info)
            # Não levanta aqui: o corpo atômico valida fee None → ValueError,
            # mantendo mensagem/rollback idênticos ao comportamento anterior.

        # Região com regras (Paraíso/Porto da Agrião, 06/10). Identificada FORA
        # da transação — o reverse geocode é HTTP — e pelo endereço, nunca pela
        # taxa que veio pronta: o frete da região é imposto lá dentro. Pedido
        # lançado com taxa confiável (PDV/painel) é decisão do operador.
        regiao = None
        if trusted_delivery_fee is None:
            from apps.stores.services.regioes_de_entrega import regiao_do_pedido
            regiao = regiao_do_pedido(store, delivery_payload)

        # Bairro distante da entrega programada (08/12), também FORA da
        # transação: casa pelo pino, com o mesmo reverse geocode (em cache) da
        # região acima. Só identifica — se o pedido é programado, decide-se lá
        # dentro, onde o subtotal existe.
        regiao_programada = None
        if trusted_delivery_fee is None:
            from apps.stores.services.entrega_programada import regiao_do_payload
            regiao_programada = regiao_do_payload(store, delivery_payload)

        return CheckoutService._create_order_atomic(
            regiao=regiao,
            regiao_programada=regiao_programada,
            cart=cart,
            customer_data=customer_data,
            delivery_data=delivery_data,
            coupon_code=coupon_code,
            notes=notes,
            use_loyalty_reward=use_loyalty_reward,
            use_cashback=use_cashback,
            telefone_verificado=telefone_verificado,
            indicado_por=indicado_por,
            trusted_delivery_fee=trusted_delivery_fee,
            scheduled_date=scheduled_date,
            scheduled_time=scheduled_time,
            precomputed_delivery_info=precomputed_delivery_info,
            payment_method=payment_method,
        )

    @staticmethod
    @transaction.atomic
    def _create_order_atomic(
        cart: StoreCart,
        customer_data: dict,
        delivery_data: dict = None,
        coupon_code: str = None,
        notes: str = '',
        use_loyalty_reward: bool = False,
        use_cashback: bool = False,
        telefone_verificado: bool = False,
        indicado_por: str = '',
        trusted_delivery_fee: "Decimal | None" = None,
        scheduled_date=None,
        scheduled_time='',
        precomputed_delivery_info: dict = None,
        payment_method: str = '',
        regiao=None,
        regiao_programada=None,
    ) -> StoreOrder:
        """
        Create an order from a cart with atomic stock decrement.
        """
        store = cart.store
        delivery_payload = dict(delivery_data or {})
        delivery_address = dict(delivery_payload.get('address') or {})
        delivery_address = _sanitize_delivery_address_coordinates(delivery_address)
        delivery_payload['address'] = delivery_address

        if delivery_payload.get('method') == 'delivery':
            if store.city and not delivery_address.get('city'):
                delivery_address['city'] = store.city
            if store.state and not delivery_address.get('state'):
                delivery_address['state'] = store.state
            delivery_payload['address'] = delivery_address

        # Sacola vazia não vira pedido: duplo envio no checkout criava um pedido
        # R$ 0 "pago" depois que o 1º esvaziava a sacola (Cê, 26/11).
        if not cart.items.exists() and not cart.combo_items.exists():
            raise ValueError('Sua sacola está vazia. Se acabou de finalizar, confira seus pedidos.')

        # Validate stock
        stock_errors = cart_service.validate_stock_for_checkout(cart)
        if stock_errors:
            raise ValueError(f"Erros de estoque: {stock_errors}")

        from apps.stores.services.regras_de_venda import erros_do_carrinho
        erros_de_regra = erros_do_carrinho(
            [(item.product, int(item.quantity or 0)) for item in cart.items.select_related('product').all()],
            delivery_payload.get('method') or '',
            timezone.localtime(),
            data_do_pedido=scheduled_date,
        )
        if erros_de_regra:
            raise ValueError(' '.join(erros_de_regra))
        
        # Validate trusted_delivery_fee early so callers get a clear error.
        if trusted_delivery_fee is not None and trusted_delivery_fee < 0:
            raise ValueError("trusted_delivery_fee não pode ser negativo")

        # Calculate delivery fee
        delivery_info = CheckoutService.normalize_delivery_quote({
            'fee': 0.0,
            'delivery_fee': 0.0,
            'zone_name': 'Retirada',
            'is_valid': True,
            'available': True,
        })
        if trusted_delivery_fee is not None:
            # Caller already computed the fee; use it verbatim.
            delivery_info = CheckoutService.normalize_delivery_quote({
                **(delivery_payload or {}),
                'fee': float(trusted_delivery_fee),
                'is_valid': True,
                'available': True,
            })
        elif delivery_payload and delivery_payload.get('method') == 'delivery':
            if delivery_payload.get('fee') is not None:
                # Pre-computed fee (WhatsApp override or GeoService result); skip recalculation.
                delivery_info = CheckoutService.normalize_delivery_quote({
                    **delivery_payload,
                    'is_valid': True,
                    'available': True,
                })
            elif precomputed_delivery_info is not None:
                # Taxa já calculada FORA da transação pelo create_order público
                # (evita geocode/route HTTP segurando a conexão do banco).
                delivery_info = precomputed_delivery_info
            else:
                # Fallback defensivo: chamada direta a _create_order_atomic sem
                # taxa pré-computada — calcula inline (raro; caminho público
                # sempre passa precomputed_delivery_info).
                delivery_info = CheckoutService.calculate_delivery_fee_for_payload(
                    store,
                    delivery_payload,
                )
                delivery_info = CheckoutService.normalize_delivery_quote(delivery_info)
        
        # Calculate subtotal — select_related avoids N+1 on unit_price access.
        # Antes da checagem de área: o bairro além do raio do dia pode entrar
        # programado, e a taxa da rota depende do valor do pedido.
        subtotal = Decimal('0')
        for item in cart.items.select_related('product', 'variant').all():
            subtotal += item.subtotal
        for combo_item in cart.combo_items.select_related('combo').all():
            subtotal += combo_item.subtotal

        # Dono, 08/12 noite: "libera esses bairros apenas como programadas".
        # Bairro da lista da programada que a entrega do dia não alcança vira
        # entrega SÓ com data programada (até o corte da véspera).
        if (
            delivery_info.get('fee') is None and trusted_delivery_fee is None
            and delivery_payload and delivery_payload.get('method') == 'delivery'
        ):
            from apps.stores.services.entrega_programada import liberar_fora_da_area
            delivery_info = liberar_fora_da_area(
                dict(delivery_info), store, subtotal, scheduled_date, regiao=regiao_programada,
            )

        if delivery_info.get('fee') is None:
            raise ValueError(delivery_info.get('message') or 'Endereço fora da área de entrega')

        # Endereço sem pino fica com o ponto que a cotação achou no texto. Sem
        # isto o pedido saía sem localização com a distância calculada (Enna,
        # CE-2610141687) — e o cadastro do cliente continuava sem ponto, então
        # o pedido seguinte repetia. Marcado como do texto: não é pino confirmado.
        if (
            delivery_payload and delivery_payload.get('method') == 'delivery'
            and delivery_address.get('lat') is None and delivery_address.get('lng') is None
            and delivery_info.get('lat') is not None and delivery_info.get('lng') is not None
            and delivery_info.get('coordinate_source') == 'endereco_escrito'
        ):
            delivery_address['lat'] = delivery_info['lat']
            delivery_address['lng'] = delivery_info['lng']
            delivery_address['coordinate_source'] = 'endereco_escrito'
            delivery_address['coordinates_confirmed'] = False
            delivery_payload['address'] = delivery_address

        delivery_fee = Decimal(str(delivery_info['fee']))

        if regiao is not None:
            from apps.stores.services.regioes_de_entrega import RegiaoRecusou, agora_na_loja
            itens = [
                (item.product.name, str(item.product.category_id or ''))
                for item in cart.items.select_related('product').all()
            ]
            erros = regiao.erros(itens=itens, subtotal=subtotal, forma_de_pagamento=payment_method or '')
            if erros:
                raise RegiaoRecusou(' '.join(erros))
            delivery_info = {**delivery_info, 'fee': float(regiao.taxa), 'zone_name': regiao.nome}
            delivery_fee = regiao.taxa
            if scheduled_date is None:
                scheduled_date = regiao.data_de_entrega(agora_na_loja(cart.store))

        # Entrega PROGRAMADA (dono, 08/12): pedido feito até o corte da véspera
        # paga a taxa da rota agrupada — e só uma parte dela, que cai com o
        # valor do pedido. Nunca cobra mais que a entrega do dia. Vem ANTES do
        # frete grátis: perto de casa a promoção da loja continua zerando.
        # Taxa lançada pelo painel/PDV é decisão do operador e não muda.
        if trusted_delivery_fee is None and delivery_payload.get('method') == 'delivery':
            from apps.stores.services.entrega_programada import aplicar as aplicar_programada
            delivery_info = aplicar_programada(
                dict(delivery_info), store, subtotal, scheduled_date, regiao=regiao_programada,
            )
            delivery_fee = Decimal(str(delivery_info['fee']))

        # Frete grátis promocional. Só AQUI o subtotal do carrinho existe: a
        # taxa pode ter chegado pronta por qualquer um dos caminhos acima
        # (WhatsApp, GeoService, precomputed), então a promoção é aplicada uma
        # vez só, no ponto onde o pedido de fato nasce. Sem distância conhecida
        # a promoção não pega — não dá para afirmar que o cliente está no raio.
        delivery_info = aplicar_frete_gratis(delivery_info, store, subtotal)
        delivery_fee = Decimal(str(delivery_info['fee']))

        # Cupom de FRETE GRÁTIS (prêmio da roleta, 11/12). Fica entre a
        # promoção da loja e o pacote da carteira: se a loja já deu o frete, o
        # cupom não é gasto; se o cupom zera, o cliente não queima uma entrega
        # do pacote. Sem frete para zerar (retirada, frete 0) o cupom sai do
        # pedido e continua com o cliente. Cupom inválido segue para a recusa
        # padrão lá embaixo, que interrompe o checkout com o motivo.
        frete_pelo_cupom = Decimal('0.00')
        if coupon_code:
            cupom_de_frete = StoreCoupon.objects.filter(
                store=store, code__iexact=coupon_code, is_active=True,
                discount_type=StoreCoupon.DiscountType.FREE_DELIVERY,
            ).first()
            if cupom_de_frete is not None:
                if delivery_payload.get('method') != 'delivery' or delivery_fee <= 0:
                    coupon_code = ''
                else:
                    valido, _motivo = cupom_de_frete.is_valid(
                        subtotal=subtotal, user=cart.user,
                        customer_phone=(customer_data.get('phone') or '').strip() or None,
                    )
                    if valido:
                        frete_pelo_cupom = delivery_fee
                        delivery_fee = Decimal('0.00')
                        delivery_info = {**delivery_info, 'fee': 0.0, 'gratis_por_cupom': True}

        # Entrega grátis comprada com o pacote da carteira. Fica AQUI, depois da
        # promoção de frete da loja: se o pedido já ganhou frete grátis por
        # valor mínimo, não faz sentido gastar uma das entregas do cliente.
        # O consumo em si acontece depois que o pedido existe (precisa do id
        # para ser idempotente); aqui só se decide o valor.
        frete_por_cupom = Decimal('0.00')
        if delivery_fee > 0:
            from apps.stores.services.carteira_service import CarteiraService
            telefone_perk = (customer_data or {}).get('phone') or ''
            if CarteiraService.cupons_de_entrega_disponiveis(store, telefone_perk) > 0:
                frete_por_cupom = delivery_fee
                delivery_fee = Decimal('0.00')
                delivery_info = {
                    **delivery_info, 'fee': 0.0,
                    'gratis_por_pacote': True,
                }

        customer_record = CustomerIdentityService.sync_checkout_customer(
            store=store,
            customer_name=customer_data.get('name', ''),
            email=customer_data.get('email', ''),
            phone=customer_data.get('phone', ''),
            cpf=customer_data.get('cpf', ''),
            accepts_marketing=customer_data.get('accepts_marketing'),
            delivery_method=delivery_payload.get('method', '') if delivery_payload else '',
            delivery_address=delivery_payload.get('address', {}) if delivery_payload else {},
            user=cart.user,
        )
        customer_user = customer_record.get('user')
        store_customer = customer_record.get('store_customer')
        
        # Validate and apply coupon using unified StoreCoupon model
        discount = Decimal('0')
        coupon = None
        itens_do_cupom = CheckoutService._coupon_items(cart)
        total_em_oferta = sum((i['total'] for i in itens_do_cupom if i['em_oferta']), Decimal('0'))
        if coupon_code:
            coupon_result = CheckoutService.validate_coupon(
                store, coupon_code, subtotal,
                user=cart.user,
                customer_phone=(customer_data.get('phone') or '').strip() or None,
                items=itens_do_cupom,
            )
            if coupon_result['valid']:
                # RESERVA a vaga antes de conceder o desconto. `validate_coupon`
                # leu `used_count` lá atrás; entre aquela leitura e aqui, outros
                # checkouts podem ter esgotado o cupom. `increment_usage()` é
                # atômico (`used_count__lt=usage_limit` no WHERE) e devolve False
                # quando não havia vaga — antes esse retorno era descartado e o
                # desconto saía assim mesmo, para todos os concorrentes.
                # Estamos dentro de _create_order_atomic: se o pedido reverter,
                # a reserva reverte junto.
                candidate = StoreCoupon.objects.get(id=coupon_result['coupon_id'])
                if candidate.increment_usage():
                    coupon = candidate
                    discount = Decimal(str(coupon_result['discount']))
                else:
                    # Mesmo princípio da recusa abaixo: a tela prometeu o
                    # desconto, então o pedido não pode sair mais caro em
                    # silêncio só porque o último cupom foi levado por outro
                    # checkout entre a validação e agora.
                    logger.info(
                        'Cupom %s esgotou na corrida (limite %s); checkout interrompido',
                        coupon_code, candidate.usage_limit,
                    )
                    raise ValueError(
                        f'Cupom {coupon_code} não pôde ser aplicado: '
                        'limite de uso atingido'
                    )
            elif coupon_result.get('sem_desconto'):
                # Não desconta nada nesta sacola (só promoção do dia, ou nada do
                # escopo). A tela já mostra R$ 0 e o motivo, então o pedido sai
                # pelo que ela mostra, SEM o cupom — e o cupom não é gasto: o
                # prêmio da roleta continua valendo para o próximo pedido (17/12).
                logger.info(
                    'Cupom %s não desconta nesta sacola (%s); pedido segue sem ele',
                    coupon_code, coupon_result.get('error'),
                )
            else:
                # O cupom foi recusado AQUI, depois de a tela já ter mostrado o
                # desconto — a validação do storefront roda antes e, até 03/09,
                # ia SEM o telefone, então pulava `first_order_only` e o limite
                # por cliente e aprovava tudo.
                #
                # Antes o pedido saía assim mesmo, só com a nota em
                # `metadata.coupon_rejected`. Ninguém lia. O que acontecia de
                # verdade (Leani, CE-2609038526): pedido cobrado R$ 43,28 em vez
                # dos R$ 38,95 que a tela prometeu; ela pagou 38,95 num segundo
                # PIX; o backend leu pagamento PARCIAL e travou a venda em
                # `processing` para sempre. Um cupom de R$ 4,33 parou um pedido.
                #
                # Cobrar mais do que a tela prometeu é o único desfecho
                # inaceitável. O checkout PARA e diz o motivo — o cliente tira o
                # cupom e confirma, ou a loja corrige a regra. Estamos dentro de
                # `_create_order_atomic`: o raise desfaz o pedido inteiro.
                motivo = coupon_result.get('error') or 'Cupom inválido'
                logger.info(
                    'Cupom %s recusado no checkout (%s); checkout interrompido',
                    coupon_code, motivo,
                )
                raise ValueError(f'Cupom {coupon_code} não pôde ser aplicado: {motivo}')

        loyalty_reward = {
            'applied': False,
            'count': 0,
            'discount': 0.0,
        }
        if use_loyalty_reward:
            loyalty_user = customer_user or cart.user
            loyalty_status = CheckoutService.get_loyalty_status(store, loyalty_user)
            loyalty_discount = CheckoutService._cart_salad_discount(cart)
            if not loyalty_status.get('can_redeem'):
                raise ValueError('Clube Verde ainda não possui salada grátis disponível')
            if loyalty_discount <= 0:
                raise ValueError('Adicione uma salada para usar a salada grátis')
            discount += loyalty_discount
            loyalty_reward = {
                'applied': True,
                'count': 1,
                'discount': float(loyalty_discount),
                'threshold': loyalty_status.get('threshold', 10),
            }
        
        # Plano de saladas (28/11): a salada que o cliente já pagou no plano
        # sai a R$ 0. Automático — o plano é dele, não é opt-in como o
        # cashback. Antes da retirada e do cashback, que incidem sobre o que
        # sobra para pagar. A baixa acontece depois que o pedido existe.
        from apps.stores.services.plano_de_saladas import PlanoDeSaladas
        desconto_do_plano, alocacao_do_plano = PlanoDeSaladas.desconto_do_carrinho(
            store, (customer_data or {}).get('phone') or '', cart, telefone_verificado,
        )
        plano_aplicado = {
            'saladas': sum(a[1] for a in alocacao_do_plano),
            'desconto': float(desconto_do_plano),
        }
        discount += desconto_do_plano
        if desconto_do_plano > 0 and loyalty_reward.get('applied'):
            # A grátis da fidelidade abateria a MESMA salada que o plano já
            # pagou. O plano vence e o brinde fica guardado para outro pedido.
            discount -= Decimal(str(loyalty_reward['discount']))
            loyalty_reward = {'applied': False, 'count': 0, 'discount': 0.0}

        # Cashback: opt-in. O cliente decide no carrinho se gasta agora ou
        # guarda — o saldo é dele e vence em 60 dias, então quem escolhe
        # quando queimar é quem vai sentir falta.
        #
        # O valor NUNCA vem do cliente: ele manda só o "quero usar", e o
        # quanto sai de `aplicavel`, que lê o saldo real do banco. Aceitar um
        # valor do payload seria deixar o comprador escrever o próprio
        # desconto — o mesmo buraco do unit_price corrigido em 3f550c6.
        # Desconto de retirada (promoção da loja): sobre o subtotal já com
        # cupom e fidelidade, ANTES do cashback — o cardápio soma na mesma ordem.
        # Item já em oferta fica fora da base (26/11: sobra a R$ 20 "de 39,99"
        # levou cupom + 20% por cima).
        from apps.stores.services.desconto_retirada import desconto_da_retirada
        desconto_retirada = desconto_da_retirada(
            store, subtotal - total_em_oferta - discount, (delivery_payload or {}).get('method') or '',
        )
        discount += desconto_retirada

        cashback_aplicado = Decimal('0.00')
        if use_cashback:
            from apps.stores.services.cashback_service import CashbackService
            telefone_cashback = (customer_data or {}).get('phone') or ''
            # COMIDA, sem frete. O frete é repasse ao entregador (a loja cobra
            # R$ 10,72 e paga R$ 10,72): deixar o saldo pagá-lo transforma um
            # pacote de 8 saladas em 6 saladas mais 5 fretes — a loja perde
            # margem e o cliente vê o saldo sumir sem ter comido.
            base_para_cashback = subtotal - discount
            cashback_aplicado = CashbackService.aplicavel(
                store, telefone_cashback, base_para_cashback,
                verificado=telefone_verificado,
            )
            discount += cashback_aplicado

        # Calculate total (no tax - just subtotal + delivery - discount).
        # HOTFIX: cupom percentual gera desconto com 3+ casas (ex: 44.99*10% =
        # 4.499 -> total 40.491). float(40.491) faz o Mercado Pago rejeitar com
        # "Invalid transaction_amount" (code 4037) = checkout 400. Quantiza
        # desconto e total para centavos (2 casas) e nunca deixa total negativo.
        _CENTS = Decimal('0.01')
        discount = discount.quantize(_CENTS, rounding=ROUND_HALF_UP)
        total = (subtotal + delivery_fee - discount).quantize(_CENTS, rounding=ROUND_HALF_UP)
        if total < Decimal('0'):
            total = Decimal('0.00')

        # Acréscimo por pagar com vale — a operadora fica com uma fatia que não
        # existe no PIX, e quem escolhe pagar assim paga esse custo. Incide
        # sobre o total JÁ com frete e desconto: sobre o subtotal puro cobraria
        # a mais de quem usou cupom. Regra em `acrescimo_do_vale`; aqui só soma.
        from apps.stores.services.acrescimo_do_vale import acrescimo_do_vale
        voucher_fee = acrescimo_do_vale(store, total, payment_method)
        total = (total + voucher_fee).quantize(_CENTS, rounding=ROUND_HALF_UP)

        extra_metadata = dict(delivery_payload.get('metadata') or {})
        if desconto_retirada > 0:
            extra_metadata['desconto_retirada'] = str(desconto_retirada)

        # Create order
        order = StoreOrder.objects.create(
            store=store,
            customer=customer_user or cart.user,
            customer_name=customer_data.get('name') or '',
            customer_email=customer_data.get('email') or '',
            customer_phone=customer_data.get('phone') or '',
            status=StoreOrder.OrderStatus.PENDING,
            # Total zero é pedido PAGO: o saldo (cashback/carteira) cobriu a
            # compra inteira e não há o que cobrar. Nascendo `pending`, nada
            # depois o corrigia — não existe cobrança para o webhook confirmar
            # —, e o pedido ficava "pagamento pendente" para sempre no painel,
            # dentro da fila do que ainda há para receber (09/set).
            payment_status=(
                StoreOrder.PaymentStatus.PAID if total <= Decimal('0.00')
                else StoreOrder.PaymentStatus.PENDING
            ),
            subtotal=subtotal,
            discount=discount,
            # Só grava o código que REALMENTE valeu. Antes gravava a string crua:
            # cupom recusado virava pedido com código preenchido e desconto 0,00,
            # o painel mostrava "-" e o cliente jurava ter aplicado. Hoje cupom
            # recusado nem chega aqui — o checkout para antes e diz o motivo.
            coupon_code=(coupon.code if coupon else ''),
            tax=Decimal('0'),
            delivery_fee=delivery_fee,
            voucher_fee=voucher_fee,
            total=total,
            delivery_method=(
                StoreOrder.DeliveryMethod.DELIVERY 
                if delivery_payload and delivery_payload.get('method') == 'delivery'
                else StoreOrder.DeliveryMethod.PICKUP
            ),
            delivery_address=delivery_payload.get('address', {}) if delivery_payload else {},
            delivery_notes=delivery_payload.get('notes', '') if delivery_payload else '',
            customer_notes=notes,
            scheduled_date=scheduled_date,
            scheduled_time=scheduled_time or '',
            metadata={
                'delivery_zone': delivery_info.get('zone_name'),
                'delivery_quote': delivery_info,
                'estimated_minutes': delivery_info.get('estimated_minutes'),
                'loyalty_reward': loyalty_reward,
                'cashback_aplicado': float(cashback_aplicado),
                **({'plano_de_saladas': plano_aplicado} if plano_aplicado['saladas'] else {}),
                # Quem indicou vem do link (?indica=). Fica no pedido porque o
                # crédito só sai quando o pedido é PAGO, e nesse momento o
                # carrinho e a sessão do navegador já não existem.
                **({'indicado_por': indicado_por} if indicado_por else {}),
                **({'frete_pelo_cupom': float(frete_pelo_cupom)} if frete_pelo_cupom > 0 else {}),
                'customer': {
                    'user_id': str(customer_user.id) if customer_user else '',
                    'store_customer_id': str(store_customer.id) if store_customer else '',
                    'cpf': customer_data.get('cpf', '') or '',
                    'auth_channel': 'whatsapp_otp',
                },
                **extra_metadata,
            }
        )
        if customer_user and customer_user != cart.user:
            # O cliente fechou como convidado, mas o e-mail/telefone casou com
            # uma conta existente. Se essa conta já tinha um carrinho ativo
            # abandonado, reivindicar este aqui violava
            # unique_active_cart_per_user_store e o checkout inteiro morria em
            # 400 ("Erro ao processar checkout"). Desativa o carrinho órfão
            # antes de reivindicar — este carrinho é o que virou pedido e será
            # desativado logo abaixo de qualquer forma.
            StoreCart.objects.filter(
                store=store,
                user=customer_user,
                is_active=True,
            ).exclude(pk=cart.pk).update(is_active=False)
            cart.user = customer_user
            cart.save(update_fields=['user', 'updated_at'])

        if coupon is not None:
            CheckoutService.record_coupon_redemption(order, coupon)
            # A indicação NÃO é premiada aqui. O prêmio virou cashback e depende
            # do pedido ter sido PAGO — sai em CashbackService.credit_order, na
            # transição de status. Premiar no checkout dava prêmio por pedido
            # que ainda podia ser cancelado.
            #
            # O ReferralService antigo criava um cupom AMIGO5-XXXX por indicação:
            # 0 criados, 0 usados desde que existe, e os 13 AVALIA5-XXXXXX irmãos
            # dele entulharam a lista do painel sem uma única redenção.

        # Baixa do cashback: só DEPOIS do pedido existir, para o resgate
        # ficar amarrado a ele (unique por pedido = idempotente).
        # Só agora o pedido tem id — e o consumo precisa dele para ser
        # idempotente (retry de checkout não pode gastar duas entregas).
        if frete_por_cupom > 0:
            from apps.stores.services.carteira_service import CarteiraService
            CarteiraService.consumir_cupom_de_entrega(
                store, (customer_data or {}).get('phone') or '', order, frete_por_cupom,
            )

        if plano_aplicado['saladas']:
            PlanoDeSaladas.consumir(
                store, (customer_data or {}).get('phone') or '', order, cart,
            )

        if cashback_aplicado > 0:
            from apps.stores.services.cashback_service import CashbackService
            CashbackService.redeem(
                store, (customer_data or {}).get('phone') or '', order, cashback_aplicado,
                verificado=telefone_verificado,
            )

        # Fidelidade persistida: registra o resgate na trilha auditável
        if loyalty_reward.get('applied'):
            loyalty_user = customer_user or cart.user
            if loyalty_user:
                from apps.stores.services.loyalty_service import LoyaltyService
                try:
                    LoyaltyService.redeem(store, loyalty_user, order, rewards=int(loyalty_reward.get('count') or 1))
                except ValueError:
                    # can_redeem já foi validado acima; corrida rara → não bloquear o pedido
                    logger.warning('Loyalty redeem sem saldo no pedido %s', order.id)
        
        # Create order items and decrement stock
        stock_changed = False
        for item in cart.items.select_related('product', 'variant').all():
            StoreOrderItem.objects.create(
                order=order,
                product=item.product,
                variant=item.variant,
                product_name=item.product.name,
                variant_name=item.variant.name if item.variant else '',
                sku=item.variant.sku if item.variant else item.product.sku,
                unit_price=item.unit_price,
                quantity=item.quantity,
                subtotal=item.subtotal,
                options=item.options,
                notes=item.notes,
            )
            
            # Atomic stock decrement
            if item.product.track_stock:
                if item.variant:
                    StoreProductVariant.objects.filter(id=item.variant.id).update(
                        stock_quantity=F('stock_quantity') - item.quantity
                    )
                else:
                    StoreProduct.objects.filter(id=item.product.id).update(
                        stock_quantity=F('stock_quantity') - item.quantity,
                        sold_count=F('sold_count') + item.quantity
                    )
                    from apps.stores.services.pausa_por_estoque import pausar_se_zerou
                    pausar_se_zerou([item.product.id])
                    # Estoque a nível de produto mudou → o cardápio cacheado do
                    # agente (nota [ESGOTADO]/[últimas N]) precisa ser invalidado.
                    # O .update()/F() acima NÃO dispara post_save, então a
                    # invalidação por signal não cobre este caminho.
                    stock_changed = True

        # Handle combo items (real and virtual)
        for combo_item in cart.combo_items.select_related('combo').all():
            is_virtual = combo_item.combo is None
            display_name = combo_item.effective_name
            effective_price = combo_item.effective_price

            if not is_virtual:
                display_name = f"Combo: {display_name}"

            order_item = StoreOrderItem.objects.create(
                order=order,
                product=None,
                variant=None,
                product_name=display_name,
                variant_name='',
                sku='',
                unit_price=effective_price,
                quantity=combo_item.quantity,
                subtotal=combo_item.subtotal,
                options=combo_item.customizations,
                notes=combo_item.notes,
            )

            if not is_virtual:
                selection_snapshot = CheckoutService.build_combo_selection_snapshot(combo_item)
                order_combo = StoreOrderComboItem.objects.create(
                    order=order,
                    order_item=order_item,
                    combo=combo_item.combo,
                    quantity=combo_item.quantity,
                    group_selections=selection_snapshot['group_selections'],
                    selected_variant_ids=selection_snapshot['selected_variant_ids'],
                    selected_variants_data=selection_snapshot['selected_variants_data'],
                    display_data={
                        'combo_name': combo_item.effective_name,
                        'unit_price': str(combo_item.effective_price),
                        'customizations': combo_item.customizations,
                        'groups': selection_snapshot['display_groups'],
                        estoque_das_escolhas.MARCA: True,
                    },
                )
                # Cada sabor escolhido sai do estoque dele (Combo Família = 30
                # marmitas). Ver services/estoque_das_escolhas.
                if estoque_das_escolhas.baixar(order_combo):
                    stock_changed = True

            # Decrement combo stock if tracked (real combos only)
            if not is_virtual and combo_item.combo.track_stock:
                from apps.stores.models import StoreCombo
                StoreCombo.objects.filter(id=combo_item.combo.id).update(
                    stock_quantity=F('stock_quantity') - combo_item.quantity
                )
        
        # Invalida o cardápio cacheado do agente quando o estoque de produto
        # mudou (só após o commit, p/ não invalidar se a transação reverter).
        if stock_changed:
            store_id = order.store_id
            transaction.on_commit(
                lambda: _invalidate_agent_menu_safe(store_id)
            )

        # (o incremento do cupom virou RESERVA e acontece lá em cima, junto da
        # aplicação do desconto — incrementar aqui contaria duas vezes)

        if store_customer:
            store_customer.last_order_at = timezone.now()
            store_customer.save(update_fields=['last_order_at', 'updated_at'])
        
        # Clear the cart
        cart.clear()
        cart.is_active = False
        cart.save()

        from apps.stores.services.print_service import enqueue_order_print_job
        transaction.on_commit(
            lambda order_id=order.id: enqueue_order_print_job(
                StoreOrder.objects.get(id=order_id)
            )
        )
        
        logger.info(f"Order {order.order_number} created for store {store.slug}")
        
        # Trigger order received email automation (NOT confirmed - payment pending)
        # The 'order_confirmed' / 'payment_confirmed' email will ONLY be sent
        # after payment is confirmed via webhook
        trigger_order_email_automation(order, 'order_received')
        
        return order
    
    @staticmethod
    def nome_do_recebedor_pix(credentials) -> str:
        """Titular que o banco do cliente mostra no PIX — só quando o dinheiro
        cai na conta da PLATAFORMA. Loja com gateway próprio (ex.: Ivoneth →
        EMPRESA SAUDAVEL) não pode exibir o nome do dono da plataforma."""
        if not (credentials or {}).get('da_plataforma'):
            return ''
        return getattr(settings, 'MERCADO_PAGO_RECIPIENT_NAME', '') or ''

    @staticmethod
    def get_payment_credentials(store: Store) -> dict:
        """Get payment credentials for a store.

        Priority: StorePaymentGateway → StoreIntegration (legacy) → global settings.
        """
        from apps.stores.models import StorePaymentGateway
        gateway = StorePaymentGateway.objects.filter(
            store=store,
            gateway_type=StorePaymentGateway.GatewayType.MERCADOPAGO,
            is_enabled=True,
        ).first()

        if gateway and gateway.access_token:
            return {
                'provider': 'mercadopago',
                'access_token': gateway.access_token,
                'sandbox': gateway.is_sandbox,
            }

        # Legacy fallback: StoreIntegration
        integration = StoreIntegration.objects.filter(
            store=store,
            integration_type=StoreIntegration.IntegrationType.MERCADOPAGO,
            status=StoreIntegration.IntegrationStatus.ACTIVE
        ).first()

        if integration and integration.access_token:
            return {
                'provider': 'mercadopago',
                'access_token': integration.access_token,
                'sandbox': integration.settings.get('sandbox', False),
            }

        # Credenciais da PLATAFORMA: opt-in explícito, nunca fallback silencioso.
        #
        # Sem esta trava, toda loja sem gateway próprio recebia o dinheiro do
        # cliente final na conta do dono da plataforma — intermediação de
        # pagamento de terceiro sem contrato, e a promessa "o PIX cai direto na
        # sua conta" virava mentira. Loja nova agora falha no cadastro (alto),
        # em vez de falhar no extrato (baixo).
        # A decisão é da LOJA, não de uma lista no .env. A allowlist por slug foi
        # a primeira tentativa e envelheceu mal em um dia: lista manual, invisível
        # no painel, e loja nova do dono nascia com pagamento bloqueado porque
        # ninguém lembrou de editar o ambiente.
        permitidas = set(getattr(settings, 'PLATFORM_GATEWAY_STORE_SLUGS', []) or [])
        da_plataforma = bool(
            getattr(store, 'usa_gateway_da_plataforma', False)
            or store.slug in permitidas
        )
        access_token = getattr(settings, 'MERCADO_PAGO_ACCESS_TOKEN', None)
        if access_token and da_plataforma:
            return {
                'provider': 'mercadopago',
                'access_token': access_token,
                'sandbox': getattr(settings, 'MERCADO_PAGO_SANDBOX', False),
                'da_plataforma': True,
            }

        if access_token:
            logger.warning(
                '[checkout] Loja %s sem gateway próprio e sem usa_gateway_da_plataforma '
                '— pagamento bloqueado de propósito.',
                store.slug,
            )
        return None

    @staticmethod
    def _vale_por_link(order, payment_data: dict) -> dict:
        """Vale de bandeira SEM integração: o pedido nasce, a cobrança vai por QR.

        A Volus não tem API — `api.volus.com.br` não existe nem em DNS, e nenhum
        gateway brasileiro a lista. Mas o cliente que tem o cartão existe e quer
        comprar, então o caminho é o mesmo do dinheiro na entrega: o pedido é
        registrado como pendente e a loja cobra por fora.

        O pedido PRECISA nascer. Sem ele a loja não teria o que cobrar, e o
        cliente repetiria o pedido inteiro na conversa do WhatsApp — que é
        exatamente onde se perde a venda.
        """
        from apps.stores.models import StoreOrder
        from apps.stores.services.voucher import bandeiras
        from apps.stores.services.voucher import registry as voucher_registry

        if order is None:
            return {'success': False, 'error': 'Pagamento com vale exige um pedido.'}

        bandeira = str(payment_data.get('brand') or '').strip().lower()
        if bandeira not in voucher_registry.bandeiras_manuais_da_loja(order.store):
            return {'success': False, 'error': 'Esta loja não aceita essa bandeira de vale.'}

        order.payment_method = 'voucher_link'
        order.payment_status = StoreOrder.PaymentStatus.PENDING
        order.metadata = {**(order.metadata or {}), 'vale_por_link': bandeira}
        order.save(update_fields=['payment_method', 'payment_status', 'metadata', 'updated_at'])

        return {
            'success': True,
            'payment_id': None,
            'status': 'pending',
            'payment_method': 'voucher_link',
            'brand': bandeira,
            'message': (
                f'Pedido registrado. A loja envia o QR Code do {bandeiras.rotulo(bandeira)} '
                f'pelo WhatsApp — é só ler pelo app do seu vale.'
            ),
        }

    @staticmethod
    def _cobrar_voucher(order, payment_data: dict, amount=None) -> dict:
        """Cobrança de vale-refeição/alimentação. Tudo ou nada.

        A linha de StorePayment nasce ANTES da chamada à operadora: em 31/ago o
        único caminho de cobrança sem StorePayment foi o que perdeu dinheiro,
        porque o webhook chegava e não tinha em quem aplicar.
        """
        from decimal import Decimal

        from apps.stores.models import StoreOrder, StorePayment
        from apps.stores.services.voucher import registry
        from apps.stores.services.voucher.base import DadosDoVoucher

        if order is None:
            return {'success': False, 'error': 'Pagamento com vale exige um pedido.'}

        # O gateway sai da BANDEIRA: VR vai pelo Pagar.me, Alelo pela Cielo.
        bandeira = str(payment_data.get('brand') or '').strip().lower()
        gateway = registry.gateway_de_voucher(order.store, bandeira)
        if gateway is None:
            if registry.gateway_de_voucher(order.store) is None:
                return {'success': False, 'error': 'Esta loja não aceita pagamento com vale.'}
            return {'success': False, 'error': 'Esta loja não aceita essa bandeira de vale.'}

        documento = ''.join(ch for ch in str(payment_data.get('holder_document') or '') if ch.isdigit())
        if len(documento) not in (11, 14):
            return {'success': False, 'error': 'Informe o CPF do titular do vale.'}

        token = str(payment_data.get('card_token') or '').strip()
        if not token:
            return {'success': False, 'error': 'Os dados do cartão expiraram. Digite de novo, por favor.'}

        valor = Decimal(str(amount if amount is not None else order.total))
        # "Tudo ou nada" e decisao de produto, nao gentileza do chamador. O painel
        # encaminha `amount` cru do request; sem esta trava, uma chamada de staff
        # cobraria vale parcial e o pedido ficaria pago pela metade.
        if valor != Decimal(str(order.total)):
            return {
                'success': False,
                'error': 'Pagamento com vale é do valor total do pedido.',
            }

        pagamento = StorePayment.objects.create(
            order=order,
            store=order.store,
            gateway=gateway,
            payment_method=StorePayment.PaymentMethod.VOUCHER,
            status=StorePayment.PaymentStatus.PENDING,
            amount=valor,
            external_reference=str(order.id),
            payer_name=str(payment_data.get('holder_name') or '')[:255],
        )

        dados = DadosDoVoucher(
            card_token=token,
            brand=bandeira,
            holder_name=str(payment_data.get('holder_name') or ''),
            holder_document=documento,
        )

        resultado = registry.provider_para(gateway).cobrar(order, dados, total=valor)

        pagamento.external_id = resultado.external_id or ''
        pagamento.gateway_response = resultado.bruto or {}
        pagamento.error_message = resultado.mensagem if not resultado.aprovado else ''

        if resultado.aprovado:
            from django.utils import timezone
            pagamento.status = StorePayment.PaymentStatus.COMPLETED
            pagamento.paid_at = timezone.now()
            pagamento.save()
            # Redundante de proposito: `pagamento.save()` acima ja disparou
            # `_sync_with_order`, que escreve `order.payment_status`. Mantemos o write
            # explicito para que a transicao "pedido pago" esteja VISIVEL no caminho do
            # dinheiro, em vez de escondida num efeito colateral do save do pagamento.
            # Preco: um enqueue extra de `update_customer_stats_on_payment`, que e
            # idempotente (update_stats recalcula, nao incrementa). Nao "otimize" isto
            # sem ler `StorePayment._sync_with_order` inteiro primeiro.
            order.payment_status = StoreOrder.PaymentStatus.PAID
            order.payment_method = 'voucher'
            order.paid_at = timezone.now()
            campos = ['payment_status', 'payment_method', 'paid_at', 'updated_at']
            # Igual ao cartão: pago = confirmado. Sem isto o Alelo da Wanny
            # (CE-2610016820, 01/10) capturou e o pedido ficou 'pending'.
            if order.status in {
                StoreOrder.OrderStatus.PENDING,
                StoreOrder.OrderStatus.PROCESSING,
                StoreOrder.OrderStatus.PAID,
            }:
                order.status = StoreOrder.OrderStatus.CONFIRMED
                if not order.confirmed_at:
                    order.confirmed_at = timezone.now()
                campos += ['status', 'confirmed_at']
            order.save(update_fields=campos)
            try:
                from apps.stores.services.loyalty_service import LoyaltyService
                LoyaltyService.credit_order(order)
            except Exception:
                logger.warning('Falha ao creditar fidelidade do pedido %s', order.id, exc_info=True)
            from apps.stores.services.cashback_service import CashbackService
            CashbackService.credit_order(order)
            return {'success': True, 'payment_id': pagamento.payment_id}

        # 🚨 `pending` NAO e falha. A cobranca segue viva e quem decide e o
        # webhook. Marcar FAILED aqui faria o webhook chegar depois confirmando
        # um pagamento que o sistema ja deu como perdido — que e exatamente o
        # desencontro de 31/ago. A linha fica PENDING e o pedido nao e tocado.
        if resultado.status == 'pending':
            pagamento.save()
            order.payment_method = 'voucher'
            order.save(update_fields=['payment_method', 'updated_at'])
            return {
                'success': True,
                'payment_id': pagamento.payment_id,
                'pending': True,
                'message': 'Estamos confirmando o pagamento com a operadora do vale.',
            }

        pagamento.status = StorePayment.PaymentStatus.FAILED
        pagamento.save()
        # `status` do pedido NÃO é tocado: mexer nele foi o que sumia com a
        # venda da tela de quem está trabalhando (susto de 11/ago).
        order.payment_status = StoreOrder.PaymentStatus.FAILED
        order.save(update_fields=['payment_status', 'updated_at'])
        return {'success': False, 'error': resultado.mensagem}

    @staticmethod
    def _cobrar_cartao_pagarme(order, payment_data: dict, amount=None) -> dict:
        """Crédito pela Pagar.me — mesmo molde de `_cobrar_voucher`: a linha
        de StorePayment nasce ANTES da chamada e `pending` não é recusa."""
        from decimal import Decimal

        import requests
        from django.utils import timezone

        from apps.stores.models import StoreOrder, StorePayment
        from apps.stores.services import cartao_pagarme, pagarme_orders

        if order is None:
            return {'success': False, 'error': 'Pagamento com cartão exige um pedido.'}
        gateway = cartao_pagarme.gateway_do_cartao(order.store)
        if gateway is None:
            return {'success': False, 'error': 'Esta loja não aceita cartão pelo app agora. Pague no PIX.'}
        token = str(payment_data.get('card_token') or '').strip()
        if not token:
            return {'success': False, 'error': 'Os dados do cartão expiraram. Digite de novo, por favor.'}

        valor = Decimal(str(amount if amount is not None else order.total))
        pagamento = StorePayment.objects.create(
            order=order, store=order.store, gateway=gateway,
            payment_method=StorePayment.PaymentMethod.CREDIT_CARD,
            status=StorePayment.PaymentStatus.PENDING,
            amount=valor, external_reference=str(order.id),
            payer_name=str(payment_data.get('holder_name') or '')[:255],
        )
        payload = cartao_pagarme.build_payload(
            order, card_token=token,
            holder_name=str(payment_data.get('holder_name') or ''),
            holder_document=str(payment_data.get('holder_document') or ''),
            total=valor,
            ip=str(payment_data.get("_client_ip") or ""),
        )
        try:
            status_code, body = pagarme_orders.create_order(gateway.api_key, payload)
        except requests.RequestException as erro:
            logger.error('Pagar.me inacessível no cartão: %s', erro)
            pagamento.status = StorePayment.PaymentStatus.FAILED
            pagamento.error_message = 'rede'
            pagamento.save()
            return {'success': False, 'error': 'Não conseguimos falar com o banco agora. Tente de novo ou pague no PIX.'}

        ok, status, external_id, motivo = pagarme_orders.interpret(status_code, body)
        pagamento.external_id = external_id or ''
        pagamento.gateway_response = body or {}

        if ok and status == 'approved':
            agora = timezone.now()
            pagamento.status = StorePayment.PaymentStatus.COMPLETED
            pagamento.paid_at = agora
            pagamento.save()
            order.payment_status = StoreOrder.PaymentStatus.PAID
            order.payment_method = 'credit_card'
            order.payment_id = external_id or ''
            order.paid_at = agora
            campos = ['payment_status', 'payment_method', 'payment_id', 'paid_at', 'updated_at']
            if order.status in {
                StoreOrder.OrderStatus.PENDING,
                StoreOrder.OrderStatus.PROCESSING,
                StoreOrder.OrderStatus.PAID,
            }:
                order.status = StoreOrder.OrderStatus.CONFIRMED
                if not order.confirmed_at:
                    order.confirmed_at = agora
                campos += ['status', 'confirmed_at']
            order.save(update_fields=campos)
            try:
                from apps.stores.services.loyalty_service import LoyaltyService
                LoyaltyService.credit_order(order)
            except Exception:
                logger.warning('Falha ao creditar fidelidade do pedido %s', order.id, exc_info=True)
            from apps.stores.services.cashback_service import CashbackService
            CashbackService.credit_order(order)
            return {'success': True, 'status': 'approved', 'payment_id': external_id,
                    'payment_method': 'credit_card', 'requires_redirect': False}

        if status == 'pending':
            pagamento.save()
            order.payment_method = 'credit_card'
            order.payment_id = external_id or ''
            order.save(update_fields=['payment_method', 'payment_id', 'updated_at'])
            return {'success': True, 'status': 'pending', 'payment_id': external_id,
                    'payment_method': 'credit_card', 'requires_redirect': False}

        pagamento.status = StorePayment.PaymentStatus.FAILED
        mensagem = cartao_pagarme.mensagem_de_recusa(cartao_pagarme.motivo_real(body, motivo))
        pagamento.error_message = mensagem
        pagamento.save()
        order.payment_status = StoreOrder.PaymentStatus.FAILED
        order.save(update_fields=['payment_status', 'updated_at'])
        return {'success': False, 'error': mensagem}

    #: Rótulo do pedido que não deve nada (resgate cobrindo tudo, retirada).
    SEM_COBRANCA = 'sem_cobranca'

    @staticmethod
    def quitar_sem_cobranca(order) -> dict:
        """Pedido de total zero: pago e confirmado sem passar por cobrança.

        19/10, Wanny (CE-2610192528): salada do resgate + retirada = R$ 0,00.
        O checkout tentou um PIX de zero, `create_payment` recusou e o pedido
        nasceu `failed` — a cliente viu erro num pedido que estava certo.
        Não há o que cobrar, então o pedido segue o mesmo caminho do pago no
        cartão: PAID + CONFIRMED + fidelidade/cashback (ambos contam zero de
        dinheiro, mas o crédito de carimbo das saladas pagas tem de rodar).

        Devolve o mesmo contrato de `create_payment` com `status='approved'`:
        é o que leva a tela — inclusive a versão antiga em cache — ao sucesso.
        """
        from django.utils import timezone

        agora = timezone.now()
        order.payment_status = StoreOrder.PaymentStatus.PAID
        order.payment_method = CheckoutService.SEM_COBRANCA
        order.paid_at = agora
        campos = ['payment_status', 'payment_method', 'paid_at', 'updated_at']
        if order.status in {
            StoreOrder.OrderStatus.PENDING,
            StoreOrder.OrderStatus.PROCESSING,
            StoreOrder.OrderStatus.PAID,
        }:
            order.status = StoreOrder.OrderStatus.CONFIRMED
            if not order.confirmed_at:
                order.confirmed_at = agora
            campos += ['status', 'confirmed_at']
        order.save(update_fields=campos)
        try:
            from apps.stores.services.loyalty_service import LoyaltyService
            LoyaltyService.credit_order(order)
        except Exception:
            logger.warning('Falha ao creditar fidelidade do pedido %s', order.id, exc_info=True)
        from apps.stores.services.cashback_service import CashbackService
        CashbackService.credit_order(order)
        logger.info('Pedido %s sem valor a cobrar: quitado sem cobrança', order.order_number)
        return {
            'success': True,
            'status': 'approved',
            'payment_id': None,
            'payment_method': CheckoutService.SEM_COBRANCA,
        }

    @staticmethod
    def registrar_cobranca_que_falhou(order) -> None:
        """Marca o pedido cuja cobrança nem chegou a ser criada.

        `create_payment` tem duas formas de dizer não: devolver
        `{'success': False}` (e aí ela mesma marca FAILED) ou LEVANTAR — loja
        sem credencial do gateway, provedor fora do ar. Quem chama e engole a
        exceção precisa marcar o pedido, senão ele fica `pending` sem cobrança
        nenhuma: a cobrança fantasma do incidente de 06/jul. Um lugar só,
        usado pelo checkout do site e pelo pedido do WhatsApp.

        Só `payment_status`: o `status` do pedido não conta história de
        pagamento (susto de 11/ago — a venda sumia da tela).
        """
        if order is None or order.payment_status == StoreOrder.PaymentStatus.FAILED:
            return
        order.payment_status = StoreOrder.PaymentStatus.FAILED
        order.save(update_fields=['payment_status', 'updated_at'])

    @staticmethod
    def create_payment(
        order: StoreOrder,
        payment_method: str = 'pix',
        payment_data: dict = None,
        amount=None,
        store: Store = None,
        description: str = None,
    ) -> dict:
        """Create a payment for an order using Mercado Pago.

        Fase 3 (Opção A): para PIX cria um StorePayment (fonte da verdade das
        cobranças) e espelha order.pix_* (compat storefront/print/bot).

        - `amount` opcional: valor da cobrança PIX (default = order.amount_due).
        - `order=None` + `store` + `amount`: cobrança AVULSA (sem pedido).
        - Idempotência: reusa StorePayment PENDING não-expirada (mesmo valor).
        """
        import mercadopago
        from decimal import Decimal
        from apps.stores.models import StorePayment

        # Loja-alvo: do pedido quando há order, senão o store explícito (avulso).
        target_store = order.store if order else store
        if target_store is None:
            raise ValueError("Loja obrigatoria para a cobranca")

        from apps.stores.formas_de_pagamento import PAGOS_NA_ENTREGA, rotulo
        if payment_method in PAGOS_NA_ENTREGA:
            if order is None:
                raise ValueError("Pagamento na entrega requer pedido")
            order.payment_method = payment_method
            order.payment_status = StoreOrder.PaymentStatus.PENDING
            order.save(update_fields=['payment_method', 'payment_status', 'updated_at'])

            return {
                'success': True,
                'payment_id': None,
                'status': 'pending',
                'payment_method': payment_method,
                'message': f'{rotulo(payment_method)} na entrega/retirada'
            }

        if payment_method == 'voucher_link':
            return CheckoutService._vale_por_link(order, payment_data or {})

        if payment_method == 'voucher':
            return CheckoutService._cobrar_voucher(order, payment_data or {}, amount)
        if payment_method in {'card', 'credit_card'} and (payment_data or {}).get('gateway') == 'pagarme':
            return CheckoutService._cobrar_cartao_pagarme(order, payment_data or {}, amount)

        credentials = CheckoutService.get_payment_credentials(target_store)
        if not credentials:
            raise ValueError("Credenciais de pagamento nao configuradas")

        # Timeout explícito: o default (60s x 3 retries) pode segurar o worker
        # do checkout por minutos se o MP pendurar.
        from mercadopago.config import RequestOptions
        sdk = mercadopago.SDK(
            credentials['access_token'],
            request_options=RequestOptions(connection_timeout=20.0, max_retries=2),
        )
        payment_payload = payment_data or {}
        # payer_email para os fluxos baseados em pedido (cartão). PIX recomputa
        # o seu próprio (suporta avulso sem order).
        payer_email = get_valid_email_for_payment(order) if order is not None else None

        if payment_method == 'pix':
            # Valor da cobrança: explícito > amount_due do pedido. Avulso exige amount.
            if amount is None:
                if order is None:
                    raise ValueError("Valor obrigatorio para cobranca avulsa")
                amount = order.amount_due
            amount = Decimal(str(amount)).quantize(Decimal('0.01'))
            if amount <= Decimal('0.00'):
                raise ValueError("Valor da cobranca deve ser maior que zero")

            # Idempotência: reusa cobrança PIX pendente não-expirada de mesmo valor.
            existing = StorePayment.objects.filter(
                order=order,
                store=target_store,
                payment_method=StorePayment.PaymentMethod.PIX,
                status=StorePayment.PaymentStatus.PENDING,
                amount=amount,
            ).filter(
                Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
            ).order_by('-created_at').first()
            if existing:
                return {
                    'success': True,
                    'payment_id': existing.external_id,
                    'status': 'pending',
                    'payment_method': 'pix',
                    'pix_code': existing.qr_code,
                    'pix_qr_code': existing.qr_code_base64,
                    'ticket_url': existing.ticket_url,
                    'amount': str(existing.amount),
                    'payment_db_id': str(existing.id),
                    'pix_recipient_name': CheckoutService.nome_do_recebedor_pix(credentials),
                    'requires_redirect': False,
                    'reused': True,
                }

            if order is not None:
                payer_email = get_valid_email_for_payment(order)
                name = order.customer_name or 'Cliente'
                mp_description = f"Pedido #{order.order_number} - {target_store.name}"
                external_reference = str(order.id)
            else:
                payer_email = (
                    payment_payload.get('payer_email')
                    or (target_store.owner.email if target_store.owner else None)
                    or 'cliente@noreply.com'
                )
                name = payment_payload.get('payer_name') or 'Cliente'
                mp_description = description or f"Cobranca - {target_store.name}"
                # `avulso:<loja>` é igual para TODAS as cobranças avulsas da
                # loja — serve para o webhook achar a loja, não a cobrança.
                # Quem precisa reconciliar uma cobrança específica (a carteira
                # precisa saber QUAL pacote e de QUEM) manda a própria
                # referência, única, no payload.
                external_reference = (
                    str(payment_payload.get('external_reference') or '').strip()
                    or f"avulso:{target_store.id}"
                )
            logger.info(f"Using email for payment: {payer_email}")

            # PIX pela Orders API (/v1/orders), o mesmo caminho do cartão desde
            # 17/06. A rota antiga (/v1/payments) responde 403 PolicyAgent para
            # aplicações registradas como "Checkout Transparente via Orders" —
            # foi o que derrubou o PIX de todas as lojas em 19/08.
            from apps.stores.services import mp_orders

            if order is not None:
                order_payload = mp_orders.build_pix_order_payload(
                    order, payer_email, payment_payload, amount=amount,
                )
            else:
                # Cobrança avulsa: sem pedido não há itens nem endereço.
                first_name, last_name = mp_orders.split_name(name)
                order_payload = {
                    'type': 'online',
                    'processing_mode': 'automatic',
                    'total_amount': str(amount),
                    'external_reference': external_reference,
                    'description': mp_description[:256],
                    'payer': {
                        'email': payer_email,
                        'first_name': first_name,
                        'last_name': last_name,
                    },
                    'transactions': {'payments': [{
                        'amount': str(amount),
                        'payment_method': {'id': 'pix', 'type': 'bank_transfer'},
                    }]},
                }

            # Loja OAuth com comissão: PIX pela /v1/payments + application_fee.
            # Também sem pedido (sacola da casa `casa:<id>`, carteira): a Orders
            # API recusa ':' na referência e não cobraria a comissão.
            pix_com_split = mp_orders.cobra_comissao(target_store)
            if pix_com_split:
                if order is not None:
                    order_payload = mp_orders.build_split_pix_payment(
                        order, payer_email, payment_payload, amount=amount,
                    )
                else:
                    order_payload = mp_orders.build_split_pix_avulso(
                        target_store, amount, external_reference=external_reference,
                        description=mp_description, payer_email=payer_email, payer_name=name,
                    )
                status_code, body = mp_orders.create_payment(
                    credentials['access_token'], order_payload,
                )
                pix_criado, _status_pix, _pix_id, _detalhe = mp_orders.interpret_payment(status_code, body)
            else:
                status_code, body = mp_orders.create_order(
                    credentials['access_token'], order_payload,
                )
                pix_criado, _status_pix, _pix_id, _detalhe = mp_orders.interpret(status_code, body)
            result = {"status": status_code, "response": body}

            if pix_criado:
                dados_pix = (
                    mp_orders.extract_pix_payment(body) if pix_com_split
                    else mp_orders.extract_pix(body)
                )
                # `_status_pix` vem do interpret(): action_required/pending → 'pending'.
                payment = {"id": dados_pix.get("payment_id"), "status": _status_pix}
                pix_data = {
                    "qr_code": dados_pix.get("qr_code", ""),
                    "qr_code_base64": dados_pix.get("qr_code_base64", ""),
                    "ticket_url": dados_pix.get("ticket_url", ""),
                    "expiration_date": dados_pix.get("date_of_expiration"),
                }
                expires_at = timezone.now() + timedelta(hours=24)

                # StorePayment é a fonte da verdade da cobrança.
                store_payment = StorePayment.objects.create(
                    order=order,
                    store=target_store,
                    amount=amount,
                    payment_method=StorePayment.PaymentMethod.PIX,
                    status=StorePayment.PaymentStatus.PENDING,
                    external_id=str(payment["id"]),
                    external_reference=external_reference,
                    qr_code=pix_data.get("qr_code", ""),
                    qr_code_base64=pix_data.get("qr_code_base64", ""),
                    ticket_url=pix_data.get("ticket_url", ""),
                    payer_email=payer_email or "",
                    payer_name=name,
                    expires_at=expires_at,
                )

                # Espelho no pedido (cobrança ativa) — compat storefront/print/bot.
                if order is not None:
                    order.payment_id = str(payment["id"])
                    order.payment_method = 'pix'
                    order.payment_status = StoreOrder.PaymentStatus.PENDING
                    order.pix_code = pix_data.get("qr_code", "")
                    order.pix_qr_code = pix_data.get("qr_code_base64", "")
                    order.pix_ticket_url = pix_data.get("ticket_url", "")
                    order.pix_expires_at = expires_at
                    order.save(update_fields=[
                        'payment_id',
                        'payment_method',
                        'payment_status',
                        'pix_code',
                        'pix_qr_code',
                        'pix_ticket_url',
                        'pix_expires_at',
                        'updated_at',
                    ])

                return {
                    'success': True,
                    'payment_id': payment["id"],
                    'status': payment["status"],
                    'payment_method': 'pix',
                    'pix_code': store_payment.qr_code,
                    'pix_qr_code': store_payment.qr_code_base64,
                    'ticket_url': store_payment.ticket_url,
                    'amount': str(amount),
                    'payment_db_id': str(store_payment.id),
                    'pix_recipient_name': CheckoutService.nome_do_recebedor_pix(credentials),
                    'expiration': pix_data.get("expiration_date"),
                    'requires_redirect': False,
                }

            logger.error(f"Payment creation failed: {result}")

            # PIX recusado NÃO vira link de pagamento (removido em 17/nov a
            # pedido do dono). O desvio de 19/08 era mudo: escondia todo PIX
            # quebrado (sobrenome vazio 31/08, combo sem external_code 17/nov)
            # mandando o checkout do MP no lugar do copia-e-cola.
            # Honesto sem ser destrutivo: `payment_status=FAILED` já impede o
            # pedido de fingir cobrança ativa. Mexer no `status` era o que
            # sumia com a venda da tela de quem está trabalhando — foi o susto
            # do pedido da Aline em 11/ago, pelo caminho do cartão.
            if order is not None:
                order.payment_status = StoreOrder.PaymentStatus.FAILED
                order.save(update_fields=['payment_status', 'updated_at'])
                CheckoutService._release_coupon(order)
            corpo_erro = result.get("response", {}) or {}
            erros = corpo_erro.get("errors") or []
            mensagem = (
                (erros[0] or {}).get("message") if isinstance(erros, list) and erros
                else corpo_erro.get("message")
            )
            return {
                'success': False,
                'error': mensagem or "Erro ao criar pagamento",
            }

        if payment_method in {'credit_card', 'debit_card', 'card'}:
            card_token = payment_payload.get('token')
            payment_method_id = payment_payload.get('payment_method_id')
            payer_data = payment_payload.get('payer', {}) if isinstance(payment_payload.get('payer'), dict) else {}
            identification_type = payer_data.get('identification_type') or payer_data.get('identificationType')
            identification_number = payer_data.get('identification_number') or payer_data.get('identificationNumber')
            storefront_base_url = CheckoutService.get_storefront_base_url(order.store, payment_payload)
            allow_redirect = bool(
                payment_payload.get('allow_redirect')
                or payment_payload.get('use_hosted_checkout')
                or payment_payload.get('hosted_checkout')
            )

            if card_token and payment_method_id:
                installments = payment_payload.get('installments') or 1
                try:
                    installments = int(installments)
                except (TypeError, ValueError):
                    installments = 1

                # Orders API (Checkout Transparente via Orders) — payload rico do
                # pedido real (itens, pagador, endereço, statement_descriptor, device_id).
                from apps.stores.services import mp_orders
                device_id = (
                    payment_payload.get('device_id')
                    or payment_payload.get('deviceId')
                    or payment_payload.get('device_session_id')
                )
                payment_type = mp_orders.tipo_do_cartao(payment_method, payment_payload)
                dados_do_pagador = {
                    'identification_type': identification_type,
                    'identification_number': identification_number,
                    'customer_id': payment_payload.get('_mp_customer_id'),
                }
                if mp_orders.cobra_comissao(order.store):
                    # Loja OAuth com comissão: /v1/payments + application_fee
                    # (a Orders API ignora a comissão — ver mp_orders).
                    split_payload = mp_orders.build_split_card_payment(
                        order,
                        card_token=card_token,
                        payment_method_id=payment_method_id,
                        installments=max(1, installments),
                        payer_email=payer_data.get('email') or payer_email,
                        payer_data=dados_do_pagador,
                    )
                    status_code, body = mp_orders.create_payment(
                        credentials['access_token'], split_payload, device_id=device_id,
                    )
                    ok, mapped_status, pay_id, status_detail = mp_orders.interpret_payment(status_code, body)
                else:
                    order_payload = mp_orders.build_order_payload(
                        order,
                        card_token=card_token,
                        payment_method_id=payment_method_id,
                        installments=max(1, installments),
                        payer_email=payer_data.get('email') or payer_email,
                        payer_data=dados_do_pagador,
                        payment_type=payment_type,
                    )
                    status_code, body = mp_orders.create_order(
                        credentials['access_token'], order_payload, device_id=device_id,
                    )
                    ok, mapped_status, pay_id, status_detail = mp_orders.interpret(status_code, body)

                if ok:
                    order.payment_id = pay_id or str(body.get('id', ''))
                    order.payment_method = payment_method
                    if mapped_status == 'approved':
                        order.status = StoreOrder.OrderStatus.CONFIRMED
                        order.payment_status = StoreOrder.PaymentStatus.PAID
                        order.paid_at = timezone.now()
                        if not order.confirmed_at:
                            order.confirmed_at = timezone.now()
                    else:  # pending / action_required
                        order.payment_status = StoreOrder.PaymentStatus.PENDING
                    order.save()
                    if mapped_status == 'approved':
                        try:
                            from apps.stores.services.loyalty_service import LoyaltyService
                            LoyaltyService.credit_order(order)
                        except Exception:
                            logger.warning('Falha ao creditar fidelidade do pedido %s', order.id, exc_info=True)

                        from apps.stores.services.cashback_service import CashbackService
                        CashbackService.credit_order(order)

                    return {
                        'success': True,
                        'payment_id': order.payment_id,
                        'status': 'approved' if mapped_status == 'approved' else 'pending',
                        'status_detail': status_detail,
                        'payment_method': payment_method,
                        'requires_redirect': False,
                    }

                # O pedido NUNCA vira FAILED por causa do pagamento: em 11/ago
                # o pedido da Aline (R$ 270,37) apareceu no painel e sumiu um
                # segundo depois, e para a dona da loja foi como se alguém
                # tivesse excluído a venda. Cartão recusado é venda a
                # recuperar — quem conta essa história é o `payment_status`.
                if mp_orders.eh_erro_de_payload(status_code, body):
                    # Erro NOSSO de formato: o cartão nem foi consultado. Marcar
                    # o pagamento como falho seria mentira no histórico.
                    logger.error(
                        'Orders API recusou nosso payload (pedido %s): %s %s',
                        order.order_number, status_code, body,
                        extra={'payment.payload_error': True, 'order_id': str(order.id)},
                    )
                    order.payment_status = StoreOrder.PaymentStatus.PENDING
                    order.save(update_fields=['payment_status', 'updated_at'])
                    CheckoutService._release_coupon(order)
                    return {
                        'success': False,
                        'error': (
                            'Não conseguimos enviar o pagamento ao Mercado Pago. '
                            'O pedido foi mantido — tente outra forma de pagamento.'
                        ),
                    }

                logger.error(f"Orders API card payment failed: {status_code} {body}")
                order.payment_status = StoreOrder.PaymentStatus.FAILED
                order.save(update_fields=['payment_status', 'updated_at'])
                CheckoutService._release_coupon(order)
                return {
                    'success': False,
                    # Nunca devolver o `status_detail` cru: é código técnico em
                    # inglês e o cliente fica sem saber o que fazer a seguir.
                    'error': mp_orders.mensagem_de_recusa(status_detail),
                    'status_detail': status_detail,
                }

            if not allow_redirect:
                missing_fields = []
                if not card_token:
                    missing_fields.append('token')
                if not payment_method_id:
                    missing_fields.append('payment_method_id')

                missing_fields_str = ', '.join(missing_fields) if missing_fields else 'dados do cartao'
                logger.warning(
                    "Direct card payment requested without required Mercado Pago data for order %s. Missing: %s",
                    order.order_number,
                    missing_fields_str,
                )
                return {
                    'success': False,
                    'error': f'Dados do cartao incompletos para pagamento direto ({missing_fields_str}).',
                }

            # Antifraude: mesma preference rica do link (payer completo, itens
            # reais quando a soma bate, statement_descriptor).
            from apps.stores.services import mp_orders
            card_total = Decimal(str(order.total)).quantize(Decimal('0.01'))
            card_items = mp_orders.build_preference_items(order)
            card_items_sum = sum(
                (Decimal(str(i['unit_price'])) * i['quantity'] for i in card_items),
                Decimal('0.00'),
            )
            if not card_items or card_items_sum.quantize(Decimal('0.01')) != card_total:
                card_items = [{
                    "title": f"Pedido #{order.order_number}",
                    "quantity": 1,
                    "unit_price": float(order.total),
                    "currency_id": "BRL",
                }]

            preference_data = {
                "items": card_items,
                "payer": mp_orders.build_preference_payer(
                    order, payer_email, document=identification_number,
                ),
                "statement_descriptor": mp_orders.statement_descriptor(order.store),
                "metadata": {
                    "store_slug": order.store.slug,
                    "order_id": str(order.id),
                },
                "external_reference": str(order.id),
                "back_urls": {
                    "success": f"{storefront_base_url}/sucesso?order={order.id}",
                    "failure": f"{storefront_base_url}/erro?order={order.id}",
                    "pending": f"{storefront_base_url}/pendente?order={order.id}",
                },
                "auto_return": "approved",
                # COM o slug, como o link de pagamento já fazia. O webhook chega
                # só com o id do pagamento; para buscá-lo no MP é preciso a
                # credencial da loja, e sem o slug na URL não há por onde
                # descobrir qual loja é. Era o beco sem saída que descartava o
                # aviso com 200 e fazia o MP parar de reenviar.
                "notification_url": (
                    f"{settings.BASE_URL}/webhooks/payments/mercadopago/{order.store.slug}/"
                ),
            }

            # Comissão da plataforma. Na preference o campo é NÚMERO — string
            # devolve 400 invalid_field_type, ao contrário da Orders API.
            comissao = mp_orders.comissao_para_preferencia(order.store, card_total)
            if comissao:
                preference_data["marketplace_fee"] = comissao

            result = sdk.preference().create(preference_data)

            if result["status"] == 201:
                preference = result["response"]
                order.payment_preference_id = preference['id']
                order.payment_method = payment_method
                order.payment_status = StoreOrder.PaymentStatus.PENDING
                order.save(update_fields=[
                    'payment_preference_id',
                    'payment_method',
                    'payment_status',
                    'updated_at',
                ])

                # A cobrança existe para o PIX e para o link; faltava aqui. Sem
                # ela o pagamento por cartão não aparecia em "Cobranças" no
                # painel e não tinha por onde ser reconciliado.
                StorePayment.objects.create(
                    order=order,
                    store=order.store,
                    amount=card_total,
                    payment_method=(
                        StorePayment.PaymentMethod.DEBIT_CARD
                        if payment_method == 'debit_card'
                        else StorePayment.PaymentMethod.CREDIT_CARD
                    ),
                    status=StorePayment.PaymentStatus.PENDING,
                    external_id=str(preference['id']),
                    external_reference=str(order.id),
                    payment_url=preference.get('init_point') or '',
                    payer_email=payer_email or '',
                    payer_name=order.customer_name or 'Cliente',
                )

                return {
                    'success': True,
                    'preference_id': preference['id'],
                    'payment_method': payment_method,
                    'status': 'pending',
                    'requires_redirect': True,
                    'init_point': preference['init_point'],
                    'sandbox_init_point': preference.get('sandbox_init_point'),
                }

            logger.error(f"Preference creation failed: {result}")
            return {
                'success': False,
                'error': result.get('response', {}).get('message', 'Erro ao criar preferencia'),
            }

        if payment_method == 'link':
            # Link de pagamento (Checkout Pro / preference): página hospedada onde
            # o cliente escolhe cartão/PIX/boleto. Funciona avulso (sem pedido) ou
            # sobre um pedido. O payment id real só existe quando o cliente paga —
            # por isso a cobrança guarda o preference id em external_id e um
            # external_reference único (`splink:<token>`) pra o webhook reconciliar.
            import uuid

            if amount is None:
                if order is None:
                    raise ValueError("Valor obrigatorio para link avulso")
                amount = order.amount_due
            amount = Decimal(str(amount)).quantize(Decimal('0.01'))
            if amount <= Decimal('0.00'):
                raise ValueError("Valor da cobranca deve ser maior que zero")

            # Idempotência (espelha a do PIX): clique repetido reusa a cobrança
            # pendente de mesmo valor em vez de criar outra preference. Sem
            # isto, três cliques viravam três links vivos do MESMO valor — o
            # cliente podia pagar dois e o painel listava três "Aguardando"
            # idênticos, sem dizer qual mandar (pedido CE-2609098839, 09/set).
            links_pendentes = StorePayment.objects.filter(
                order=order,
                store=target_store,
                payment_method=StorePayment.PaymentMethod.OTHER,
                status=StorePayment.PaymentStatus.PENDING,
                amount=amount,
            ).exclude(payment_url='').filter(
                Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
            )
            if order is None:
                links_pendentes = CheckoutService._mesma_cobranca_avulsa(
                    links_pendentes, payment_payload, description,
                )
            existing_link = links_pendentes.order_by('-created_at').first()
            if existing_link:
                return {
                    'success': True,
                    'payment_method': 'link',
                    'status': 'pending',
                    'payment_url': existing_link.payment_url,
                    'init_point': existing_link.payment_url,
                    'preference_id': existing_link.external_id,
                    'payment_db_id': str(existing_link.id),
                    'amount': str(existing_link.amount),
                    'requires_redirect': True,
                    'reused': True,
                }

            from apps.stores.services import mp_orders

            # Antifraude: preference rica (payer real, itens, statement_descriptor)
            # derruba o cc_rejected_high_risk. NUNCA usar o e-mail do dono como
            # payer — o MP lê como auto-pagamento (red flag de fraude).
            payer_block = None
            if order is not None:
                link_payer_email = get_valid_email_for_payment(order)
                link_payer_name = order.customer_name or 'Cliente'
                mp_title = f"Pedido #{order.order_number} - {target_store.name}"
                payer_block = mp_orders.build_preference_payer(
                    order, link_payer_email,
                    document=payment_payload.get('payer_document'),
                )
                mp_items = mp_orders.build_preference_items(order)
            else:
                link_payer_email = (payment_payload.get('payer_email') or '').strip() or None
                link_payer_name = payment_payload.get('payer_name') or 'Cliente'
                mp_title = description or f"Cobranca - {target_store.name}"
                mp_items = []
                doc = mp_orders.clean_document(payment_payload.get('payer_document'))
                if link_payer_email or doc:
                    # Sem dados, melhor NÃO mandar payer: o Checkout Pro coleta
                    # os dados reais do comprador (melhor pro antifraude).
                    payer_block = {}
                    if link_payer_email:
                        payer_block['email'] = link_payer_email
                    if payment_payload.get('payer_name'):
                        first, last = mp_orders.split_name(link_payer_name)
                        payer_block['name'] = first
                        payer_block['surname'] = last
                    if doc:
                        payer_block['identification'] = {'type': 'CPF', 'number': doc}

            # A preference cobra a SOMA dos itens: só usa itens reais quando a
            # soma bate com o valor da cobrança (taxa/desconto divergem → item único).
            items_sum = sum(
                (Decimal(str(i['unit_price'])) * i['quantity'] for i in mp_items),
                Decimal('0.00'),
            )
            if not mp_items or items_sum.quantize(Decimal('0.01')) != amount:
                mp_items = [{
                    "title": mp_title,
                    "quantity": 1,
                    "unit_price": float(amount),
                    "currency_id": "BRL",
                }]

            # Referência própria vence o `splink:` genérico. Isto importa no
            # FALLBACK: quando o PIX é recusado, a cobrança vem parar aqui
            # carregando o payload original. Se o `splink:` sobrescrevesse a
            # referência da carteira, o webhook não teria como saber de quem é
            # o saldo — o cliente pagaria o pacote e não receberia nada, e a
            # cobrança ainda viraria um pedido fantasma "Cobrança por link de
            # pagamento" no painel.
            external_reference = (
                str(payment_payload.get('external_reference') or '').strip()
                or f"splink:{uuid.uuid4().hex}"
            )
            storefront_base_url = CheckoutService.get_storefront_base_url(target_store, payment_payload)
            # notification_url COM slug: o webhook resolve a loja (credenciais) pela
            # URL, já que a cobrança-link não casa por external_id antes do pagto.
            notification_url = f"{settings.BASE_URL}/webhooks/payments/mercadopago/{target_store.slug}/"

            preference_data = {
                "items": mp_items,
                "external_reference": external_reference,
                "statement_descriptor": mp_orders.statement_descriptor(target_store),
                "metadata": {
                    "store_slug": target_store.slug,
                    **({"order_id": str(order.id)} if order is not None else {}),
                },
                "back_urls": {
                    "success": f"{storefront_base_url}/sucesso",
                    "failure": f"{storefront_base_url}/erro",
                    "pending": f"{storefront_base_url}/pendente",
                },
                "auto_return": "approved",
                "notification_url": notification_url,
            }
            if payer_block:
                preference_data["payer"] = payer_block

            comissao = mp_orders.comissao_para_preferencia(target_store, amount)
            if comissao:
                preference_data["marketplace_fee"] = comissao

            result = sdk.preference().create(preference_data)

            if result["status"] == 201:
                preference = result["response"]
                init_point = preference.get("init_point")

                store_payment = StorePayment.objects.create(
                    order=order,
                    store=target_store,
                    amount=amount,
                    payment_method=StorePayment.PaymentMethod.OTHER,
                    status=StorePayment.PaymentStatus.PENDING,
                    external_id=str(preference["id"]),
                    external_reference=external_reference,
                    payment_url=init_point or "",
                    payer_email=link_payer_email or "",
                    payer_name=link_payer_name,
                    # A descrição ia só para o título da preference no MP. Sem
                    # ela aqui, a lista de cobranças do painel é uma pilha de
                    # valores sem rótulo e o lojista não sabe qual link é de quem.
                    metadata=({'description': description} if description else {}),
                )

                if order is not None:
                    order.payment_preference_id = preference["id"]
                    order.payment_status = StoreOrder.PaymentStatus.PENDING
                    order.save(update_fields=[
                        'payment_preference_id',
                        'payment_status',
                        'updated_at',
                    ])

                return {
                    'success': True,
                    'payment_method': 'link',
                    'status': 'pending',
                    'payment_url': init_point,
                    'init_point': init_point,
                    'sandbox_init_point': preference.get('sandbox_init_point'),
                    'preference_id': preference['id'],
                    'payment_db_id': str(store_payment.id),
                    'amount': str(amount),
                    'requires_redirect': True,
                }

            logger.error(f"Link preference creation failed: {result}")
            return {
                'success': False,
                'error': result.get('response', {}).get('message', 'Erro ao criar link de pagamento'),
            }

        raise ValueError(f"Metodo de pagamento nao suportado: {payment_method}")

    @staticmethod
    @transaction.atomic
    def process_payment_webhook(
        payment_id: str,
        status: str,
        external_reference: str = None,
        payment_method: str = None,
        pagador: dict = None,
    ) -> StoreOrder:
        """Process payment webhook and update order/charge status.

        Fase 3 (Opção A): casa primeiro o StorePayment por external_id
        (multi-charge nativo). Mantém o FALLBACK LEGADO por order.payment_id
        para pedidos antigos sem StorePayment (prod cobra de verdade desde
        17/jun — não pode regressar).

        Link de pagamento: a cobrança-link guarda o preference id em external_id
        (o payment id real só existe quando o cliente paga). Casa pelo
        external_reference único (`splink:<token>`) e grava o payment id.
        """
        from apps.stores.models import StorePayment

        store_payment = StorePayment.objects.select_for_update().filter(
            external_id=str(payment_id)
        ).order_by('-created_at').first()

        if store_payment is None and external_reference and str(external_reference).startswith('splink:'):
            store_payment = StorePayment.objects.select_for_update().filter(
                external_reference=str(external_reference)
            ).order_by('-created_at').first()
            if store_payment is not None and store_payment.external_id != str(payment_id):
                store_payment.external_id = str(payment_id)
                store_payment.save(update_fields=['external_id', 'updated_at'])

        if store_payment is not None:
            # O método REAL só existe depois que o cliente escolhe no Checkout
            # Pro. A cobrança-link nasce 'other'; aqui ela aprende, e o pedido
            # aprende junto pelo _sync_with_order. Sem isto o painel mostrava
            # "other" para sempre num pedido pago no cartão.
            if payment_method and store_payment.payment_method != payment_method:
                store_payment.payment_method = payment_method
                store_payment.save(update_fields=['payment_method', 'updated_at'])
            if status == 'approved':
                CheckoutService._identificar_pagador_do_link(store_payment, pagador)
            return CheckoutService._handle_storepayment_webhook(store_payment, status)

        # Fallback legado: casa o pedido diretamente pelo payment_id.
        order = StoreOrder.objects.select_for_update().filter(
            payment_id=str(payment_id)
        ).first()

        if order is None:
            # Redirect (Checkout Pro de cartão): a preference nasce com
            # `external_reference = str(order.id)` e NÃO cria cobrança. Sem esta
            # linha o pagamento aprovado não casa com nada — foi assim que os
            # R$ 35,99 da Dênia (CE-2608318490) ficaram no Mercado Pago com o
            # pedido `pending` no painel, em 31/08.
            #
            # `filter(id=...)` com texto que não é UUID levanta ValidationError e
            # derruba o webhook inteiro; `subpix:<uuid>:<competência>` e
            # `splink:<hex>` passam por aqui o tempo todo. Daí a conversão
            # explícita, que simplesmente não casa quando não é um id de pedido.
            referencia_de_pedido = CheckoutService._uuid_de_pedido(external_reference)
            if referencia_de_pedido is not None:
                order = StoreOrder.objects.select_for_update().filter(
                    id=referencia_de_pedido
                ).first()
                if order is not None and order.payment_id != str(payment_id):
                    # O reenvio do MP passa a casar na primeira consulta.
                    order.payment_id = str(payment_id)
                    order.save(update_fields=['payment_id', 'updated_at'])

        if not order:
            logger.warning(f"Order not found for payment {payment_id}")
            return None

        # Pedido sem cobrança registrada (fluxo legado): não há StorePayment
        # para o _sync_with_order espelhar, então o método real é gravado aqui.
        if payment_method and (order.payment_method or '') in {'', 'other', 'link', 'card'}:
            order.payment_method = payment_method
            order.save(update_fields=['payment_method', 'updated_at'])

        return CheckoutService._apply_order_webhook_status(order, status)


    # Clique repetido no botão, não venda nova.
    JANELA_DO_CLIQUE_REPETIDO = timedelta(minutes=5)

    @staticmethod
    def _mesma_cobranca_avulsa(links, payload, description):
        """Sem pedido, mesmo valor não basta para ser a mesma cobrança.

        26/12: um link de R$ 100 de agosto seguia pendente, e qualquer link
        avulso novo de R$ 100 devolvia aquele, sem o nome e a descrição novos.
        Quem traz referência própria (carteira) só reusa a MESMA referência: ela
        diz de quem é o saldo.
        """
        referencia = str(payload.get('external_reference') or '').strip()
        if referencia:
            return links.filter(external_reference=referencia)

        links = links.filter(
            external_reference__startswith='splink:',
            payer_name=payload.get('payer_name') or 'Cliente',
            payer_email=(payload.get('payer_email') or '').strip(),
            created_at__gte=timezone.now() - CheckoutService.JANELA_DO_CLIQUE_REPETIDO,
        )
        if description:
            return links.filter(metadata__description=description)
        return links.filter(metadata__description__isnull=True)

    @staticmethod
    def _identificar_pagador_do_link(store_payment, pagador):
        """Link avulso sem nome aprende quem pagou (CE-2612260588, 26/12).

        Só preenche o que está vazio: o cartão pode ser de outra pessoa, e o que
        a loja digitou vale mais.
        """
        if not pagador or store_payment.order_id:
            return
        if not str(store_payment.external_reference).startswith('splink:'):
            return
        campos = []
        if pagador.get('nome') and store_payment.payer_name in ('', 'Cliente'):
            store_payment.payer_name = pagador['nome'][:255]
            campos.append('payer_name')
        if pagador.get('email') and not store_payment.payer_email:
            store_payment.payer_email = pagador['email'][:254]
            campos.append('payer_email')
        if campos:
            store_payment.save(update_fields=[*campos, 'updated_at'])

    @staticmethod
    def _uuid_de_pedido(referencia):
        """Devolve o UUID do pedido quando `referencia` é um — senão, None.

        O mesmo campo `external_reference` carrega três vocabulários:
        `splink:<hex>` (link de pagamento), `subpix:<uuid>:<AAAA-MM>` (fatura da
        assinatura) e o id cru do pedido (redirect de cartão). Só o terceiro
        aponta para um StoreOrder.
        """
        import uuid as _uuid

        if not referencia:
            return None
        texto = str(referencia)
        if ':' in texto:
            return None
        try:
            return _uuid.UUID(texto)
        except (ValueError, AttributeError, TypeError):
            return None

    @staticmethod
    def _venda_de_cobranca_avulsa(store_payment):
        """Cria o pedido de uma cobrança avulsa que foi paga.

        Nasce PAGO: nascer pendente faria o dono cobrar de novo quem já pagou.
        E carrega `metadata['origem']` porque, sem isso, vira um pedido fantasma
        que ninguém sabe explicar de onde veio.

        IDENTIDADE (15/ago). Marcar a origem no metadata não bastou: o dono
        abriu a página de pedidos e viu "um pedido que só tem o valor". O
        pedido nascia sem UMA linha de item, sem nome de cliente, com
        `source` caindo em 'web' e `delivery_method` no default 'delivery' —
        ou seja, a comanda imprimia "*** ENTREGA ***" para uma cobrança que
        não tem para onde ir, e o relatório por canal creditava o site.

        Aqui a cobrança é de valor arbitrário: não existe produto de catálogo
        para apontar. Mas existe o que foi cobrado — descrição, valor, uma
        unidade. É isso que vira a linha, com `product` NULO de propósito:
        inventar um item do cardápio sujaria estoque e ranking de vendas.
        """
        from apps.stores.models import StoreOrder, StoreOrderItem

        # A cobrança pode ser reprocessada (o Mercado Pago reentrega webhook);
        # sem esta guarda, cada reentrega criaria um pedido novo.
        store_payment.refresh_from_db()
        if store_payment.order_id:
            return store_payment.order

        descricao = str(
            (store_payment.metadata or {}).get('description') or ''
        ).strip() or 'Cobrança por link de pagamento'

        order = StoreOrder.objects.create(
            store=store_payment.store,
            total=store_payment.amount,
            subtotal=store_payment.amount,
            status=StoreOrder.OrderStatus.CONFIRMED,
            payment_status=StoreOrder.PaymentStatus.PAID,
            payment_method=store_payment.payment_method or 'other',
            paid_at=store_payment.paid_at or timezone.now(),
            # Sem nome, a linha da lista fica indistinguível de pedido corrompido.
            customer_name=store_payment.payer_name or 'Cliente do link',
            customer_email=store_payment.payer_email or '',
            # `source` é a coluna que o BI agrupa; `metadata['origem']` ninguém
            # agrupa. Enquanto os dois discordavam, a tela de canais mentia.
            source='payment_link',
            # 'digital': não há endereço nem retirada combinada — é dinheiro
            # que entrou por um link, e a comanda precisa dizer isso.
            delivery_method=StoreOrder.DeliveryMethod.DIGITAL,
            metadata={
                'origem': 'link_de_pagamento',
                'store_payment_id': str(store_payment.id),
            },
        )
        StoreOrderItem.objects.create(
            order=order,
            product=None,
            product_name=descricao,
            unit_price=store_payment.amount,
            quantity=1,
            subtotal=store_payment.amount,
        )
        store_payment.order = order
        store_payment.save(update_fields=['order', 'updated_at'])
        logger.info(
            '[checkout] cobrança avulsa %s virou o pedido %s',
            store_payment.id, order.order_number,
        )
        return order

    @staticmethod
    def _avisar_pagamento_a_menor(order):
        """Avisa a loja, ao vivo, que entrou dinheiro mas não o total."""
        from django.db import transaction as _tx

        from apps.stores.services import realtime_service

        pago = order.amount_paid
        falta = order.amount_due
        logger.warning(
            '[checkout] pagamento a menor no pedido %s: pago %s de %s, falta %s',
            order.order_number, pago, order.total, falta,
        )
        _tx.on_commit(lambda: realtime_service.broadcast_order_event(
            order, event_type='order.payment_partial',
            extra={'amount_paid': str(pago), 'amount_due': str(falta)},
        ))

    @staticmethod
    def _handle_storepayment_webhook(store_payment, status: str):
        """Atualiza UMA cobrança (StorePayment) e reconcilia o pedido.

        - approved: marca a cobrança completed; pedido só vira paid quando
          amount_paid >= total (parcial fica PROCESSING). Avulso (order=None)
          só marca a cobrança.
        - rejected/cancelled/refunded/pending/in_process: atualiza a cobrança;
          aplica a transição legada no pedido apenas quando NÃO há outra
          cobrança já completed (preserva o fluxo single-charge de produção).
        """
        from apps.stores.models import StorePayment

        _MAP = {
            'approved': StorePayment.PaymentStatus.COMPLETED,
            'pending': StorePayment.PaymentStatus.PENDING,
            'in_process': StorePayment.PaymentStatus.PROCESSING,
            'rejected': StorePayment.PaymentStatus.FAILED,
            'cancelled': StorePayment.PaymentStatus.CANCELLED,
            'refunded': StorePayment.PaymentStatus.REFUNDED,
        }
        target = _MAP.get(status)
        if target is None:
            return store_payment.order

        order = store_payment.order

        if status == 'approved':
            # Idempotência: cobrança já confirmada → não reprocessa.
            if store_payment.status == StorePayment.PaymentStatus.COMPLETED:
                return order
            store_payment.status = StorePayment.PaymentStatus.COMPLETED
            if not store_payment.paid_at:
                store_payment.paid_at = timezone.now()
            store_payment.save()  # _sync_with_order espelha pix/paid_at (se houver order)

            from apps.stores.services import pix_billing_service
            if pix_billing_service.eh_fatura_de_assinatura(store_payment.external_reference):
                pix_billing_service.apply_invoice_paid(store_payment)

            # Plano de saladas: ativa as saladas e as entregas do plano pago.
            # Mesma razão da carteira abaixo: antes da venda avulsa genérica.
            from apps.stores.services.plano_de_saladas import PlanoDeSaladas, e_de_plano
            if e_de_plano(store_payment.external_reference):
                return PlanoDeSaladas.aplicar_pagamento(store_payment)

            # Compra de saldo da carteira. Precisa vir ANTES da venda avulsa:
            # aquela cria um pedido genérico "Cobrança por link de pagamento",
            # e o cliente ficaria sem o saldo que acabou de pagar.
            from apps.stores.services.carteira_service import (
                CarteiraService, e_de_carteira,
            )
            if e_de_carteira(store_payment.external_reference):
                return CarteiraService.aplicar_pagamento(store_payment)

            # Sacola da casa (03/12): um PIX paga os pedidos de várias marcas.
            # Antes da venda avulsa, senão viraria um pedido "só com o valor".
            from apps.stores.services.sacola_da_casa import SacolaDaCasa, e_da_casa
            if e_da_casa(store_payment.external_reference):
                return SacolaDaCasa.aplicar_pagamento(store_payment)

            if order is None:
                # Cobrança avulsa PAGA vira venda.
                #
                # Antes o código parava aqui — o docstring dizia "avulso só marca
                # a cobrança" — e o dinheiro entrava sem virar pedido. Como
                # faturamento se conta por pedido, a venda simplesmente não
                # aparecia: em 14/ago eram 2 cobranças completed sem pedido,
                # R$ 249,01, dinheiro real invisível no relatório.
                #
                # Só no APPROVED: cobrança gerada e não paga é orçamento, e
                # contá-la inflaria o faturamento com dinheiro que nunca entrou
                # (havia 8 links pendentes que ninguém chegou a pagar).
                return CheckoutService._venda_de_cobranca_avulsa(store_payment)

            order.refresh_from_db()
            if order.amount_paid >= order.total:
                # Totalmente pago → confirma o pedido (email/pixel/etc).
                return CheckoutService._apply_order_webhook_status(order, 'approved')
            # Parcial: ainda falta receber — não marca pago.
            order.payment_status = StoreOrder.PaymentStatus.PROCESSING
            order.paid_at = None
            order.save(update_fields=['payment_status', 'paid_at', 'updated_at'])
            # A trava está certa; o defeito era ser MUDA. Leani (CE-2609038526)
            # pagou R$ 38,95 de R$ 43,28 e o pedido só parou — ninguém soube.
            CheckoutService._avisar_pagamento_a_menor(order)
            return order

        # Demais status: atualiza a cobrança.
        store_payment.status = target
        store_payment.save()

        if order is None:
            return None

        order.refresh_from_db()
        # Se já há outra cobrança confirmada, não derruba o pedido por causa de
        # uma cobrança extra rejeitada/estornada.
        if order.payments.filter(status=StorePayment.PaymentStatus.COMPLETED).exists():
            return order
        return CheckoutService._apply_order_webhook_status(order, status)

    @staticmethod
    def _apply_order_webhook_status(order: StoreOrder, status: str) -> StoreOrder:
        """Transições de status no PEDIDO a partir do status do gateway.

        Lógica legada (single-charge) preservada — usada tanto pelo fallback
        legado quanto pela reconciliação de StorePayment.
        """
        old_status = order.status
        # Estados em que o estoque já foi devolvido — evita restaurar 2x em webhooks repetidos.
        _STOCK_RESTORED_STATUSES = {
            StoreOrder.OrderStatus.CANCELLED,
            StoreOrder.OrderStatus.REFUNDED,
        }
        # Pedido que a loja já aceitou — cobrança recusada não o cancela.
        _ACEITOS_PELA_LOJA = {
            StoreOrder.OrderStatus.CONFIRMED,
            StoreOrder.OrderStatus.PREPARING,
            StoreOrder.OrderStatus.READY,
            StoreOrder.OrderStatus.OUT_FOR_DELIVERY,
            StoreOrder.OrderStatus.SHIPPED,
        }

        update_fields = ['updated_at']

        if status == 'approved':
            metadata = dict(order.metadata or {})
            if (
                order.status == StoreOrder.OrderStatus.CANCELLED
                and metadata.pop('cancelado_pelo_gateway', False)
            ):
                # O gateway cancelou por uma tentativa recusada e o dinheiro
                # entrou depois, no mesmo link (CE-2610029555, Carla, 02/10:
                # PIX pago 4 min após o cancelamento, venda relançada à mão).
                # Quem cancelou foi a cobrança, não a loja — a venda volta, e o
                # estoque devolvido no cancelamento sai de novo. O `pop` da
                # marca é a trava contra webhook `approved` repetido.
                CheckoutService._baixar_estoque_de_novo(order)
                order.status = StoreOrder.OrderStatus.PENDING
                order.cancelled_at = None
                order.metadata = metadata
                update_fields.extend(['cancelled_at', 'metadata'])
            order.payment_status = StoreOrder.PaymentStatus.PAID
            order.paid_at = timezone.now()
            if order.status in {
                StoreOrder.OrderStatus.PENDING,
                StoreOrder.OrderStatus.PROCESSING,
                StoreOrder.OrderStatus.PAID,
            }:
                order.status = StoreOrder.OrderStatus.CONFIRMED
                if not order.confirmed_at:
                    order.confirmed_at = timezone.now()
                update_fields.extend(['status', 'confirmed_at'])
            update_fields.extend(['payment_status', 'paid_at'])
            trigger_order_email_automation(order, 'payment_confirmed')

        elif status == 'pending':
            order.payment_status = StoreOrder.PaymentStatus.PENDING
            update_fields.append('payment_status')

        elif status == 'in_process':
            order.payment_status = StoreOrder.PaymentStatus.PROCESSING
            update_fields.append('payment_status')

        elif status in {'rejected', 'cancelled'}:
            # O gateway manda no que é dele — a cobrança. Ele NÃO manda numa
            # venda já paga por outro meio (maquininha, dinheiro, PIX na mão)
            # nem numa comida que já saiu para o cliente.
            #
            # Em 19/08 quatro cobranças órfãs do CE-2608190245 foram canceladas
            # no MP; o pedido estava entregue e pago na maquininha, e o webhook
            # `cancelled` rebaixou a venda inteira para cancelled/failed —
            # sumindo com ela da tela de quem estava trabalhando. A trava que
            # existia só cobria "há outra cobrança COMPLETED no gateway", e
            # pagamento fora do gateway não produz StorePayment nenhum.
            #
            # Estorno (`refunded`) segue passando: ali existe decisão do lojista
            # sobre dinheiro que entrou de verdade.
            if (
                order.payment_status == StoreOrder.PaymentStatus.PAID
                or order.status in {
                    StoreOrder.OrderStatus.DELIVERED,
                    StoreOrder.OrderStatus.COMPLETED,
                }
            ):
                logger.info(
                    "Webhook '%s' ignorado para %s: venda já %s (pagamento=%s). "
                    "Cobrança cancelada não derruba venda entregue/paga.",
                    status, order.order_number, order.status, order.payment_status,
                )
                return order

            if order.status in _ACEITOS_PELA_LOJA:
                # A loja já aceitou: a comida está sendo feita. Uma tentativa
                # recusada no link de pagamento não é o fim da venda — o
                # cliente tenta de novo, ou paga na entrega. Em 02/10 isso
                # cancelou o pedido da Carla em preparo, avisou "pedido
                # cancelado" no WhatsApp e a loja relançou em duplicidade.
                order.payment_status = StoreOrder.PaymentStatus.FAILED
                order.save(update_fields=['payment_status', 'updated_at'])
                logger.info(
                    "Webhook '%s' em %s (%s): só a cobrança falhou, pedido segue.",
                    status, order.order_number, order.status,
                )
                return order

            order.status = StoreOrder.OrderStatus.CANCELLED
            order.metadata = {**(order.metadata or {}), 'cancelado_pelo_gateway': True}
            update_fields.append('metadata')
            order.payment_status = StoreOrder.PaymentStatus.FAILED
            order.cancelled_at = timezone.now()
            update_fields.extend(['status', 'payment_status', 'cancelled_at'])
            # Só restaura estoque na PRIMEIRA transição para cancelado/estornado.
            # MP reenvia webhooks (cada um com id próprio, o dedup não pega), e
            # restaurar de novo infla o estoque -> overselling. Guard por old_status.
            if old_status not in _STOCK_RESTORED_STATUSES:
                CheckoutService._restore_stock(order)
                CheckoutService._release_coupon(order)
            trigger_order_email_automation(order, 'order_cancelled')

        elif status == 'refunded':
            order.status = StoreOrder.OrderStatus.REFUNDED
            order.payment_status = StoreOrder.PaymentStatus.REFUNDED
            order.cancelled_at = timezone.now()
            update_fields.extend(['status', 'payment_status', 'cancelled_at'])
            if old_status not in _STOCK_RESTORED_STATUSES:
                CheckoutService._restore_stock(order)

        else:
            return order

        order.save(update_fields=list(dict.fromkeys(update_fields)))

        if status == 'approved':
            try:
                from apps.stores.services.loyalty_service import LoyaltyService
                LoyaltyService.credit_order(order)
            except Exception:
                logger.warning('Falha ao creditar fidelidade do pedido %s', order.id, exc_info=True)

            from apps.stores.services.cashback_service import CashbackService
            CashbackService.credit_order(order)

            try:
                from apps.stores.services.meta_pixel_service import send_purchase_event
                send_purchase_event(order)
            except Exception as exc:
                logger.warning(f"Meta Pixel CAPI failed for {order.order_number}: {exc}")

        logger.info(f"Order {order.order_number} status updated: {old_status} -> {order.status} | payment={order.payment_status}")
        
        return order
    
    @staticmethod
    def _restore_stock(order: StoreOrder):
        """Devolve o estoque que a venda baixou — a ÚNICA devolução.

        Espelho exato da baixa em `_create_order_atomic`: variante, ou produto
        com `sold_count`, e combo. Webhook, botão de cancelar e dropdown de
        status chamam esta; antes `cancel_order` tinha a própria cópia, que
        ignorava variante e `sold_count`, e esta ignorava combo.
        Quem chama garante que é a primeira transição para cancelado.
        """
        from django.db.models.functions import Greatest
        from apps.stores.models import StoreCombo, StoreProductVariant
        for item in order.items.select_related('product', 'variant'):
            if item.product and item.product.track_stock:
                if item.variant:
                    StoreProductVariant.objects.filter(id=item.variant.id).update(
                        stock_quantity=F('stock_quantity') + item.quantity
                    )
                else:
                    # Piso zero: `sold_count` é PositiveIntegerField e produto
                    # com contador zerado (cadastro antigo) estourava a check
                    # constraint — erro 500 ao cancelar.
                    StoreProduct.objects.filter(id=item.product.id).update(
                        stock_quantity=F('stock_quantity') + item.quantity,
                        sold_count=Greatest(F('sold_count') - item.quantity, 0)
                    )
                    from apps.stores.services.pausa_por_estoque import retomar_se_repos
                    retomar_se_repos([item.product.id])
        for combo_item in order.combo_items.select_related('combo'):
            if combo_item.combo_id and combo_item.combo.track_stock:
                StoreCombo.objects.filter(id=combo_item.combo_id).update(
                    stock_quantity=F('stock_quantity') + combo_item.quantity
                )
            estoque_das_escolhas.devolver(combo_item)

    @staticmethod
    def _baixar_estoque_de_novo(order: StoreOrder):
        """Inverso exato de `_restore_stock`, para a venda que volta à vida."""
        from apps.stores.models import StoreCombo, StoreProductVariant
        for item in order.items.select_related('product', 'variant'):
            if item.product and item.product.track_stock:
                if item.variant:
                    StoreProductVariant.objects.filter(id=item.variant.id).update(
                        stock_quantity=F('stock_quantity') - item.quantity
                    )
                else:
                    StoreProduct.objects.filter(id=item.product.id).update(
                        stock_quantity=F('stock_quantity') - item.quantity,
                        sold_count=F('sold_count') + item.quantity,
                    )
                    from apps.stores.services.pausa_por_estoque import pausar_se_zerou
                    pausar_se_zerou([item.product.id])
        for combo_item in order.combo_items.select_related('combo'):
            if combo_item.combo_id and combo_item.combo.track_stock:
                StoreCombo.objects.filter(id=combo_item.combo_id).update(
                    stock_quantity=F('stock_quantity') - combo_item.quantity
                )
            estoque_das_escolhas.baixar_de_novo(combo_item)

    @staticmethod
    def _release_coupon(order: StoreOrder):
        """Devolve a vaga do cupom quando o pedido morre (falhou/cancelado).

        A reserva é feita no checkout, antes do pagamento (ver
        `_create_order_atomic`). Sem esta devolução, cada tentativa frustrada
        consome uma unidade do `usage_limit` para sempre.

        Idempotente via `metadata['coupon_released']`: o Mercado Pago reenvia
        webhooks, e um segundo release devolveria uma vaga que não existe.
        """
        metadata = dict(order.metadata or {})
        if not order.coupon_code or (order.discount <= 0 and not metadata.get('frete_pelo_cupom')):
            return
        if metadata.get('coupon_released'):
            return

        coupon = StoreCoupon.objects.filter(
            store=order.store, code__iexact=order.coupon_code
        ).first()
        if not coupon:
            return

        coupon.decrement_usage()
        metadata['coupon_released'] = True
        order.metadata = metadata
        order.save(update_fields=['metadata', 'updated_at'])


# Singleton instance
checkout_service = CheckoutService()
