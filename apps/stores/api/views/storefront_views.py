"""
Storefront API views for public store access.

These views handle cart, checkout, catalog, and wishlist functionality
for the public-facing storefront.
"""
import logging
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import urlparse
from django.conf import settings
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from rest_framework import viewsets, status, permissions
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

# Sem imports de app no topo deste módulo: `carteira_service` só puxa
# `checkout_service` dentro das funções, então não há ciclo.
from apps.stores.services.carteira_service import telefone_comprovado
from apps.core.permissions import user_can_access_store


class PublicReadThrottle(AnonRateThrottle):
    """300/min for read-only public catalog — storefront browsing is high-frequency."""
    scope = 'public_read'

class PublicWriteThrottle(AnonRateThrottle):
    """60/min for cart mutations — protects against cart-spam, allows normal use."""
    scope = 'public_write'

class FreteThrottle(AnonRateThrottle):
    """60/min por IP só para cotação de frete — não divide balde com o carrinho."""
    scope = 'frete'

class CheckoutThrottle(AnonRateThrottle):
    """20/min per IP — protects against bot ordering while allowing legitimate retries."""
    scope = 'checkout'


def _parse_scheduling(data):
    """Retorna (scheduled_date|None, scheduled_time:str) de forma defensiva.
    Nunca levanta — agendamento malformado vira (None, '')."""
    raw_date = (data.get('scheduled_date') or '').strip()
    slot = (data.get('scheduled_time_slot') or '').strip()[:50]
    parsed_date = None
    if raw_date:
        try:
            d = datetime.strptime(raw_date, '%Y-%m-%d').date()
            if d >= timezone.localdate():   # hoje é válido; passado é ignorado
                parsed_date = d
        except (ValueError, TypeError):
            parsed_date = None
    if parsed_date is None:
        slot = ''   # sem data válida, não faz sentido manter o slot
    return parsed_date, slot
from django.shortcuts import get_object_or_404
from django.db.models import Prefetch
from django.db import transaction

from apps.core.models import UserProfile
from apps.core.services.customer_identity import CustomerIdentityService
from apps.stores.models import (
    Store, StoreProduct, StoreCategory, StoreCart, StoreCartItem, StoreCartComboItem,
    StoreCombo, StoreProductType, StoreCoupon, StoreDeliveryZone,
    StoreCustomer, StorePaymentGateway,
    StoreWishlist, StoreCustomerAddress, StoreOrder,
)
from apps.users.models import UserAddress
from apps.stores.services import cart_service, checkout_service
from apps.stores import billing as billing_service
from apps.stores.services.delivery_quote_service import DeliveryQuoteService, delivery_quote_service
from apps.stores.services.geo import geo_service
from apps.stores.services.realtime_service import broadcast_order_event
from apps.stores.services.desconto_retirada import promocao_para_vitrine as _promo_retirada
from apps.stores.services.entrega_programada import para_vitrine as entrega_programada_para_vitrine
from apps.stores.services.frete_promocional import (
    aplicar_frete_gratis,
    promocao_para_vitrine,
    subtotal_ou_none,
)
from ..serializers import (
    StoreSerializer, StoreCategorySerializer, StoreProductVitrineSerializer,
    StoreCartSerializer, StoreCartItemSerializer, StoreComboSerializer,
    CatalogProductTypeSerializer, StoreWishlistSerializer, WishlistAddRemoveSerializer,
    CheckoutSerializer
)

logger = logging.getLogger(__name__)

_STORE_CACHE_TTL = 60  # seconds — store config changes are rare
_CATALOG_CACHE_TTL = 300  # 5 min — catalog changes are infrequent


def get_active_store(slug: str):
    """
    Return the active Store for *slug*, with a 60-second cache per slug.

    Uses Django's cache framework (Redis in production, LocMem in dev).
    Cache is invalidated automatically by TTL; explicit invalidation happens
    in store save signals if implemented.
    """
    from django.core.cache import cache
    from django.http import Http404

    cache_key = f'store:slug:{slug}'
    store = cache.get(cache_key)
    if store is None:
        store = Store.objects.filter(slug=slug, status='active').select_related('owner').first()
        if store is None:
            raise Http404(f"Store '{slug}' not found or not active")
        cache.set(cache_key, store, _STORE_CACHE_TTL)
    return store


def get_request_cart_key(request):
    """Resolve a stable cart key for anonymous storefront requests."""
    header_cart_key = (
        request.headers.get('X-Cart-Key')
        or request.META.get('HTTP_X_CART_KEY')
        or ''
    ).strip()
    if header_cart_key:
        return header_cart_key[:255]

    query_cart_key = (request.query_params.get('cart_key') or '').strip()
    if query_cart_key:
        return query_cart_key[:255]

    try:
        payload_cart_key = (request.data.get('cart_key') or '').strip()
    except Exception:
        payload_cart_key = ''

    if payload_cart_key:
        return payload_cart_key[:255]

    session_id = request.session.session_key
    if not session_id:
        request.session.create()
        session_id = request.session.session_key

    return session_id


def carrinho_da_requisicao(request, store):
    """O carrinho ativo deste visitante, SEM criar.

    `CartService.get_or_create_cart` cria carrinho; cotar frete ou conferir
    cupom não pode gravar uma linha por visitante que só abriu a sacola.
    """
    from apps.stores.models import StoreCart

    carrinhos = StoreCart.objects.filter(store=store, is_active=True)
    if request.user.is_authenticated:
        return carrinhos.filter(user=request.user).first()
    chave = get_request_cart_key(request)
    return carrinhos.filter(session_key=chave, user__isnull=True).first() if chave else None


def get_request_origin_base(request):
    """Resolve the originating storefront base URL from request headers."""
    for header_name in ('Origin', 'Referer'):
        raw_value = (request.headers.get(header_name) or '').strip()
        if not raw_value:
            continue

        parsed = urlparse(raw_value)
        if parsed.scheme and parsed.netloc:
            return f'{parsed.scheme}://{parsed.netloc}'

    return ''


def build_store_payment_config(store, aplicar_desligadas=True):
    """Return the safe public payment configuration for the mobile storefront.

    `aplicar_desligadas=False` devolve o que a loja PODE oferecer (gateway
    conectado), antes do interruptor do lojista — é o que o painel lista.
    """
    mercadopago_gateway = (
        StorePaymentGateway.objects.filter(
            store=store,
            gateway_type=StorePaymentGateway.GatewayType.MERCADOPAGO,
            is_enabled=True,
        )
        .order_by('-is_default', 'name')
        .first()
    )
    credentials = checkout_service.get_payment_credentials(store)

    public_key = ''
    if mercadopago_gateway and mercadopago_gateway.public_key:
        public_key = mercadopago_gateway.public_key
    elif isinstance(store.metadata, dict):
        public_key = str(store.metadata.get('mercadopago_public_key') or '').strip()

    if not public_key and getattr(settings, 'MERCADO_PAGO_PUBLIC_KEY', ''):
        public_key = getattr(settings, 'MERCADO_PAGO_PUBLIC_KEY', '')

    enabled_methods = []
    if credentials:
        enabled_methods.append('pix')
    if credentials and public_key:
        enabled_methods.append('credit_card')
    if (store.metadata or {}).get('cash_enabled', True):
        # "Pagar na entrega" = dinheiro OU maquininha. A maquininha é anunciada
        # à parte para o cardápio só oferecer quando o backend já a entende.
        enabled_methods.extend(['cash', 'card_on_delivery'])

    # Voucher (VR/VA). Só entra quando existe gateway habilitado COM chave
    # pública e COM ao menos uma bandeira — anunciar sem os três seria oferecer
    # um caminho que morre no clique.
    from apps.stores.services.voucher import registry as voucher_registry

    from apps.stores.services import pagarme_orders
    from apps.stores.services.voucher import bandeiras as catalogo

    # Um bloco por trilho: o cardápio tokeniza o cartão de um jeito no
    # Pagar.me e de outro na Cielo, então precisa saber qual bandeira é de quem.
    from apps.stores.services import cielo_ecommerce
    from apps.stores.services.voucher import logos as catalogo_logos

    por_tipo = {
        gateway.gateway_type: (gateway, marcas)
        for gateway, marcas in reversed(voucher_registry.bandeiras_por_gateway(store))
    }
    voucher_gateway, valores = por_tipo.get(
        StorePaymentGateway.GatewayType.PAGARME.value, (None, []))
    # Rotulo E logo vem do catalogo, aqui. O cardapio recebe pronto e nao
    # repete nada — nem o nome da bandeira, nem o endereco da imagem.
    marcas = catalogo_logos.marcas_da_loja(valores)
    voucher_public_key = (voucher_gateway.public_key if voucher_gateway else '') or ''
    if not voucher_public_key:
        marcas = []

    cielo_gateway, valores_cielo = por_tipo.get(
        StorePaymentGateway.GatewayType.CIELO.value, (None, []))
    # Sem a credencial do Silent Order Post não há como abrir o formulário do
    # cartão: anunciar Alelo seria oferecer um caminho que morre no clique.
    if cielo_gateway is not None and not cielo_ecommerce.sop_configurado(cielo_gateway):
        valores_cielo = []
    marcas_cielo = catalogo_logos.marcas_da_loja(valores_cielo)

    if marcas or marcas_cielo:
        enabled_methods.append('voucher')

    # Bandeiras SEM integracao: nao dependem de gateway nem de chave, porque o
    # dinheiro nao passa por API nenhuma — o pedido nasce pendente e a loja
    # manda o link pelo WhatsApp. Basta a loja ter marcado a bandeira e ter um
    # WhatsApp para o cliente falar.
    from apps.stores.services.acrescimo_do_vale import percentual_do_vale

    manuais = voucher_registry.bandeiras_manuais_da_loja(store)
    whatsapp_da_loja = (getattr(store, 'whatsapp_number', '') or '').strip()
    marcas_manuais = catalogo_logos.marcas_manuais_da_loja(manuais)
    if marcas_manuais and whatsapp_da_loja:
        enabled_methods.append('voucher_link')

    # Cartão de crédito pela Pagar.me — só o APP usa (tokeniza com a chave
    # pública). NÃO entra em enabled_methods: o cardápio web cobra cartão pelo
    # Mercado Pago e ofereceria um cartão que morre no clique.
    from apps.stores.services import cartao_pagarme
    cartao = cartao_pagarme.config_publica(store)

    if aplicar_desligadas:
        from apps.stores.formas_de_pagamento import forma_desligada
        enabled_methods = [m for m in enabled_methods if not forma_desligada(store, m)]

    return {
        'enabled_methods': enabled_methods,
        'cartao': cartao,
        'mercado_pago': {
            'public_key': public_key,
            'is_sandbox': bool(
                (mercadopago_gateway.is_sandbox if mercadopago_gateway else False)
                or (credentials or {}).get('sandbox', False)
            ),
            'native_card_supported': bool(public_key),
        },
        'pagarme': {
            'public_key': voucher_public_key,
            'is_sandbox': bool(voucher_gateway.is_sandbox) if voucher_gateway else True,
            'brands': marcas,
            # URL da API do Pagar.me servida pelo backend: o navegador nao deve
            # carregar endereco de gateway fixo no bundle.
            'tokens_url': pagarme_orders.TOKENS_URL,
        },
        # Alelo. O cartão vai do navegador direto para a Cielo (Silent Order
        # Post); o token de sessão sai de `voucher/cielo/sop-token/`.
        'cielo': {
            'brands': marcas_cielo,
            'is_sandbox': bool(cielo_gateway.is_sandbox) if cielo_gateway else True,
            'script_url': cielo_ecommerce.SOP_SCRIPT_URL,
        },
        'vale_por_link': {
            'brands': marcas_manuais,
            'whatsapp': whatsapp_da_loja,
        },
        # Acréscimo por pagar com vale, em %. Sai na config pública porque a
        # tela precisa mostrar a linha no instante em que o cliente marca o
        # vale — acréscimo que aparece só no total é surpresa em tela de
        # pagamento, e a lei que permite preço por meio de pagamento
        # (13.455/2017) exige justamente que ele seja informado antes.
        'voucher_fee_percent': float(percentual_do_vale(store)),
    }


def build_store_customer_profile(store, user):
    """Build a merged customer profile payload for the storefront app."""
    profile, _ = UserProfile.objects.get_or_create(user=user)
    store_customer, _ = StoreCustomer.objects.get_or_create(store=store, user=user)

    addr_records = list(store_customer.address_list.values(
        'id', 'label', 'street', 'number', 'complement', 'neighborhood',
        'city', 'state', 'zip_code', 'reference', 'formatted', 'is_default',
    ))
    for addr in addr_records:
        label = addr.get('label') or ''
        addr['tag'] = label
        addr['name'] = label
        addr['address'] = addr.get('formatted') or addr.get('street') or ''
    default_address = next((a for a in addr_records if a['is_default']), addr_records[0] if addr_records else None)
    default_index = 0

    def _looks_placeholder(value: str) -> bool:
        value = (value or '').strip().lower()
        return (
            not value
            or value.startswith('cliente_')
            or value == 'desconhecido'
            or value.endswith('@pastita.local')
        )

    full_name = f"{user.first_name} {user.last_name}".strip()
    if _looks_placeholder(full_name):
        from apps.core.services.customer_identity import CustomerIdentityService
        from apps.conversations.models import Conversation
        from apps.users.models import UnifiedUser

        phones = set(CustomerIdentityService.phone_candidates(profile.phone or ''))
        conversation_name = (
            Conversation.objects
            .filter(phone_number__in=phones)
            .exclude(contact_name='')
            .order_by('-last_message_at', '-created_at')
            .values_list('contact_name', flat=True)
            .first()
        )
        unified_name = (
            UnifiedUser.objects
            .filter(phone_number__in=phones)
            .exclude(name__iexact='desconhecido')
            .values_list('name', flat=True)
            .first()
        )
        full_name = next(
            (candidate for candidate in [conversation_name, unified_name, user.username, user.email] if not _looks_placeholder(candidate)),
            ''
        )

    return {
        'user': {
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'first_name': user.first_name,
            'last_name': user.last_name,
        },
        'contact': {
            'name': full_name,
            'email': user.email,
            'phone': profile.phone,
            'cpf': profile.cpf,
        },
        'profile': {
            'address': profile.address,
            'city': profile.city,
            'state': profile.state,
            'zip_code': profile.zip_code,
        },
        'addresses': addr_records,
        'default_address_index': default_index,
        'default_address': default_address,
        'stats': {
            'total_orders': store_customer.total_orders,
            'total_spent': float(store_customer.total_spent or 0),
            'last_order_at': store_customer.last_order_at.isoformat() if store_customer.last_order_at else None,
        },
        'loyalty': checkout_service.get_loyalty_status(store, user),
        'preferences': {
            'accepts_marketing': store_customer.accepts_marketing,
        },
    }


#: Chaves do `metadata` que a vitrine lê (medido no cardapidex-web em 03/10).
#: O resto do metadata é do painel: token da Focus NFe, CNPJ, fatos do bot,
#: layouts de etiqueta (88 KB na Cê), carteira, frete por km…
METADATA_PUBLICO = (
    'cover_image_url', 'city', 'state', 'phone', 'whatsapp',
    'whatsapp_default_message', 'opening_hours', 'business_hours_label',
    'catalog_pitch', 'serves_cuisine', 'alternate_names', 'alternateName',
)


def loja_para_o_publico(dados: dict, campos) -> dict:
    """Recorte do StoreSerializer que qualquer visitante pode ver."""
    publico = {campo: dados[campo] for campo in campos if campo in dados}
    metadata = dados.get('metadata') or {}
    publico['metadata'] = {k: metadata[k] for k in METADATA_PUBLICO if k in metadata}
    return publico


def _loja_publica(store, dados=None):
    """A loja como a vitrine vê: lista de permitidos + frete coerente.

    "Entregas a partir de" = a base que a cotação cobra (`taxa_base`), não a
    coluna `default_delivery_fee` — a Cê mostrava R$ 8 com R$ 7 até 3 km no
    painel (23/11). Usado pela loja pública E pelo catálogo (o SSR do cardápio).
    """
    publico = loja_para_o_publico(
        dados if dados is not None else StoreSerializer(store).data,
        StorePublicView.CAMPOS_PUBLICOS,
    )
    publico['default_delivery_fee'] = str(DeliveryQuoteService.taxa_base(store))
    return publico


class StorePublicView(APIView):
    """Public store information endpoint."""
    permission_classes = [permissions.AllowAny]
    throttle_classes = [PublicReadThrottle]

    # O que o mundo vê da loja. O `StoreSerializer` é o do painel e carrega
    # `metadata` inteiro — em 02/10 isso expunha `metadata.fiscal.focus_token`
    # (emite e cancela nota em nome da loja), CNPJ, IE, plano e dono para
    # qualquer um. Lista de PERMITIDOS: campo novo no serializer do painel não
    # vaza sozinho.
    CAMPOS_PUBLICOS = (
        'id', 'name', 'slug', 'description', 'tagline', 'store_type', 'template',
        'status', 'is_active', 'is_open', 'logo', 'logo_url', 'banner', 'banner_url',
        'banners', 'primary_color', 'secondary_color', 'address', 'city', 'state',
        'zip_code', 'country', 'latitude', 'longitude', 'phone', 'whatsapp_number',
        'custom_domain', 'operating_hours', 'delivery_enabled', 'pickup_enabled',
        'min_order_value', 'default_delivery_fee', 'free_delivery_threshold',
        'default_prep_minutes', 'currency', 'timezone', 'avg_rating',
        'reviews_count', 'products_count', 'created_at', 'updated_at',
    )

    def get(self, request, store_slug):
        """Get public store information."""
        store = get_active_store(store_slug)
        dados = StoreSerializer(store).data
        # O painel chama esta mesma rota logado e precisa do cadastro completo.
        if request.user.is_authenticated and user_can_access_store(request.user, store):
            return Response(dados)
        return Response(_loja_publica(store, dados))


class StoreCatalogView(APIView):
    """Public catalog endpoint for a store."""
    permission_classes = [permissions.AllowAny]
    throttle_classes = [PublicReadThrottle]

    def get(self, request, store_slug):
        """Get store catalog with categories, products, and combos."""
        from django.core.cache import cache

        store = get_active_store(store_slug)
        cache_key = f'catalog:{store_slug}'
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        # Single query for all active products — evaluated once, grouped in Python
        from django.db.models import Avg, Count, Q

        from apps.stores.services.regras_de_venda import filtro_no_prazo

        _public_reviews = Q(review_items__review__is_public=True)
        all_products = list(
            StoreProduct.objects.filter(store=store, status='active')
            # "Disponível até": vencido sai do cardápio sozinho (cache de 5 min).
            .filter(filtro_no_prazo(timezone.localtime()))
            .select_related('category', 'product_type')
            .prefetch_related('variants')
            .annotate(
                anno_rating_avg=Avg('review_items__rating', filter=_public_reviews),
                anno_rating_count=Count('review_items', filter=_public_reviews),
            )
            .order_by('sort_order', 'name')
        )

        categories = list(
            StoreCategory.objects.filter(store=store, is_active=True)
            .order_by('sort_order', 'name')
        )

        # Group products by category_id in Python — no extra DB hits per category
        from collections import defaultdict
        products_by_cat_id = defaultdict(list)
        for p in all_products:
            products_by_cat_id[p.category_id].append(p)

        products_by_category = []
        for category in categories:
            cat_products = products_by_cat_id.get(category.id, [])
            if cat_products:
                products_by_category.append({
                    'category': StoreCategorySerializer(category).data,
                    'products': StoreProductVitrineSerializer(cat_products, many=True).data,
                })

        featured_products = [p for p in all_products if p.featured]

        combos = StoreCombo.objects.filter(store=store, is_active=True) \
            .prefetch_related(
                'groups__product',
                'groups__variant_limits__variant__product',
                'groups__product_options__product',
                'groups__product_options__product__category',
            ) \
            .order_by('sort_order', 'name')
        combos_destaque = [c for c in combos if c.featured]

        product_types = list(
            StoreProductType.objects.filter(store=store, is_active=True)
            .order_by('sort_order', 'name')
        )

        payload = {
            # Sempre o recorte público: esta resposta é a mesma para todos e
            # entregava o metadata inteiro, com o token fiscal (03/10).
            'store': _loja_publica(store),
            'categories': StoreCategorySerializer(categories, many=True).data,
            'products': StoreProductVitrineSerializer(all_products, many=True).data,
            'featured_products': StoreProductVitrineSerializer(featured_products, many=True).data,
            'combos': StoreComboSerializer(combos, many=True, context={'vitrine': True}).data,
            'combos_destaque': StoreComboSerializer(combos_destaque, many=True, context={'vitrine': True}).data,
            'product_types': CatalogProductTypeSerializer(product_types, many=True).data,
            'products_by_category': products_by_category,
        }
        # Depois do recorte público: é dado montado aqui, não campo do serializer.
        from apps.stores.services.outras_marcas import outras_marcas
        payload['store']['outras_marcas'] = outras_marcas(store)
        cache.set(cache_key, payload, _CATALOG_CACHE_TTL)
        return Response(payload)


def _loyalty_program_payload(store):
    from apps.stores.services.loyalty_service import LoyaltyService

    meta = store.metadata or {}
    item_label, item_label_plural = LoyaltyService.item_labels(store)
    qualifying_categories = [str(c) for c in (meta.get('loyalty_qualifying_categories') or [])]
    return {
        'enabled': bool(meta.get('loyalty_enabled', True)),
        'threshold': max(1, int(meta.get('loyalty_salads_required', 10) or 10)),
        'item_label': item_label,
        'item_label_plural': item_label_plural,
        'qualifying_categories': qualifying_categories,
    }


def _cashback_program_payload(store):
    """Config do cashback para o cardápio.

    Espelha _loyalty_program_payload de propósito: o storefront decide qual
    card mostrar comparando os dois `enabled`, e ter formatos diferentes
    obrigaria a tela a saber a regra de cada um.

    `enabled` aqui NÃO tem default True (o da fidelidade tem, por herança):
    programa novo começa desligado, senão toda loja do sistema estrearia
    prometendo dinheiro de volta sem o dono ter escolhido isso.
    """
    from apps.stores.services.cashback_service import CashbackService

    return {
        'enabled': CashbackService.is_enabled(store),
        'percent': float(CashbackService.percent(store)),
        'referral_percent': float(CashbackService.referral_percent(store)),
        'expiry_days': CashbackService.expiry_days(store),
    }


def _featured_coupon_payload(store):
    from apps.stores import billing
    from apps.stores.models import StoreCoupon
    if not billing.plan_allows(store, 'coupon_banner'):
        return None
    coupon = (StoreCoupon.objects
              .filter(store=store, is_active=True, is_featured=True)
              .order_by('-created_at').first())
    if not coupon:
        return None
    ok, _reason = coupon.is_valid()
    if not ok:
        return None
    return {
        'code': coupon.code,
        'description': coupon.description,
        'discount_type': coupon.discount_type,
        'discount_value': str(coupon.discount_value),
        'first_order_only': coupon.first_order_only,
    }


class TemplateCatalogView(APIView):
    """Catálogo dos templates de cardápio — a fonte para o painel.

    A lista vivia escrita à mão no painel (`StorefrontPage.tsx`), com um
    comentário dizendo "espelha o backend". Espelho é o problema: quando o
    `banquete` entrou no storefront, o painel não soube — o template existia na
    tela pública, era invisível para o dono, e só dava para ligar por script.

    Quem sabe quais templates existem é quem VALIDA: `Store.StoreTemplate`.
    Derivar daí significa que adicionar um template é uma linha no model mais
    os arquivos do storefront; o painel se atualiza sozinho.

    O texto mora aqui e não no model porque é copy de produto — diz PARA QUEM o
    template serve, que é o que faz o dono decidir. `label` cai no rótulo do
    próprio choice quando ninguém escreveu nada, então um template novo nunca
    aparece sem nome.
    """

    permission_classes = [permissions.AllowAny]
    throttle_classes = [PublicReadThrottle]

    # slug → como o template se vende. Sem entrada aqui, o template ainda
    # aparece (com o label do choice) — some da lista NUNCA.
    APRESENTACAO = {
        'fresh': ('🥗', 'Claro, leve e visual. Ideal para saladas, bowls e comida saudável.'),
        'bold': ('🍔', 'Promocional, forte e direto. Ideal para salgadinhos, pizza, burger e pastel.'),
        'classic': ('🍱', 'Tradicional e editorial. Ideal para restaurantes, marmitas e cardápios clássicos.'),
        'minimal': ('⚡', 'Compacto e rápido. Ideal para cardápio estilo app de delivery.'),
        'dark': ('🌙', 'Escuro e contrastado. Ideal para marcas noturnas, adegas e lanches premium.'),
        'elegant': ('🍰', 'Cards horizontais e tipografia serifada. Ideal para confeitarias, doces e bolos.'),
        'banquete': ('🕯️', 'Carta impressa, sem depender de fotos. Ideal para banqueterias, buffets e encomendas por peso.'),
    }

    def get(self, request):
        from apps.stores.models import Store

        resultados = []
        for slug, rotulo in Store.StoreTemplate.choices:
            preview, descricao = self.APRESENTACAO.get(
                slug,
                ('🍽️', f'Ideal para lojas que preferem o visual {rotulo}.'),
            )
            resultados.append({
                'id': slug,
                'label': rotulo,
                'description': descricao,
                'preview': preview,
            })

        return Response({'count': len(resultados), 'results': resultados})


class StoreAppConfigView(APIView):
    """Public bootstrap config for the native storefront app."""

    permission_classes = [permissions.AllowAny]
    throttle_classes = [PublicReadThrottle]

    def get(self, request, store_slug):
        store = get_active_store(store_slug)
        whatsapp_account = store.get_whatsapp_account()
        payment_config = build_store_payment_config(store)
        metadata = store.metadata or {}

        from apps.stores.services.informativos import no_ar_para_a_vitrine
        from apps.stores.services.exibicao_do_cardapio import ler as exibicao_do_cardapio
        from apps.stores.services.prazo_de_entrega import para_vitrine as prazo_para_vitrine
        from apps.stores.services import ocasiao as ocasiao_service
        from apps.stores.api.views.roleta_views import roleta_da_vitrine
        pergunta_ocasiao = ocasiao_service.pergunta_ligada(store)
        return Response({
            # Como o produto aparece (limite da descrição, foto, estoque...).
            'exibicao': exibicao_do_cardapio(store),
            # Avisos da loja no ar agora (só título e texto).
            'informativos': no_ar_para_a_vitrine(store),
            'auth': {
                'whatsapp_otp_enabled': bool(whatsapp_account),
                'whatsapp_account_id': str(whatsapp_account.id) if whatsapp_account else '',
            },
            'loyalty_program': _loyalty_program_payload(store),
            'cashback_program': _cashback_program_payload(store),
            'featured_coupon': _featured_coupon_payload(store),
            # Roleta de descontos (11/12): sem pesos — quem sorteia é o servidor.
            'roleta': roleta_da_vitrine(store),
            'payment': payment_config,
            # Pergunta "qual a ocasião?" no checkout (loja de encomenda).
            'ocasiao': {
                'perguntar': pergunta_ocasiao,
                'opcoes': ocasiao_service.opcoes() if pergunta_ocasiao else [],
            },
            'delivery': {
                'city': store.city or '',
                'state': store.state or '',
                'delivery_enabled': bool(store.delivery_enabled),
                'pickup_enabled': bool(store.pickup_enabled),
                'store_coords': {
                    'lat': float(store.latitude) if store.latitude is not None else None,
                    'lng': float(store.longitude) if store.longitude is not None else None,
                },
                # Mesma base da cotação (metadata.delivery_base_fee), não a coluna antiga.
                'default_delivery_fee': float(DeliveryQuoteService.taxa_base(store)),
                'min_order_value': float(store.min_order_value or 0),
                'free_delivery_threshold': float(store.free_delivery_threshold or 0) if store.free_delivery_threshold else None,
                'max_distance_km': float(metadata.get('max_delivery_distance_km', 20)),
                'max_time_minutes': float(metadata.get('max_delivery_time_minutes', 45)),
                # Promoção de frete grátis por DISTÂNCIA DE ROTA. Vai como
                # bloco próprio em vez de reaproveitar `free_delivery_threshold`,
                # que é só valor e não conhece distância: a vitrine precisa
                # dizer "até 3 km", senão promete frete grátis para quem mora
                # longe.
                'frete_gratis': promocao_para_vitrine(store),
                # Entrega programada (até 17h da véspera, rota agrupada — 08/12):
                # o cardápio anuncia o corte e os bairros distantes atendidos.
                'entrega_programada': entrega_programada_para_vitrine(store),
                # Retirada com X% no total (ex.: Black 26/11). Nulo = sem promoção.
                'desconto_retirada': _promo_retirada(store),
                # A promessa da loja ("30–45 min"). Nulo = não mostra prazo.
                'prazo_de_entrega': prazo_para_vitrine(store),
            },
            'branding': {
                'primary_color': store.primary_color or '',
                'secondary_color': store.secondary_color or '',
                'logo_url': store.get_logo_url(),
                'banner_url': store.get_banner_url(),
            },
        })


class CieloSopTokenView(APIView):
    """Sessão do formulário seguro do cartão Alelo (Silent Order Post).

    O cardápio pede um token aqui, entrega ao script da Cielo e o cartão vai do
    navegador DIRETO para a Cielo. O número nunca encosta neste servidor — é o
    que mantém o Cardapidex fora do escopo PCI. O token vale para um cartão só.
    """

    permission_classes = [permissions.AllowAny]
    throttle_classes = [CheckoutThrottle]

    def post(self, request, store_slug):
        from apps.stores.services import cielo_ecommerce
        from apps.stores.services.voucher import registry as voucher_registry

        store = get_active_store(store_slug)
        gateway = next(
            (g for g, _marcas in voucher_registry.bandeiras_por_gateway(store)
             if g.gateway_type == StorePaymentGateway.GatewayType.CIELO.value),
            None,
        )
        if gateway is None:
            return Response(
                {'detail': 'Esta loja não aceita Alelo pelo site.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            token = cielo_ecommerce.token_do_sop(gateway)
        except cielo_ecommerce.SopIndisponivel as erro:
            logger.error('[cielo] SOP indisponível para a loja %s: %s', store.slug, erro)
            return Response(
                {'detail': 'Não foi possível abrir o pagamento com Alelo agora. '
                           'Tente de novo ou pague no PIX.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        resposta = Response({
            'access_token': token,
            'environment': 'sandbox' if gateway.is_sandbox else 'production',
            'script_url': cielo_ecommerce.SOP_SCRIPT_URL,
            'provider': cielo_ecommerce.SOP_PROVIDER,
        })
        # Token de uso único: nenhum cache (nem o do Cloudflare) pode guardá-lo.
        resposta['Cache-Control'] = 'no-store'
        return resposta


class StoreCustomerProfileView(APIView):
    """Customer storefront profile scoped to the selected store."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [PublicReadThrottle]

    def get_store(self, store_slug):
        return get_active_store(store_slug)

    def get(self, request, store_slug):
        store = self.get_store(store_slug)
        return Response(build_store_customer_profile(store, request.user))

    @staticmethod
    def _gravar_nome_e_email(user, data):
        """Atualiza nome/e-mail do usuário logado. Devolve a mensagem de erro ou ''."""
        from django.core.exceptions import ValidationError
        from django.core.validators import validate_email

        campos = []
        novo = str(data.get('customer_email') or data.get('email') or '').strip().lower()
        if novo and novo != (user.email or '').strip().lower():
            try:
                validate_email(novo)
            except ValidationError:
                return 'Esse e-mail não parece válido. Confira e tente de novo.'
            User = type(user)
            if User.objects.filter(email__iexact=novo).exclude(pk=user.pk).exists():
                return 'Esse e-mail já está em outra conta. Use outro e-mail.'
            user.email = novo
            campos.append('email')
        nome = str(data.get('customer_name') or data.get('name') or '').strip()
        if nome:
            primeiro, _, resto = nome.partition(' ')
            if (user.first_name, user.last_name) != (primeiro[:150], resto.strip()[:150]):
                user.first_name, user.last_name = primeiro[:150], resto.strip()[:150]
                campos += ['first_name', 'last_name']
        if campos:
            user.save(update_fields=campos)
        return ''

    def patch(self, request, store_slug):
        store = self.get_store(store_slug)
        data = request.data or {}

        name = str(data.get('customer_name') or data.get('name') or '').strip()
        email = str(data.get('customer_email') or data.get('email') or request.user.email or '').strip()
        phone = str(data.get('customer_phone') or data.get('phone') or '').strip()
        cpf = str(data.get('cpf') or '').strip()

        address = data.get('address')
        addresses = data.get('addresses')
        delivery_address = {}
        if isinstance(address, dict):
            delivery_address = address
        elif isinstance(addresses, list) and addresses:
            first_address = addresses[0]
            if isinstance(first_address, dict):
                delivery_address = first_address

        # Logado trocando nome/e-mail: `resolve_user` sai cedo com usuário
        # autenticado e nunca grava esses campos — a tela dizia "salvo" e
        # nada mudava (24/11). Grava aqui, recusando e-mail de outra conta.
        erro = self._gravar_nome_e_email(request.user, data)
        if erro:
            return Response({'error': erro}, status=status.HTTP_400_BAD_REQUEST)
        email = request.user.email or email

        customer_record = CustomerIdentityService.sync_checkout_customer(
            store=store,
            customer_name=name,
            email=email,
            phone=phone,
            cpf=cpf,
            delivery_method='delivery' if delivery_address else '',
            delivery_address=delivery_address,
            user=request.user,
        )

        store_customer = customer_record.get('store_customer')
        if store_customer:
            if isinstance(addresses, list):
                requested_default = data.get('default_address_index', 0)
                try:
                    requested_default = int(requested_default)
                except (TypeError, ValueError):
                    requested_default = 0

                normalized_addresses = []
                for addr_dict in addresses:
                    if not isinstance(addr_dict, dict):
                        continue
                    formatted = addr_dict.get('formatted') or addr_dict.get('address') or ''
                    if not formatted:
                        parts = [
                            addr_dict.get('street', ''), addr_dict.get('number', ''),
                            addr_dict.get('neighborhood', ''), addr_dict.get('city', ''),
                        ]
                        formatted = ', '.join(p for p in parts if p)
                    if not formatted and not any([
                        addr_dict.get('street'), addr_dict.get('address'), addr_dict.get('title'),
                        addr_dict.get('number'), addr_dict.get('city'),
                    ]):
                        continue  # skip entirely-blank address dicts

                    normalized_addresses.append({
                        'label': addr_dict.get('label') or addr_dict.get('tag') or addr_dict.get('name') or '',
                        'street': addr_dict.get('street') or addr_dict.get('address') or addr_dict.get('title') or formatted,
                        'number': addr_dict.get('number', ''),
                        'complement': addr_dict.get('complement', ''),
                        'neighborhood': addr_dict.get('neighborhood', ''),
                        'city': addr_dict.get('city', ''),
                        'state': addr_dict.get('state') or addr_dict.get('state_code') or '',
                        'zip_code': addr_dict.get('zip_code') or addr_dict.get('postal_code') or '',
                        'reference': addr_dict.get('reference', ''),
                        'formatted': formatted,
                    })

                store_customer.address_list.all().delete()
                if normalized_addresses:
                    default_index = min(
                        max(requested_default, 0),
                        len(normalized_addresses) - 1,
                    )
                    for i, addr_dict in enumerate(normalized_addresses):
                        StoreCustomerAddress.objects.create(
                            customer=store_customer,
                            is_default=(i == default_index),
                            **addr_dict,
                        )
                    store_customer.default_address_index = default_index
                else:
                    store_customer.default_address_index = 0
            elif 'default_address_index' in data:
                try:
                    default_index = int(data.get('default_address_index', 0))
                except (TypeError, ValueError):
                    default_index = 0
                current_addresses = list(store_customer.address_list.all())
                if current_addresses:
                    default_index = min(max(default_index, 0), len(current_addresses) - 1)
                    current_addresses[default_index].set_as_default()
                    store_customer.default_address_index = default_index
            if 'accepts_marketing' in data:
                store_customer.accepts_marketing = bool(data.get('accepts_marketing'))
            store_customer.save()

        return Response(build_store_customer_profile(store, request.user))


@method_decorator(csrf_exempt, name='dispatch')
class StoreCartViewSet(viewsets.ViewSet):
    """ViewSet for managing shopping carts."""
    permission_classes = [permissions.AllowAny]
    throttle_classes = [PublicWriteThrottle]
    
    def get_store(self, store_slug):
        return get_active_store(store_slug)
    
    def get_cart(self, request, store):
        """Get or create cart for session/user."""
        session_id = get_request_cart_key(request)
        user = request.user if request.user.is_authenticated else None
        return cart_service.get_or_create_cart(store, user, session_id)
    
    def get_cart_with_prefetch(self, request, store):
        """Get cart with prefetched related objects to avoid N+1 queries."""
        cart = self.get_cart(request, store)
        return self.refetch_with_prefetch(cart)

    def refetch_with_prefetch(self, cart):
        """Reload a cart with the relations the serializer touches, so the
        response serialization is O(1) em queries (itens e combos)."""
        return StoreCart.objects.prefetch_related(
            'items__product',
            'items__variant',
            'combo_items__combo'
        ).get(id=cart.id)
    
    def get_cart_by_store(self, request, store_slug=None):
        """Get cart for a specific store."""
        store = self.get_store(store_slug)
        cart = self.get_cart_with_prefetch(request, store)
        serializer = StoreCartSerializer(cart)
        return Response(serializer.data)
    
    @action(detail=False, methods=['post'])
    def contato(self, request, store_slug=None):
        """Guarda telefone e nome no carrinho assim que a pessoa digita.

        Medido em 21/09: 404 carrinhos em 30 dias na Cê Saladas, 108 com itens
        e TRÊS com telefone — porque o número só era gravado quando o PEDIDO
        nascia. Quem digitava e desistia no meio do checkout sumia, e é
        exatamente quem o lembrete de carrinho existe para trazer de volta:
        já escolheu o que quer e já se identificou.

        Não adiciona fricção: é o mesmo dado, gravado mais cedo.
        """
        from apps.core.utils import normalize_phone_number

        store = self.get_store(store_slug)
        cart = self.get_cart(request, store)

        bruto = (request.data.get('telefone') or request.data.get('phone') or '').strip()
        nome = (request.data.get('nome') or request.data.get('name') or '').strip()

        telefone = normalize_phone_number(bruto) if bruto else ''
        # `normalize_phone_number` devolve o que recebeu quando não reconhece o
        # formato ('6399' volta '6399'), então o tamanho é a régua: um número
        # brasileiro com DDI tem 12 (fixo) ou 13 (celular) dígitos. Metade de
        # um número é pior que nada — o lembrete sairia e falharia calado.
        if bruto and len(''.join(c for c in telefone if c.isdigit())) < 12:
            return Response(
                {'detail': 'Telefone incompleto.'}, status=status.HTTP_400_BAD_REQUEST,
            )
        if not telefone and not nome:
            return Response(
                {'detail': 'Informe telefone ou nome.'}, status=status.HTTP_400_BAD_REQUEST,
            )

        metadata = cart.metadata if isinstance(cart.metadata, dict) else {}
        if telefone:
            metadata['customer_phone'] = telefone
        if nome:
            metadata['customer_name'] = nome
        cart.metadata = metadata
        cart.save(update_fields=['metadata'])

        return Response({'ok': True})

    @action(detail=False, methods=['post'])
    def add_item(self, request, store_slug=None):
        """
        Add item to cart.
        
        Supports both products and combos:
        - For products: send product_id, quantity, variant_id (optional), notes (optional)
        - For combos: send combo_id, quantity, customizations (optional), notes (optional)
        """
        store = self.get_store(store_slug)
        cart = self.get_cart(request, store)
        
        product_id = request.data.get('product_id')
        combo_id = request.data.get('combo_id')
        try:
            quantity = int(request.data.get('quantity', 1))
            if quantity < 1:
                raise ValueError()
        except (TypeError, ValueError):
            return Response(
                {'error': 'quantity must be a positive integer'},
                status=status.HTTP_400_BAD_REQUEST
            )
        notes = request.data.get('notes', '')
        
        combo_name = request.data.get('combo_name', '')
        unit_price = request.data.get('unit_price')
        is_virtual_combo = not combo_id and combo_name

        # Validate: need product_id, combo_id, or virtual combo fields
        if not product_id and not combo_id and not is_virtual_combo:
            return Response(
                {'error': 'product_id, combo_id, or combo_name+unit_price is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            if is_virtual_combo:
                # Virtual combo (e.g. salad builder) — no real StoreCombo FK.
                # unit_price continua sendo aceito por compatibilidade com os
                # clientes existentes (web e Flutter), mas NÃO define o valor:
                # CartService.add_combo recalcula tudo a partir dos ingredientes
                # persistidos e só usa este número para logar divergência.
                customizations = request.data.get('customizations', {})
                if customizations.get('is_salad_builder') or customizations.get('type') == 'custom_salad':
                    customizations = checkout_service.normalize_custom_salad_payload(
                        customizations,
                        combo_name=combo_name,
                        unit_price=unit_price,
                    )
                cart_service.add_combo(
                    cart,
                    combo=None,
                    quantity=quantity,
                    customizations=customizations,
                    notes=notes,
                    combo_name=combo_name,
                    unit_price=unit_price,
                )
            elif combo_id:
                # Real combo
                customizations = request.data.get('customizations', {})
                group_selections = (
                    request.data.get('group_selections')
                    or request.data.get('selections')
                    or customizations.get('group_selections')
                    or customizations.get('selections')
                    or {}
                )
                combo = StoreCombo.objects.get(id=combo_id, store=store, is_active=True)
                cart_service.add_combo(
                    cart,
                    combo,
                    quantity,
                    customizations=customizations,
                    notes=notes,
                    group_selections=group_selections,
                )
            else:
                # Product
                variant_id = request.data.get('variant_id')
                options = request.data.get('options', {})
                cart_service.add_item(cart, product_id, quantity, variant_id, options, notes)

            return Response(StoreCartSerializer(self.refetch_with_prefetch(cart)).data)
        except StoreCombo.DoesNotExist:
            return Response(
                {'error': 'Combo not found or inactive'},
                status=status.HTTP_404_NOT_FOUND
            )
        except ValueError as e:
            # Regra de negócio com mensagem própria (ex.: variante obrigatória)
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"Error adding item to cart: {e}")
            return Response(
                {'error': 'Erro ao adicionar item ao carrinho.'},
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=False, methods=['patch'], url_path='item/(?P<item_id>[^/.]+)')
    def update_item(self, request, store_slug=None, item_id=None):
        """Update cart item quantity."""
        store = self.get_store(store_slug)
        cart = self.get_cart(request, store)
        
        quantity = request.data.get('quantity')
        if quantity is not None:
            try:
                quantity = int(quantity)
            except (TypeError, ValueError):
                return Response({'error': 'Quantidade inválida.'}, status=status.HTTP_400_BAD_REQUEST)

            # O mesmo endpoint serve produto e combo: a vitrine manda o id do
            # StoreCartComboItem no "+" do combo.
            try:
                uuid.UUID(str(item_id))
            except ValueError:
                return Response({'error': 'Item não está na sacola.'}, status=status.HTTP_404_NOT_FOUND)
            item = StoreCartItem.objects.filter(id=item_id, cart=cart).first()
            combo_item = None if item else StoreCartComboItem.objects.filter(id=item_id, cart=cart).first()
            if not item and not combo_item:
                return Response({'error': 'Item não está na sacola.'}, status=status.HTTP_404_NOT_FOUND)

            try:
                if quantity <= 0:
                    cart_service.remove_item(item or combo_item)
                elif item:
                    cart_service.update_item_quantity(item, quantity)
                else:
                    cart_service.update_combo_quantity(combo_item, quantity)
            except ValueError as e:
                # Regra de negócio com mensagem própria (ex.: estoque insuficiente)
                return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(StoreCartSerializer(self.refetch_with_prefetch(cart)).data)
    
    @action(detail=False, methods=['delete'], url_path='item/(?P<item_id>[^/.]+)')
    def remove_item(self, request, store_slug=None, item_id=None):
        """Remove item from cart."""
        store = self.get_store(store_slug)
        cart = self.get_cart(request, store)
        cart_service.remove_item(cart, item_id)
        return Response(StoreCartSerializer(self.refetch_with_prefetch(cart)).data)
    
    @action(detail=False, methods=['delete'])
    def clear_cart(self, request, store_slug=None):
        """Clear all items from cart."""
        store = self.get_store(store_slug)
        cart = self.get_cart(request, store)
        cart_service.clear_cart(cart)
        return Response(StoreCartSerializer(self.refetch_with_prefetch(cart)).data)


@method_decorator(csrf_exempt, name='dispatch')
class StoreCheckoutView(APIView):
    """Checkout endpoint for creating orders."""
    permission_classes = [permissions.AllowAny]
    throttle_classes = [CheckoutThrottle]

    # Aliases de método de pagamento aceitos pelos storefronts.
    _PAYMENT_METHOD_ALIASES = {
        'credit_card': 'card',
        'debit_card': 'card',
        'cartao': 'card',
        'cartão': 'card',
        'dinheiro': 'cash',
    }

    def _extract_customer_data(self, request):
        """Extrai os dados do cliente (checkout_service espera name/email/phone)."""
        email = (request.data.get('customer_email') or '').strip()
        if not email and request.user.is_authenticated:
            # O app mandou e-mail vazio por meses (lia o perfil no lugar
            # errado): logado, o e-mail da conta vale — menos o de fachada.
            from apps.core.services.customer_identity import CustomerIdentityService
            da_conta = (request.user.email or '').strip()
            if da_conta and not da_conta.lower().endswith(CustomerIdentityService.PLACEHOLDER_DOMAIN):
                email = da_conta
        return {
            'name': request.data.get('customer_name') or '',
            'email': email,
            'phone': request.data.get('customer_phone') or '',
            'cpf': request.data.get('cpf', ''),
            'accepts_marketing': request.data.get('accepts_marketing'),
        }

    def _extract_delivery_data(self, request, delivery_method):
        """Extrai os dados de entrega do payload."""
        return {
            'method': delivery_method,
            'address': request.data.get('delivery_address', {}),
            'notes': request.data.get('delivery_notes', ''),
            'zip_code': request.data.get('delivery_zip_code'),
            'lat': request.data.get('lat') or request.data.get('delivery_lat'),
            'lng': request.data.get('lng') or request.data.get('delivery_lng'),
            # SEM 'fee': `fee` não-nulo faz o CheckoutService pular o cálculo e
            # usar o valor como veio. Vindo do corpo de um endpoint público,
            # era o comprador escrevendo o próprio frete ("delivery_fee": 0).
            # A taxa é sempre recalculada no servidor a partir do endereço/pin.
            'distance_km': request.data.get('delivery_distance_km'),
            'duration_minutes': request.data.get('delivery_duration_minutes'),
        }

    def _resolve_payment_method(self, raw_payment_method):
        """Resolve o método de pagamento a partir do alias (default 'pix')."""
        return self._PAYMENT_METHOD_ALIASES.get(
            raw_payment_method, raw_payment_method) or 'pix'

    def _build_payment_payload(self, request):
        """Monta o payload de pagamento, injetando a base de redirect da origem."""
        payment_payload = dict(request.data.get('payment', {}) or {})
        # Cartão salvo: o cliente do MP vem do PERFIL de quem está logado,
        # nunca do corpo — senão qualquer um apontaria a carteira de outro.
        payment_payload.pop('_mp_customer_id', None)
        if payment_payload.get('card_id') and request.user.is_authenticated:
            perfil = getattr(request.user, 'profile', None)
            if perfil is not None and perfil.mp_customer_id:
                payment_payload['_mp_customer_id'] = perfil.mp_customer_id
        # IP do cliente para o antifraude (Pagar.me). Vem da requisição, nunca
        # do corpo; atrás da Cloudflare o IP real é o CF-Connecting-IP.
        payment_payload.pop('_client_ip', None)
        ip = (request.META.get('HTTP_CF_CONNECTING_IP')
              or (request.META.get('HTTP_X_FORWARDED_FOR') or '').split(',')[0]
              or request.META.get('REMOTE_ADDR') or '').strip()
        if ip:
            payment_payload['_client_ip'] = ip
        request_origin_base = get_request_origin_base(request)
        if request_origin_base:
            payment_payload['redirect_base_url'] = request_origin_base
        return payment_payload

    def _persist_customer_session(self, request, order):
        """Persiste os dados do cliente na sessão para o próximo checkout."""
        request.session['customer_name'] = order.customer_name or ''
        request.session['customer_email'] = order.customer_email or ''
        request.session['customer_phone'] = order.customer_phone or ''
        request.session.modified = True

    def _maybe_send_meta_purchase(self, request, order, payment_result):
        """Envia Purchase imediato apenas para pagamento realmente aprovado.

        PIX/links pendentes são enviados pelo webhook quando virarem PAID; emitir
        na criação do pedido inflaria vendas e impediria o envio correto depois.
        """
        if not payment_result or payment_result.get('status') != 'approved':
            return
        # Pedido sem cobrança (resgate cobrindo tudo) não é venda para o
        # anúncio: uma "compra" de R$ 0,00 só inflaria as conversões.
        if payment_result.get('payment_method') == checkout_service.SEM_COBRANCA:
            return
        try:
            from apps.stores.services.meta_pixel_service import _get_client_ip
            from apps.stores.tasks import send_meta_purchase_event
            raw = request.data.get('meta')
            meta_tracking = dict(raw) if isinstance(raw, dict) else {}
            # Pré-extrai os dados derivados do request (não-serializável p/ Celery),
            # replicando o que send_purchase_event lia do request.
            meta_tracking.setdefault('client_ip', _get_client_ip(request))
            meta_tracking.setdefault('user_agent', request.META.get('HTTP_USER_AGENT', ''))
            if not meta_tracking.get('event_source_url'):
                meta_tracking['event_source_url'] = (
                    request.headers.get('Referer') or request.headers.get('Origin') or ''
                )
            # Envio assíncrono: tira o requests.post(timeout=3) do caminho do response.
            transaction.on_commit(
                lambda: send_meta_purchase_event.delay(str(order.id), meta_tracking)
            )
        except Exception as exc:
            logger.warning("Meta CAPI Purchase enqueue failed for %s: %s", order.order_number, exc)

    def _serialize_order_item(self, item):
        """Serializa um item do pedido para a resposta de checkout."""
        return {
            'id': str(item.id),
            'product_name': item.product_name,
            'variant_name': item.variant_name,
            'quantity': item.quantity,
            'unit_price': float(item.unit_price),
            'subtotal': float(item.subtotal),
            'customizations': item.options,
            'is_custom_salad': bool(
                isinstance(item.options, dict)
                and (
                    item.options.get('is_salad_builder')
                    or item.options.get('type') == 'custom_salad'
                )
            ),
        }

    def _build_response_data(self, store, order):
        """Monta o corpo base da resposta de checkout (sem dados de pagamento)."""
        return {
            'order_id': str(order.id),
            'order_number': order.order_number,
            'total': str(order.total),
            'total_amount': float(order.total),
            'payment_status': order.payment_status,
            'access_token': order.access_token,
            'items': [self._serialize_order_item(item) for item in order.items.all()],
            'delivery_quote': (order.metadata or {}).get('delivery_quote', {}),
            'loyalty': self._fidelidade_da_resposta(store, order),
            'loyalty_reward': (order.metadata or {}).get('loyalty_reward', {}),
            'customer': {
                'user_id': str(order.customer_id) if order.customer_id else '',
                'name': order.customer_name,
                'email': order.customer_email,
                'phone': order.customer_phone,
            },
        }

    def _fidelidade_da_resposta(self, store, order):
        """Bloco de fidelidade da resposta — enfeite, nunca motivo de erro.

        Quando isto roda, o pedido e a cobrança já existem. Deixar a leitura do
        programa de fidelidade levantar fazia o cliente ler "Erro ao processar
        checkout." com o PIX gerado e o pedido no painel da loja.
        """
        try:
            return checkout_service.get_loyalty_status(store, order.customer)
        except Exception:  # noqa: BLE001 — a venda já aconteceu
            logger.exception(
                'Fidelidade na resposta do pedido %s falhou; segue sem o bloco',
                order.order_number,
            )
            return None

    #: O que o cliente lê quando a cobrança nem chegou a ser criada. A causa
    #: real (credencial ausente, MP fora do ar) é da LOJA, não de quem compra.
    RECADO_DE_COBRANCA_INDISPONIVEL = (
        'Não foi possível gerar a cobrança agora. Seu pedido está salvo — '
        'tente pagar de novo ou combine o pagamento com a loja.'
    )

    def _cobranca_que_explodiu(self, order, exc):
        """Converte cobrança que LEVANTA no mesmo contrato da que recusa.

        `create_payment` tem duas formas de dizer não: devolver
        `{'success': False}` (e aí ela mesma marca o pedido FAILED) ou levantar
        — `ValueError` quando a loja não concluiu o OAuth do Mercado Pago,
        qualquer coisa quando a rede cai. A segunda caía no `except` que
        envolve o checkout inteiro e virava 400, com o pedido já criado e
        `payment_status` parado em `pending`: cobrança fantasma no painel, a
        mesma que o incidente de 06/jul fechou pela outra porta.

        Aqui a exceção vira a recusa que ela é. O pedido existe e é entregue ao
        cliente; a causa real fica no log, não na tela de quem está comprando.
        """
        logger.exception(
            'Cobranca do pedido %s falhou por exceção: %s', order.order_number, exc,
        )
        checkout_service.registrar_cobranca_que_falhou(order)
        return {'success': False, 'error': self.RECADO_DE_COBRANCA_INDISPONIVEL}

    def _apply_payment_result(self, response_data, payment_result, payment_method):
        """Acrescenta os dados de pagamento (sucesso ou erro) à resposta."""
        if not payment_result:
            return
        if payment_result.get('success'):
            response_data['payment'] = {
                'status': payment_result.get('status', 'pending'),
                'payment_id': payment_result.get('payment_id'),
                'payment_method': payment_result.get('payment_method', payment_method),
                'status_detail': payment_result.get('status_detail', ''),
                'requires_redirect': payment_result.get('requires_redirect', False),
                'init_point': payment_result.get('init_point', ''),
                'sandbox_init_point': payment_result.get('sandbox_init_point', ''),
                'checkout_url': payment_result.get('init_point') or payment_result.get('sandbox_init_point') or '',
            }
            response_data['pix_code'] = payment_result.get('pix_code', '')
            response_data['pix_qr_code'] = payment_result.get('pix_qr_code', '')
            response_data['pix_ticket_url'] = payment_result.get('ticket_url', '')
            response_data['pix_expiration'] = payment_result.get('expiration', '')
            response_data['init_point'] = payment_result.get('init_point', '')
            response_data['sandbox_init_point'] = payment_result.get('sandbox_init_point', '')
        else:
            response_data['payment_error'] = payment_result.get('error', 'Erro no pagamento')
            # Corpo honesto: a cobrança NÃO foi criada — não pode fingir
            # 'pending' (o service já marcou o pedido como FAILED no banco).
            response_data['payment_status'] = StoreOrder.PaymentStatus.FAILED

    #: Janela do retry. Carrinho reaproveitado depois disso é compra nova,
    #: não nova tentativa da mesma compra.
    JANELA_DE_RETRY = timedelta(hours=6)

    def _pedido_recente_do_carrinho(self, store, session_id):
        """Pedido criado a partir deste carrinho dentro da janela de retry."""
        if not session_id:
            return None
        return (
            StoreOrder.objects
            .filter(
                store=store,
                metadata__cart_key=session_id,
                created_at__gte=timezone.now() - self.JANELA_DE_RETRY,
            )
            .order_by('-created_at')
            .first()
        )

    def post(self, request, store_slug):
        """Process checkout and create order."""
        store = get_active_store(store_slug)

        if not billing_service.store_accepts_orders(store):
            return Response(
                {'detail': 'Loja temporariamente indisponível.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Limite de pedidos/mês (plano Grátis). Isento e planos ilimitados passam.
        # SSOT da contagem: billing.orders_in_current_month (range indexável,
        # semântica de mês em fuso local — ver docstring).
        _month_count = billing_service.orders_in_current_month(store)
        if not billing_service.within_order_limit(store, _month_count):
            # Quem lê esta resposta é a pessoa com a sacola cheia, não o dono:
            # mandá-la "fazer upgrade do plano" entrega um detalhe comercial da
            # loja a quem não tem plano nenhum, e não diz o que fazer. O motivo
            # real fica no `code`, legível por painel, log e suporte — que
            # precisam distinguir isto de "loja fechada".
            logger.info(
                'Checkout barrado pelo limite do plano na loja %s (%s pedidos no mês)',
                store.slug, _month_count,
            )
            return Response(
                {
                    'detail': (
                        'Esta loja não está recebendo novos pedidos no momento. '
                        'Fale com a loja para combinar o seu.'
                    ),
                    'code': 'plan_order_limit',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Get cart
        session_id = get_request_cart_key(request)
        user = request.user if request.user.is_authenticated else None
        cart = cart_service.get_or_create_cart(store, user, session_id)

        if not cart.items.exists() and not cart.combo_items.exists():
            # O carrinho fica vazio DEPOIS de um pedido criado com sucesso. Se o
            # pagamento falhou, o cliente clica "tentar de novo" e caía aqui:
            # 400 "Cart is empty" — mensagem que não descreve nada e não oferece
            # saída, enquanto o pedido dele já existia no painel da loja.
            # Devolver o pedido daquele carrinho leva o cliente de volta à tela
            # de pagamento em vez do beco sem saída, e sem duplicar a venda.
            pedido_do_carrinho = self._pedido_recente_do_carrinho(store, session_id)
            if pedido_do_carrinho is not None:
                dados = self._build_response_data(store, pedido_do_carrinho)
                dados['pedido_ja_existia'] = True
                return Response(dados, status=status.HTTP_200_OK)

            return Response(
                {'error': 'Cart is empty'},
                status=status.HTTP_400_BAD_REQUEST
            )

        customer_data = self._extract_customer_data(request)

        delivery_method = request.data.get('delivery_method') or request.data.get('shipping_method') or 'delivery'
        delivery_data = self._extract_delivery_data(request, delivery_method)

        coupon_code = request.data.get('coupon_code', '')
        notes = request.data.get('customer_notes') or request.data.get('notes', '')
        raw_payment_method = (request.data.get('payment_method') or '').strip()
        payment_requested = bool(raw_payment_method)
        payment_method = self._resolve_payment_method(raw_payment_method)
        # Forma que o lojista desligou (Pagamentos → formas no cardápio): um
        # cardápio em cache ainda pode oferecê-la — o pedido não nasce.
        from apps.stores.formas_de_pagamento import forma_desligada, rotulo as rotulo_da_forma
        if payment_requested and forma_desligada(store, payment_method):
            return Response(
                {'error': f'{rotulo_da_forma(payment_method)} não está disponível nesta loja. Escolha outra forma de pagamento.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        payment_payload = self._build_payment_payload(request)

        # Validate checkout data
        checkout_data = {
            'customer_name': customer_data['name'],
            'customer_email': customer_data['email'],
            'customer_phone': customer_data['phone'],
            'delivery_method': delivery_method,
            'payment_method': payment_method,
        }
        checkout_serializer = CheckoutSerializer(data=checkout_data)
        if not checkout_serializer.is_valid():
            logger.error(f'Checkout validation failed: {checkout_serializer.errors}')
            return Response(
                {'error': 'Dados de checkout inválidos', 'details': checkout_serializer.errors},
                status=status.HTTP_400_BAD_REQUEST
            )

        scheduled_date, scheduled_time = _parse_scheduling(request.data)
        from apps.stores.services.agendamento import problema_do_agendamento
        problema = problema_do_agendamento(store, scheduled_date, scheduled_time, timezone.now())
        if problema:
            return Response({'error': problema, 'field': 'scheduled_time_slot'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            order = checkout_service.create_order(
                cart=cart,
                customer_data=customer_data,
                delivery_data=delivery_data,
                coupon_code=coupon_code,
                notes=notes,
                use_loyalty_reward=bool(
                    request.data.get('use_loyalty_reward')
                    or request.data.get('loyalty_reward')
                ),
                # Só a INTENÇÃO vem do cliente. O quanto de saldo entra é
                # calculado no servidor a partir do banco — aceitar um valor
                # do payload seria o comprador escrevendo o próprio desconto.
                use_cashback=bool(request.data.get('use_cashback')),
                # E o TELEFONE não prova nada sozinho: ele chega no corpo da
                # requisição, então digitar o número de um cliente conhecido
                # bastaria para gastar o saldo dele. O crédito pré-pago — o
                # dinheiro grande — só sai com o número comprovado pelo login
                # por código do WhatsApp; o cashback de compra segue
                # guest-first porque são centavos por pedido.
                telefone_verificado=telefone_comprovado(
                    request, customer_data.get('phone') or '',
                ),
                indicado_por=str(request.data.get('indicado_por') or '')[:20],
                scheduled_date=scheduled_date,
                scheduled_time=scheduled_time,
                # O meio de pagamento entra na CRIAÇÃO porque muda o total:
                # pagar com vale tem acréscimo. Vir só na hora de cobrar faria
                # o pedido nascer com um valor e a cobrança sair com outro.
                payment_method=payment_method,
            )

            # Troco do dinheiro: entra DEPOIS do pedido porque a régua compara
            # com o total, que só existe agora. Troco ruim é descartado em
            # silêncio — a venda nunca cai por causa dele.
            campos = []
            try:
                from apps.stores.services.troco import troco_informado
                troco = troco_informado(
                    request.data.get('change_for'), order.total, payment_method,
                )
            except Exception:  # noqa: BLE001 — troco nunca derruba a venda
                logger.exception('troco: falha ao ler change_for')
                troco = None
            if troco is not None:
                order.change_for = troco
                campos.append('change_for')

            # Ligação carrinho→pedido: é o que permite o retry reencontrar
            # esta venda em vez de responder "carrinho vazio".
            if session_id:
                order.metadata = {**(order.metadata or {}), 'cart_key': session_id}
                campos.append('metadata')
            # Ocasião (aniversário, casamento...). Só na loja que pergunta;
            # valor desconhecido é descartado em silêncio, como o troco.
            from apps.stores.services.ocasiao import CHAVE_DO_PEDIDO, ocasiao_valida
            ocasiao_escolhida = ocasiao_valida(store, request.data.get('ocasiao'))
            if ocasiao_escolhida:
                order.metadata = {**(order.metadata or {}), CHAVE_DO_PEDIDO: ocasiao_escolhida}
                if 'metadata' not in campos:
                    campos.append('metadata')
            # Origem da venda (UTM do anúncio guardado pelo site). Lixo vira {}.
            from apps.stores.services.origem_utm import limpar_utm
            origem = limpar_utm(request.data.get('utm'))
            if origem:
                order.metadata = {**(order.metadata or {}), 'utm': origem}
                if 'metadata' not in campos:
                    campos.append('metadata')
            if campos:
                order.save(update_fields=[*campos, 'updated_at'])

            self._persist_customer_session(request, order)

            # Process payment if method specified
            payment_result = None
            if order.total <= 0:
                # Nada a cobrar (resgate cobrindo tudo na retirada): não existe
                # PIX de R$ 0,00 — ver quitar_sem_cobranca. Vale venha o método
                # que vier: a tela antiga em cache ainda manda 'pix'.
                payment_method = checkout_service.SEM_COBRANCA
                payment_result = checkout_service.quitar_sem_cobranca(order)
            elif payment_requested:
                try:
                    payment_result = checkout_service.create_payment(
                        order, payment_method, payment_payload
                    )
                except Exception as exc:  # noqa: BLE001 — ver _cobranca_que_explodiu
                    payment_result = self._cobranca_que_explodiu(order, exc)

            self._maybe_send_meta_purchase(request, order, payment_result)

            # Dispara o broadcast após o commit, fora do caminho do response.
            # Fora de um bloco atomic o Django executa o callback imediatamente,
            # então o comportamento é idêntico (uma vez por pedido criado).
            transaction.on_commit(
                lambda: broadcast_order_event(order, event_type='order.created')
            )

            # Clear cart after successful order
            cart_service.clear_cart(cart)

            response_data = self._build_response_data(store, order)
            self._apply_payment_result(response_data, payment_result, payment_method)

            return Response(response_data, status=status.HTTP_201_CREATED)
        except ValueError as e:
            # Regra de negócio com mensagem própria e acionável: cupom recusado,
            # salada grátis indisponível, frete sem cotação. Trocar isso pelo
            # genérico "Erro ao processar checkout." deixava o cliente sem saber
            # o que fazer — e, no caso do cupom, o pedido ainda saía mais caro.
            logger.info("Checkout recusado: %s", e)
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception:
            # Defeito NOSSO, não recusa: 500 com traceback. Com 400 e só a
            # mensagem no log, bug de código chegava ao GlitchTip sem pilha e
            # parecia cliente digitando errado. O corpo segue `{'error': ...}`
            # porque a tela lê `data.error` em qualquer status.
            logger.exception('Checkout error na loja %s', store.slug)
            return Response(
                {'error': 'Erro ao processar checkout. Tente de novo em instantes.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


def _is_safe_maps_url(url) -> bool:
    """Só domínios do Google Maps (SSRF guard). Fonte única: nome_do_lugar."""
    from apps.stores.services.nome_do_lugar import _eh_url_google_maps
    return _eh_url_google_maps(url)


def _coords_from_maps_url(url):
    """Extrai lat/lng de um link do Google Maps — inclusive shortlink.

    O WhatsApp gera muito o link CURTO (maps.app.goo.gl / goo.gl/maps) que não
    tem coordenada na URL; aqui a gente segue o redirect no servidor e lê as
    coords da URL final. Nunca levanta — retorna None quando não dá.
    """
    if not url or 'http' not in url or ('maps' not in url and 'goo.gl' not in url):
        return None
    # O filtro acima é por substring e aceitava http://169.254.169.254/maps:
    # esta rota é AllowAny (cotação de frete), então era SSRF sem login.
    if not _is_safe_maps_url(url.strip()):
        return None
    import re as _re

    # Do mais confiável para o menos: `!3d!4d` é o PINO (o lugar); `@lat,lng`
    # é o centro da tela de quem gerou o link. No link do Colégio Adventista
    # (pedido da Milla, 11/12) o centro ficava 4 km a oeste do colégio.
    patterns = [
        r'!3d(-?\d{1,3}\.\d+)!4d(-?\d{1,3}\.\d+)',
        r'[?&](?:query|q|destination)=(-?\d{1,3}\.\d+)(?:%2C|,)\s*(-?\d{1,3}\.\d+)',
        r'@(-?\d{1,3}\.\d+),(-?\d{1,3}\.\d+)',
    ]

    def _extract(text):
        for pat in patterns:
            m = _re.search(pat, text or '')
            if m:
                try:
                    return float(m.group(1)), float(m.group(2))
                except (ValueError, TypeError):
                    pass
        return None

    hit = _extract(url)
    if hit:
        return hit
    try:
        from apps.stores.services.nome_do_lugar import seguir_link_do_maps
        seguido = seguir_link_do_maps(url.strip(), metodo='get', timeout=5)
        if seguido is None:
            return None
        url_final, resp = seguido
        return _extract(url_final) or _extract((resp.text or '')[:8000])
    except Exception as exc:  # rede caída não pode matar o cálculo de frete
        logger.warning('[delivery-fee] falha ao resolver link do Maps: %s', exc)
        return None


def _oferta_programada(store, cotacao, subtotal, lat, lng):
    """Quanto sai a entrega PROGRAMADA (até o corte da véspera) — None se não compensa.

    A cotação continua sendo a do dia: o cardápio não sabe a data que o
    cliente vai escolher. Quem cobra a programada é o checkout, com a data.
    """
    from apps.stores.services import entrega_programada as programada
    if programada.config(store) is None:
        return None
    try:
        regiao = programada.regiao_do_ponto(store, lat, lng) if (lat and lng) else None
        return programada.oferta(cotacao, store, subtotal, regiao=regiao)
    except Exception as e:  # a oferta é bônus: nunca derruba a cotação
        logger.warning("Oferta de entrega programada indisponível: %s", e)
        return None


class StoreDeliveryFeeView(APIView):
    """Calculate delivery fee endpoint."""
    permission_classes = [permissions.AllowAny]
    throttle_classes = [FreteThrottle]

    def _subtotal_do_carrinho(self, request, store):
        """Subtotal do carrinho DESTE visitante, para a promoção de frete grátis.

        Vem do servidor, nunca do cliente: o endpoint é AllowAny e um subtotal
        forjado por query param viraria frete grátis anunciado na tela.
        """
        try:
            return subtotal_ou_none(carrinho_da_requisicao(request, store))
        except Exception as e:
            # Sem carrinho a cotação segue viva, só sem zerar o frete.
            logger.warning("Frete grátis: subtotal do carrinho indisponível (%s)", e)
            return None

    def _calculate(self, request, store_slug):
        """Calculate delivery fee from either query params or JSON payload."""
        store = get_active_store(store_slug)
        subtotal = self._subtotal_do_carrinho(request, store)

        lat = request.data.get('lat') or request.query_params.get('lat')
        lng = request.data.get('lng') or request.query_params.get('lng')
        address = request.data.get('address') or request.query_params.get('address')
        zip_code = request.data.get('zip_code') or request.query_params.get('zip_code')
        distance_km = request.data.get('distance_km') or request.query_params.get('distance_km')

        # Link do Maps colado (inclusive shortlink) → resolve para coords antes
        # de tentar geocodificar como texto. Cobre PDV e Ferramentas do inbox.
        if not (lat and lng) and address and ('maps' in address or 'goo.gl' in address):
            coords = _coords_from_maps_url(address.strip())
            if coords:
                lat, lng = coords

        if not (lat and lng) and not address and not zip_code:
            if distance_km is not None:
                try:
                    delivery_info = delivery_quote_service.calculate_for_distance(
                        store,
                        distance_km=Decimal(str(distance_km)),
                        zip_code=zip_code,
                        subtotal=subtotal,
                    )
                    return Response(aplicar_frete_gratis(
                        delivery_quote_service.normalize(delivery_info), store, subtotal,
                    ))
                except Exception as e:
                    logger.error(f"Delivery fee calculation error: {e}")
                    return Response(
                        {'error': 'Erro ao calcular taxa de entrega.'},
                        status=status.HTTP_400_BAD_REQUEST
                    )
            return Response(
                {'error': 'Either lat/lng, address, or zip_code is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            # If only address or zip code provided, geocode it first
            if not (lat and lng):
                geocode_target = address or zip_code
                # Só ponto confiável: o centro genérico da cidade cobrava R$ 15
                # por 4,5 km ("Secretaria da Segurança Pública" no PDV, 05/10).
                geocode_result = geo_service.localizar(geocode_target)
                if geocode_result:
                    lat = geocode_result.get('lat')
                    lng = geocode_result.get('lng')
                else:
                    return Response(
                        {'error': 'Não achei esse endereço no mapa. Confira o texto ou marque o ponto no mapa.'},
                        status=status.HTTP_400_BAD_REQUEST
                    )

            from apps.stores.services.unified_delivery_service import UnifiedDeliveryService

            delivery_info = UnifiedDeliveryService.calculate_delivery_fee(
                store=store,
                delivery_method='delivery',
                lat=float(lat) if lat else None,
                lng=float(lng) if lng else None,
                address_text=address or zip_code or None,
            )
            # O UnifiedDeliveryService devolve a taxa como número e monta o
            # próprio dicionário, então a promoção se perderia lá dentro: ela
            # é aplicada aqui, sobre a cotação já normalizada.
            cotacao = aplicar_frete_gratis(
                delivery_quote_service.normalize(delivery_info), store, subtotal,
            )
            # Devolve o ponto usado na cotação: link curto do Maps só o servidor
            # resolve, e sem isto o pedido do PDV saía só com o link (26/11).
            if lat and lng:
                cotacao['lat'], cotacao['lng'] = float(lat), float(lng)
            cotacao['oferta_programada'] = _oferta_programada(store, cotacao, subtotal, lat, lng)
            # O subtotal que a cotação considerou: frete grátis e programada
            # dependem dele, e o checkout recota quando a sacola mudou (08/12).
            cotacao['subtotal_da_cotacao'] = float(subtotal) if subtotal is not None else None
            return Response(cotacao)
        except Exception as e:
            logger.error(f"Delivery fee calculation error: {e}")
            return Response(
                {'error': 'Erro ao calcular taxa de entrega.'},
                status=status.HTTP_400_BAD_REQUEST
            )

    def get(self, request, store_slug):
        """Backward-compatible GET handler used by legacy storefronts."""
        return self._calculate(request, store_slug)

    def post(self, request, store_slug):
        """Calculate delivery fee for an address."""
        return self._calculate(request, store_slug)


class StoreCouponValidateView(APIView):
    """Validate coupon code endpoint."""
    permission_classes = [permissions.AllowAny]
    throttle_classes = [PublicWriteThrottle]

    def post(self, request, store_slug):
        """Validate a coupon code."""
        store = get_active_store(store_slug)
        
        code = request.data.get('code')
        subtotal = Decimal(str(request.data.get('subtotal', 0)))
        
        if not code:
            return Response(
                {'error': 'Coupon code is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # A conta é a do checkout (`calculate_discount`), com o escopo do
        # cupom medido nos itens do carrinho. Esta view tinha a sua cópia —
        # fixo sem limite ao subtotal, categoria valendo para a sacola inteira
        # — e a sacola prometia um desconto que o checkout não dava.
        from apps.stores.services.checkout_service import CheckoutService

        cart = carrinho_da_requisicao(request, store)
        resultado = CheckoutService.validate_coupon(
            store, code, subtotal, user=request.user,
            customer_phone=(request.data.get('customer_phone') or '').strip() or None,
            items=CheckoutService._coupon_items(cart) if cart else None,
        )
        # Banner de boas-vindas: some para quem já comprou, mesmo com o cupom
        # ainda válido para ele (28/10, BEMVINDO10 da Cê em cliente antigo).
        from apps.stores.models import StoreCoupon
        cupom = StoreCoupon.objects.filter(store=store, code__iexact=code).first()
        telefone = (request.data.get('customer_phone') or '').strip() or None
        ja_comprou = bool(cupom and cupom.cliente_ja_comprou(user=request.user, customer_phone=telefone))
        if not resultado['valid']:
            return Response({'valid': False, 'error': resultado['error'], 'ja_comprou': ja_comprou})
        return Response({
            'valid': True,
            'ja_comprou': ja_comprou,
            'coupon': {
                'code': resultado['code'],
                'discount_type': resultado['discount_type'],
                'discount_value': str(resultado['discount_value']),
                'frete_gratis': bool(resultado.get('frete_gratis')),
                'calculated_discount': str(Decimal(str(resultado['discount'])).quantize(Decimal('0.01'))),
            }
        })


class StoreWishlistViewSet(viewsets.ViewSet):
    """ViewSet for managing user wishlists per store."""
    permission_classes = [permissions.AllowAny]
    throttle_classes = [PublicWriteThrottle]

    def get_store(self, store_slug):
        return get_active_store(store_slug)
    
    def _get_customer_id(self, request):
        """Get customer identifier from request."""
        if request.user.is_authenticated:
            return {'customer_email': request.user.email}
        # Try to get from session or request data
        phone = request.data.get('customer_phone') or request.session.get('customer_phone')
        email = request.data.get('customer_email') or request.session.get('customer_email')
        if phone:
            return {'customer_phone': phone}
        if email:
            return {'customer_email': email}
        return None
    
    def list(self, request, store_slug=None):
        """Get user's wishlist for a store."""
        store = self.get_store(store_slug)
        customer_id = self._get_customer_id(request)
        
        if not customer_id:
            return Response({
                'products': [],
                'count': 0
            })
        
        # select_related/prefetch espelham o catálogo: evita N+1 de product +
        # category/product_type/variants ao serializar a wishlist.
        wishlist_items = (
            StoreWishlist.objects.filter(store=store, **customer_id)
            .select_related('product', 'product__category', 'product__product_type')
            .prefetch_related('product__variants')
        )
        products = [item.product for item in wishlist_items]
        
        return Response({
            'products': StoreProductVitrineSerializer(products, many=True).data,
            'count': len(products)
        })
    
    @action(detail=False, methods=['post'])
    def add(self, request, store_slug=None):
        """Add a product to the wishlist."""
        store = self.get_store(store_slug)
        customer_id = self._get_customer_id(request)
        
        if not customer_id:
            return Response(
                {'error': 'Authentication required or customer_phone/email needed'},
                status=status.HTTP_401_UNAUTHORIZED
            )
        
        serializer = WishlistAddRemoveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        product_id = serializer.validated_data['product_id']
        product = get_object_or_404(StoreProduct, id=product_id, store=store, status='active')
        
        wishlist_item, created = StoreWishlist.objects.get_or_create(
            store=store,
            product=product,
            **customer_id
        )
        
        wishlist_count = StoreWishlist.objects.filter(store=store, **customer_id).count()
        
        return Response({
            'message': 'Product added to wishlist',
            'product_id': str(product_id),
            'wishlist_count': wishlist_count
        })
    
    @action(detail=False, methods=['post'])
    def remove(self, request, store_slug=None):
        """Remove a product from the wishlist."""
        store = self.get_store(store_slug)
        customer_id = self._get_customer_id(request)
        
        if not customer_id:
            return Response(
                {'error': 'Authentication required or customer_phone/email needed'},
                status=status.HTTP_401_UNAUTHORIZED
            )
        
        serializer = WishlistAddRemoveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        product_id = serializer.validated_data['product_id']
        
        StoreWishlist.objects.filter(
            store=store,
            product_id=product_id,
            **customer_id
        ).delete()
        
        wishlist_count = StoreWishlist.objects.filter(store=store, **customer_id).count()
        
        return Response({
            'message': 'Product removed from wishlist',
            'product_id': str(product_id),
            'wishlist_count': wishlist_count
        })
    
    @action(detail=False, methods=['post'])
    def toggle(self, request, store_slug=None):
        """Toggle a product in the wishlist."""
        store = self.get_store(store_slug)
        customer_id = self._get_customer_id(request)
        
        if not customer_id:
            return Response(
                {'error': 'Authentication required or customer_phone/email needed'},
                status=status.HTTP_401_UNAUTHORIZED
            )
        
        serializer = WishlistAddRemoveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        product_id = serializer.validated_data['product_id']
        product = get_object_or_404(StoreProduct, id=product_id, store=store, status='active')
        
        wishlist_item = StoreWishlist.objects.filter(
            store=store,
            product=product,
            **customer_id
        ).first()
        
        if wishlist_item:
            wishlist_item.delete()
            added = False
        else:
            StoreWishlist.objects.create(
                store=store,
                product=product,
                **customer_id
            )
            added = True
        
        wishlist_count = StoreWishlist.objects.filter(store=store, **customer_id).count()
        
        return Response({
            'message': 'Product added to wishlist' if added else 'Product removed from wishlist',
            'product_id': str(product_id),
            'in_wishlist': added,
            'wishlist_count': wishlist_count
        })


class MyAddressViewSet(viewsets.ModelViewSet):
    """CRUD de endereços salvos do cliente logado."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = None  # set in __init__
    lookup_field = 'id'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.users.serializers import UserAddressSerializer
        self.serializer_class = UserAddressSerializer

    def get_store_slug(self):
        """Extract store slug from request path or kwargs."""
        # When used via include(store_frontend_patterns), Django injects store_slug into kwargs
        if 'store_slug' in self.kwargs:
            return self.kwargs['store_slug']

        # Fallback: extract from URL path
        path_parts = self.request.path.split('/')
        if len(path_parts) > 4 and path_parts[3]:
            return path_parts[3]

        return None

    def get_store(self):
        """Get store by slug from request."""
        store_slug = self.get_store_slug()
        if not store_slug:
            raise get_object_or_404(Store, slug=None)
        return get_object_or_404(Store, slug=store_slug)

    def _get_unified_user(self, create=False):
        """UnifiedUser do usuário logado (related_name correto: unified_profile).

        Com create=True, resolve/cria pelo telefone verificado (mesmo elo da
        fidelidade) e vincula o django_user.
        """
        user = self.request.user
        unified_user = getattr(user, 'unified_profile', None)
        if unified_user:
            return unified_user
        from apps.users.models import UnifiedUser
        unified_user = UnifiedUser.objects.filter(django_user=user).first()
        if unified_user or not create:
            return unified_user
        from apps.stores.api.views.loyalty_views import _user_phone
        phone = _user_phone(user)
        if not phone:
            return None
        from apps.users.services import UnifiedUserService
        unified_user, _ = UnifiedUserService.get_or_create_by_phone(phone)
        if unified_user and not unified_user.django_user_id:
            unified_user.django_user = user
            unified_user.save(update_fields=['django_user'])
        return unified_user

    def _seed_from_orders(self, store, unified_user):
        """Semeia UserAddress a partir dos delivery_address estruturados dos
        pedidos recentes do usuário (por customer OU pelo telefone verificado
        da sessão) quando a lista está vazia."""
        from django.db.models import Q
        from apps.stores.api.views.loyalty_views import _user_phone, LoyaltyGuestStatusView

        if UserAddress.objects.filter(unified_user=unified_user, tenant=store).exists():
            return
        cond = Q(customer=self.request.user)
        phone = _user_phone(self.request.user)
        if phone:
            variants = LoyaltyGuestStatusView._build_phone_variants(phone)
            cond = cond | Q(customer_phone__in=variants)
        orders = (StoreOrder.objects.filter(store=store).filter(cond)
                  .exclude(delivery_address={}).order_by('-created_at')[:10])
        seen = set()
        created = 0
        for order in orders:
            addr = order.delivery_address or {}
            street = str(addr.get('street') or '').strip()
            if not street:
                continue
            key = (street.lower(), str(addr.get('number') or '').strip().lower())
            if key in seen:
                continue
            seen.add(key)
            # lat/lng do pedido (quando o checkout/bot gravou) alimentam as
            # colunas geo do UserAddress — antes ficavam sempre vazias e o
            # mapa de calor perdia esses pontos.
            lat, lng = addr.get('lat'), addr.get('lng')
            has_coords = isinstance(lat, (int, float)) and isinstance(lng, (int, float))
            UserAddress.objects.create(
                unified_user=unified_user,
                tenant=store,
                label='Entrega',
                street=street[:255],
                number=str(addr.get('number') or '')[:20],
                neighborhood=str(addr.get('neighborhood') or '')[:100],
                city=str(addr.get('city') or '')[:100],
                state=str(addr.get('state') or '')[:2],
                zip_code=str(addr.get('zip_code') or '')[:10],
                lat=lat if has_coords else None,
                lng=lng if has_coords else None,
                is_default=created == 0,
            )
            created += 1
            if created >= 3:
                break

    def list(self, request, *args, **kwargs):
        try:
            unified_user = self._get_unified_user(create=True)
            if unified_user:
                self._seed_from_orders(self.get_store(), unified_user)
        except Exception:
            logger.warning('Falha ao semear endereços do usuário %s', request.user.id, exc_info=True)
        return super().list(request, *args, **kwargs)

    def get_queryset(self):
        """Retorna endereços do usuário logado para a loja atual."""
        store = self.get_store()
        unified_user = self._get_unified_user()
        if not unified_user:
            return UserAddress.objects.none()

        return UserAddress.objects.filter(
            unified_user=unified_user,
            tenant=store
        ).order_by('-is_default', '-created_at')

    def perform_create(self, serializer):
        """Criar endereço vinculando ao usuário e loja."""
        store = self.get_store()
        unified_user = self._get_unified_user(create=True)
        serializer.save(unified_user=unified_user, tenant=store)

    @action(detail=True, methods=['patch'])
    def set_default(self, request, *args, **kwargs):
        """Marcar endereço como padrão."""
        address = self.get_object()

        # Desmarcar outros como padrão para o mesmo usuário/loja
        UserAddress.objects.filter(
            unified_user=address.unified_user,
            tenant=address.tenant,
            is_default=True
        ).exclude(id=address.id).update(is_default=False)

        # Marcar este como padrão
        address.is_default = True
        address.save(update_fields=['is_default', 'updated_at'])

        serializer = self.get_serializer(address)
        return Response(serializer.data)


class StoreSharedLocationView(APIView):
    """Última localização (pin) que o cliente enviou no WhatsApp.

    O cliente manda a localização no chat; o pino fica salvo em
    Message.content{latitude,longitude}. Este endpoint devolve a mais recente
    para o operador reusar no cálculo de rota e na criação de pedido (PDV e
    Ferramentas do inbox) sem redigitar nem depender de geocodificar texto.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, store_slug):
        from apps.stores.models import Store
        from apps.core.permissions import user_can_access_store

        store = Store.objects.filter(slug=store_slug).first() or Store.objects.filter(id=store_slug).first()
        if not store:
            return Response({'error': 'Loja não encontrada.'}, status=status.HTTP_404_NOT_FOUND)
        if not user_can_access_store(request.user, store):
            return Response({'error': 'Sem acesso a esta loja.'}, status=status.HTTP_403_FORBIDDEN)

        account = store.get_whatsapp_account()
        if not account:
            return Response({'location': None})

        from apps.whatsapp.models import Message
        qs = Message.objects.filter(
            conversation__account=account,
            direction='inbound',
            message_type='location',
        )
        conv_id = request.query_params.get('conversation')
        phone = request.query_params.get('phone')
        if conv_id:
            qs = qs.filter(conversation_id=conv_id)
        elif phone:
            # endswith nos últimos 10 dígitos (DDD+número) tolera o país (55...)
            # divergir entre o telefone do cadastro e o phone_number da conversa.
            tail = ''.join(c for c in str(phone) if c.isdigit())[-10:]
            if not tail:
                return Response({'error': 'Telefone inválido.'}, status=status.HTTP_400_BAD_REQUEST)
            qs = qs.filter(conversation__phone_number__endswith=tail)
        else:
            return Response({'error': 'Informe conversation ou phone.'}, status=status.HTTP_400_BAD_REQUEST)

        msg = qs.order_by('-created_at').first()
        if not msg:
            return Response({'location': None})
        c = msg.content if isinstance(msg.content, dict) else {}
        # O webhook salva aninhado: {"location": {"latitude", "longitude", ...}}.
        loc = c.get('location') if isinstance(c.get('location'), dict) else c
        lat, lng = loc.get('latitude'), loc.get('longitude')
        if lat is None or lng is None:
            return Response({'location': None})
        # O WhatsApp manda só a coordenada: o endereço legível sai daqui, para o
        # pedido não ficar "Localização enviada (-10.18, -48.32)" (02/10).
        from apps.stores.services.localizacao_do_whatsapp import endereco_da_localizacao
        dados = endereco_da_localizacao(loc)
        dados['shared_at'] = msg.created_at.isoformat()
        return Response({'location': dados})
