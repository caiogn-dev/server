"""
URL configuration for the stores app.
Unified API for all stores including cart, checkout, catalog, maps, and webhooks.

This is the UNIFIED e-commerce API that all frontends should use.
All frontends must use /api/v1/stores/{store_slug}/ endpoints.
"""
from .api.minhas_marcas_views import MinhasMarcasView
from .api.grupo_views import NumerosDoGrupoView
from .api.metas_views import MetasView
from .api.marcas_do_delivery_views import MarcaDoDeliveryView, MarcasDoDeliveryView, SugestoesDeMarcasView
from django.urls import path, include, re_path
from rest_framework.routers import DefaultRouter
from rest_framework_nested import routers as nested_routers

from .api.views.recuperacao_views import RecuperacaoDeVendasView
from .api.views.operacao_views import (
    EntregadorDoPedidoView, EntregadorView, EnviarAoEntregadorView, EntregadoresView, MelhorarDescricaoView,
    RankingDaOperacaoView, SugestaoDeCombosView,
)
from .api.views.lote_views import StoreLoteViewSet
from .api.views.cartoes_views import CartoesDoClienteView, CartaoDoClienteView
from .api.views.comanda_views import ComandaImprimirTesteView, ComandaImprimirView, ComandaLayoutView, ComandaPreviaView
from .api.views.informativos_views import InformativosView, InformativoView, InformativoImagemView
from .api.views.exibicao_views import ExibicaoDoCardapioView
from .api.views.roleta_views import (
    RoletaGirarView, RoletaPainelView, RoletaResultadosView, RoletaSugestoesView, RoletaVistaView,
)
from .api.views import (
    StoreViewSet, StoreIntegrationViewSet, StoreWebhookViewSet,
    StoreCategoryViewSet, StoreProductViewSet, StoreProductVariantViewSet,
    StoreOrderViewSet, StoreCustomerViewSet,
    StorePrintAgentViewSet, StorePrintJobViewSet,
    # Unified storefront views
    StoreCartViewSet, StoreCheckoutView, StoreDeliveryFeeView,
    StoreSharedLocationView,
    StoreCouponValidateView, StoreCatalogView, StorePublicView,
    StoreAppConfigView, CieloSopTokenView, StoreCustomerProfileView, TemplateCatalogView,
    StoreComboViewSet, StoreProductTypeViewSet,
    # Coupon and Delivery Zone views
    StoreCouponViewSet, StoreDeliveryZoneViewSet,
    # Bio link views (Link na Bio)
    BioLinkViewSet,
    # Wishlist views
    StoreWishlistViewSet,
    # Combo views
    AddComboToCartView,
    # Customer address management
    MyAddressViewSet,
    # Admin views for full CRUD
    StoreProductTypeAdminViewSet,
    PrintAgentHeartbeatView, PrintAgentClaimNextJobView,
    PrintAgentCompleteJobView, PrintAgentFailJobView, PrintAgentWatchJobsView,
)

# Wrapper functions to pass store_slug to viewset kwargs
def store_orders_list(request, store_slug):
    """Wrapper to inject store_slug as store_pk for order list/create."""
    # Inject into resolver_match.kwargs so viewset can access it
    if request.resolver_match:
        request.resolver_match.kwargs['store_pk'] = store_slug

    view = StoreOrderViewSet.as_view({'get': 'list', 'post': 'create'})
    return view(request, store_pk=store_slug)

def store_order_detail(request, store_slug, pk):
    """Wrapper to inject store_slug as store_pk for order detail."""
    if request.resolver_match:
        request.resolver_match.kwargs['store_pk'] = store_slug
        request.resolver_match.kwargs['pk'] = pk

    view = StoreOrderViewSet.as_view({
        'get': 'retrieve',
        'patch': 'partial_update',
        'put': 'update',
        'delete': 'destroy',
    })
    return view(request, store_pk=store_slug, pk=pk)

def store_order_adjust(request, store_slug, pk):
    """Wrapper para POST /orders/{pk}/adjust/ — injeta store_slug como store_pk."""
    if request.resolver_match:
        request.resolver_match.kwargs['store_pk'] = store_slug
        request.resolver_match.kwargs['pk'] = pk

    view = StoreOrderViewSet.as_view({'post': 'adjust'})
    return view(request, store_pk=store_slug, pk=pk)

def store_order_generate_payment(request, store_slug, pk):
    """Wrapper para POST /orders/{pk}/generate_payment/ — injeta store_slug."""
    if request.resolver_match:
        request.resolver_match.kwargs['store_pk'] = store_slug
        request.resolver_match.kwargs['pk'] = pk

    view = StoreOrderViewSet.as_view({'post': 'generate_payment'})
    return view(request, store_pk=store_slug, pk=pk)

def store_order_cancel(request, store_slug, pk):
    """Wrapper para POST /orders/{pk}/cancel/ — injeta store_slug como store_pk."""
    if request.resolver_match:
        request.resolver_match.kwargs['store_pk'] = store_slug
        request.resolver_match.kwargs['pk'] = pk

    view = StoreOrderViewSet.as_view({'post': 'cancel'})
    return view(request, store_pk=store_slug, pk=pk)

def store_order_registrar_pagamento(request, store_slug, pk):
    """Wrapper para POST /orders/{pk}/registrar-pagamento/ — injeta store_slug."""
    if request.resolver_match:
        request.resolver_match.kwargs['store_pk'] = store_slug
        request.resolver_match.kwargs['pk'] = pk

    view = StoreOrderViewSet.as_view({'post': 'registrar_pagamento'})
    return view(request, store_pk=store_slug, pk=pk)


def store_order_desfazer_pagamento(request, store_slug, pk):
    """Wrapper para POST /orders/{pk}/desfazer-pagamento/ — injeta store_slug."""
    if request.resolver_match:
        request.resolver_match.kwargs['store_pk'] = store_slug
        request.resolver_match.kwargs['pk'] = pk

    view = StoreOrderViewSet.as_view({'post': 'desfazer_pagamento'})
    return view(request, store_pk=store_slug, pk=pk)


def store_order_mark_paid(request, store_slug, pk):
    """Wrapper para POST /orders/{pk}/mark_paid/ — injeta store_slug como store_pk."""
    if request.resolver_match:
        request.resolver_match.kwargs['store_pk'] = store_slug
        request.resolver_match.kwargs['pk'] = pk

    view = StoreOrderViewSet.as_view({'post': 'mark_paid'})
    return view(request, store_pk=store_slug, pk=pk)

def store_order_emit_nfce(request, store_slug, pk):
    """Wrapper para POST /orders/{pk}/emit_nfce/ — injeta store_slug."""
    if request.resolver_match:
        request.resolver_match.kwargs['store_pk'] = store_slug
        request.resolver_match.kwargs['pk'] = pk

    view = StoreOrderViewSet.as_view({'post': 'emit_nfce'})
    return view(request, store_pk=store_slug, pk=pk)

def store_order_nfce(request, store_slug, pk):
    """Wrapper para GET /orders/{pk}/nfce/ — injeta store_slug."""
    if request.resolver_match:
        request.resolver_match.kwargs['store_pk'] = store_slug
        request.resolver_match.kwargs['pk'] = pk

    view = StoreOrderViewSet.as_view({'get': 'nfce'})
    return view(request, store_pk=store_slug, pk=pk)

def store_order_cancel_nfce(request, store_slug, pk):
    """Wrapper para POST /orders/{pk}/cancel_nfce/ — injeta store_slug."""
    if request.resolver_match:
        request.resolver_match.kwargs['store_pk'] = store_slug
        request.resolver_match.kwargs['pk'] = pk

    view = StoreOrderViewSet.as_view({'post': 'cancel_nfce'})
    return view(request, store_pk=store_slug, pk=pk)

def my_addresses_list(request, store_slug):
    """Wrapper to inject store_slug for address list/create."""
    if request.resolver_match:
        request.resolver_match.kwargs['store_slug'] = store_slug

    view = MyAddressViewSet.as_view({'get': 'list', 'post': 'create'})
    return view(request, store_slug=store_slug)

def my_addresses_detail(request, store_slug, id):
    """Wrapper to inject store_slug for address detail."""
    if request.resolver_match:
        request.resolver_match.kwargs['store_slug'] = store_slug
        request.resolver_match.kwargs['id'] = id

    view = MyAddressViewSet.as_view({
        'get': 'retrieve',
        'patch': 'partial_update',
        'delete': 'destroy',
    })
    return view(request, store_slug=store_slug, id=id)

def my_addresses_set_default(request, store_slug, id):
    """Wrapper to inject store_slug for set-default action."""
    if request.resolver_match:
        request.resolver_match.kwargs['store_slug'] = store_slug
        request.resolver_match.kwargs['id'] = id

    view = MyAddressViewSet.as_view({'patch': 'set_default'})
    return view(request, store_slug=store_slug, id=id)

from .api.webhooks import (
    MercadoPagoWebhookView, PaymentStatusView, OrderByTokenView,
    CustomerOrdersView, CustomerOrderDetailView, GuestOrdersView, OrderWhatsAppView,
    OrderReceiptView,
)
from .api.views.review_views import OrderReviewByTokenView, StoreReviewListView, StoreReviewResumoView
from .api.views.subscription_views import (
    StoreSubscribeView,
    StoreSubscriptionDetailView,
    StoreSubscriptionCancelView,
    StoreSubscriptionChangePlanView,
    StoreSubscriptionAdicionaisView,
    StoreInvoiceListView,
    StoreInvoiceCurrentView,
)
from .api.views.product_views import ImportarCardapioView
from .api.views.onboarding_views import StoreOnboardingChecklistView, StoreOnboardingSeenView
from .api.views.salada_salva_views import SaladaSalvaDetalheView, SaladasSalvasView
from .api.views.cash_views import CashOpenView, CashCurrentView, CashMovementView, CashCloseView
from .api.maps_views import (
    StoreGeocodeView, StoreReverseGeocodeView, StoreRouteView,
    StoreValidateDeliveryView, StoreDeliveryZonesView, StoreAutosuggestView, PontoDoLinkView
)
from .api.ai_insights_views import AIConversationInsightsView, AIDailySummaryView
from .api.vigias_views import (
    VigiaAvisosView, VigiaAvisoUtilView, VigiaModeloView, VigiaPreviaView, VigiasView, VigiaTesteView,
)
from .api.export_views import (
    OrdersExportView, RevenueReportView, ProductsReportView,
    StockReportView, CustomersReportView, StoreDashboardStatsView,
    SaladasReportView, CustomerInsightsReportView,
)
from .api.exports_views import (
    VendasPorItemExportView, FaturamentoExportView, CardapioPdfView,
)
from .api.analytics_views import (
    HeatmapReportView, CarrinhosAbandonadosView, AbcReportView, ChannelsReportView, GeographyReportView,
    SlaReportView, FinanceReportView, RfmReportView, BotFunnelReportView,
    ReviewsReportView, CouponsReportView, BasketReportView,
    CancellationsReportView, SchedulingReportView, CashHistoryReportView,
    StaffReportView, OverviewReportView, MenuMatrixReportView, CohortReportView,
    StoreScoreView,
)
from .api.repasse_99_views import ImportarExtrato99View
from .api.entrega_ifood_views import (
    EntregaIfoodCancelarView, EntregaIfoodChamarView, EntregaIfoodEnderecoView, EntregaIfoodMotivosView,
    EntregaIfoodView,
    PedidoIfoodCancelarView, PedidoIfoodMotivosView, PedidoIfoodNegociacaoView,
)
from .api.integracoes_views import (
    IfoodConfigView, IfoodDesconectarView, IntegracoesDaLojaView, LojaNoIfoodHorariosView,
    LojaNoIfoodPausarView, LojaNoIfoodRedeView, LojaNoIfoodRetomarView, LojaNoIfoodView,
    IfoodMerchantsDoWidgetView,
)
from .api.payment_views import (
    StorePaymentViewSet, StorePaymentGatewayViewSet, StorePaymentWebhookEventViewSet
)
from .api.views.plano_views import (
    PlanoAssinanteAjusteView, PlanoAssinantesView, PlanoCompraView, PlanosView,
)
from .api.views.casa_views import CasaCheckoutView, CasaPagamentoView, CasaView
from .api.views.loyalty_views import (
    LoyaltyResgateManualView, LoyaltyImpactoView,
    LoyaltyStatusView, LoyaltyRedeemCheckView, LoyaltyAccountsView,
    LoyaltyGuestStatusView, ConquistasView, CashbackResumoView, CashbackSaldoView,
    CarteiraView, CarteiraCompraView, CashbackAjusteView, CashbackExtratoView, IndicacoesView,
)
from .api.views.crm_views import (
    CustomerSearchView,
    CustomerAddressViewSet,
    TeamMemberViewSet,
    places_search_view,
)

# Orders app routes (Uber delivery integration)
from apps.orders.urls import urlpatterns as orders_urlpatterns


# Main router for admin/management endpoints
router = DefaultRouter()
router.register(r'stores', StoreViewSet, basename='store')
router.register(r'integrations', StoreIntegrationViewSet, basename='integration')
router.register(r'webhooks', StoreWebhookViewSet, basename='webhook')
router.register(r'categories', StoreCategoryViewSet, basename='category')
router.register(r'products', StoreProductViewSet, basename='product')
router.register(r'variants', StoreProductVariantViewSet, basename='variant')
router.register(r'orders', StoreOrderViewSet, basename='order')
router.register(r'customers', StoreCustomerViewSet, basename='customer')
router.register(r'combos', StoreComboViewSet, basename='combo')
router.register(r'product-types', StoreProductTypeViewSet, basename='product-type')
router.register(r'coupons', StoreCouponViewSet, basename='coupon')
router.register(r'bio-links', BioLinkViewSet, basename='bio-link')
router.register(r'delivery-zones', StoreDeliveryZoneViewSet, basename='delivery-zone')
router.register(r'print-agents', StorePrintAgentViewSet, basename='print-agent')
router.register(r'print-jobs', StorePrintJobViewSet, basename='print-job')
router.register(r'lotes', StoreLoteViewSet, basename='lote')
# Admin viewset for product types (full CRUD)
router.register(r'admin/product-types', StoreProductTypeAdminViewSet, basename='admin-product-type')

# Payment routers
payment_router = DefaultRouter()
payment_router.register(r'', StorePaymentViewSet, basename='payment')

gateway_router = DefaultRouter()
gateway_router.register(r'', StorePaymentGatewayViewSet, basename='payment-gateway')

webhook_event_router = DefaultRouter()
webhook_event_router.register(r'', StorePaymentWebhookEventViewSet, basename='payment-webhook-event')

# Nested routers for store-specific resources
stores_router = nested_routers.NestedDefaultRouter(router, r'stores', lookup='store')
stores_router.register(r'integrations', StoreIntegrationViewSet, basename='store-integrations')
stores_router.register(r'webhooks', StoreWebhookViewSet, basename='store-webhooks')
stores_router.register(r'categories', StoreCategoryViewSet, basename='store-categories')
stores_router.register(r'products', StoreProductViewSet, basename='store-products')
stores_router.register(r'combos', StoreComboViewSet, basename='store-combos')
stores_router.register(r'orders', StoreOrderViewSet, basename='store-orders')
stores_router.register(r'customers', StoreCustomerViewSet, basename='store-customers')
stores_router.register(r'print-agents', StorePrintAgentViewSet, basename='store-print-agents')
stores_router.register(r'print-jobs', StorePrintJobViewSet, basename='store-print-jobs')

# Nested router for product variants
products_router = nested_routers.NestedDefaultRouter(router, r'products', lookup='product')
products_router.register(r'variants', StoreProductVariantViewSet, basename='product-variants')

store_frontend_patterns = [
    path('', StorePublicView.as_view(), name='store-public'),
    path('recuperacao/', RecuperacaoDeVendasView.as_view(), name='store-recuperacao'),
    path('entregadores/', EntregadoresView.as_view(), name='store-entregadores'),
    # Módulo de entregas (rotas da casa, 09/12)
    path('', include('apps.entregas.urls_loja')),
    path('entregadores/<uuid:pk>/', EntregadorView.as_view(), name='store-entregador'),
    path('pedidos/<uuid:pk>/entregador/', EntregadorDoPedidoView.as_view(), name='store-pedido-entregador'),
    path('pedidos/<uuid:pk>/entregador/enviar/', EnviarAoEntregadorView.as_view(), name='store-pedido-entregador-enviar'),
    path('ranking/', RankingDaOperacaoView.as_view(), name='store-ranking'),
    # Layout da comanda montada no servidor (docs/comanda-no-servidor.md §4)
    path('comanda/layout/', ComandaLayoutView.as_view(), name='store-comanda-layout'),
    path('comanda/previa/', ComandaPreviaView.as_view(), name='store-comanda-previa'),
    path('comanda/imprimir/', ComandaImprimirView.as_view(), name='store-comanda-imprimir'),
    path('comanda/imprimir-teste/', ComandaImprimirTesteView.as_view(), name='store-comanda-imprimir-teste'),
    path('produtos/melhorar-descricao/', MelhorarDescricaoView.as_view(), name='store-melhorar-descricao'),
    path('sugestao-de-combos/', SugestaoDeCombosView.as_view(), name='store-sugestao-de-combos'),
    path('reviews/', StoreReviewListView.as_view(), name='store-reviews'),
    path('reviews/resumo/', StoreReviewResumoView.as_view(), name='store-reviews-resumo'),
    # Caixa (PDV)
    path('cash/open/', CashOpenView.as_view(), name='store-cash-open'),
    path('cash/current/', CashCurrentView.as_view(), name='store-cash-current'),
    path('cash/movement/', CashMovementView.as_view(), name='store-cash-movement'),
    path('cash/close/', CashCloseView.as_view(), name='store-cash-close'),
    path('app-config/', StoreAppConfigView.as_view(), name='store-app-config'),
    path('voucher/cielo/sop-token/', CieloSopTokenView.as_view(), name='store-cielo-sop-token'),
    path('catalog/', StoreCatalogView.as_view(), name='store-catalog'),
    path('customer/profile/', StoreCustomerProfileView.as_view(), name='store-customer-profile'),
    path('customer/cartoes/', CartoesDoClienteView.as_view(), name='store-customer-cartoes'),
    path('customer/cartoes/<str:card_id>/', CartaoDoClienteView.as_view(), name='store-customer-cartao'),
    path('cart/', StoreCartViewSet.as_view({'get': 'get_cart_by_store'}), name='store-cart'),
    path('cart/add/', StoreCartViewSet.as_view({'post': 'add_item'}), name='store-cart-add'),
    path('cart/contato/', StoreCartViewSet.as_view({'post': 'contato'}), name='store-cart-contato'),
    path('cart/add-combo/', AddComboToCartView.as_view(), name='add-combo-to-cart'),
    path('cart/item/<uuid:item_id>/', StoreCartViewSet.as_view({
        'patch': 'update_item',
        'delete': 'remove_item',
    }), name='store-cart-item'),
    path('cart/clear/', StoreCartViewSet.as_view({'delete': 'clear_cart'}), name='store-cart-clear'),
    path('checkout/', StoreCheckoutView.as_view(), name='store-checkout'),
    path('delivery-fee/', StoreDeliveryFeeView.as_view(), name='store-delivery-fee'),
    # Roleta de descontos (11/12)
    path('roleta/girar/', RoletaGirarView.as_view(), name='store-roleta-girar'),
    path('roleta/vista/', RoletaVistaView.as_view(), name='store-roleta-vista'),
    path('roleta/', RoletaPainelView.as_view(), name='store-roleta'),
    path('roleta/sugestoes/', RoletaSugestoesView.as_view(), name='store-roleta-sugestoes'),
    path('roleta/resultados/', RoletaResultadosView.as_view(), name='store-roleta-resultados'),
    path('shared-location/', StoreSharedLocationView.as_view(), name='store-shared-location'),
    path('subscribe/', StoreSubscribeView.as_view(), name='store-subscribe'),
    path('subscription/', StoreSubscriptionDetailView.as_view(), name='store-subscription-detail'),
    path('subscription/cancel/', StoreSubscriptionCancelView.as_view(), name='store-subscription-cancel'),
    path('subscription/change-plan/', StoreSubscriptionChangePlanView.as_view(), name='store-subscription-change-plan'),
    path('subscription/adicionais/', StoreSubscriptionAdicionaisView.as_view(), name='store-subscription-adicionais'),
    path('invoices/', StoreInvoiceListView.as_view(), name='store-invoice-list'),
    path('invoices/current/', StoreInvoiceCurrentView.as_view(), name='store-invoice-current'),
    path('produtos/importar/', ImportarCardapioView.as_view(), name='importar-cardapio'),
    path('onboarding/checklist/', StoreOnboardingChecklistView.as_view(), name='store-onboarding-checklist'),
    path('onboarding/seen/', StoreOnboardingSeenView.as_view(), name='store-onboarding-seen'),
    path('validate-coupon/', StoreCouponValidateView.as_view(), name='store-validate-coupon'),
    path('saladas/', SaladasSalvasView.as_view(), name='store-saladas-salvas'),
    path('saladas/<uuid:pk>/', SaladaSalvaDetalheView.as_view(), name='store-salada-salva'),
    path('wishlist/', StoreWishlistViewSet.as_view({'get': 'list'}), name='store-wishlist'),
    path('wishlist/add/', StoreWishlistViewSet.as_view({'post': 'add'}), name='store-wishlist-add'),
    path('wishlist/remove/', StoreWishlistViewSet.as_view({'post': 'remove'}), name='store-wishlist-remove'),
    path('wishlist/toggle/', StoreWishlistViewSet.as_view({'post': 'toggle'}), name='store-wishlist-toggle'),
    path('route/', StoreRouteView.as_view(), name='store-route'),
    path('validate-delivery/', StoreValidateDeliveryView.as_view(), name='store-validate-delivery'),
    path('delivery-zones/', StoreDeliveryZonesView.as_view(), name='store-delivery-zones'),
    path('autosuggest/', StoreAutosuggestView.as_view(), name='store-autosuggest'),
    path('ponto-do-link/', PontoDoLinkView.as_view(), name='store-ponto-do-link'),
    path('webhooks/mercadopago/', MercadoPagoWebhookView.as_view(), name='store-webhook-mercadopago'),
    path('loyalty/', LoyaltyStatusView.as_view(), name='store-loyalty-status'),
    path('loyalty/redeem-check/', LoyaltyRedeemCheckView.as_view(), name='store-loyalty-redeem-check'),
    path('loyalty/accounts/', LoyaltyAccountsView.as_view(), name='store-loyalty-accounts'),
    path('loyalty/impacto/', LoyaltyImpactoView.as_view(), name='store-loyalty-impacto'),
    path('loyalty/accounts/<int:user_id>/resgatar/', LoyaltyResgateManualView.as_view(),
         name='store-loyalty-resgate-manual'),
    path('cashback/', CashbackResumoView.as_view(), name='store-cashback-resumo'),
    path('cashback/saldo/', CashbackSaldoView.as_view(), name='store-cashback-saldo'),
    path('cashback/extrato/', CashbackExtratoView.as_view(), name='store-cashback-extrato'),
    path('cashback/ajustar/', CashbackAjusteView.as_view(), name='store-cashback-ajustar'),
    path('carteira/', CarteiraView.as_view(), name='store-carteira'),
    path('indicacoes/', IndicacoesView.as_view(), name='store-indicacoes'),
    path('carteira/comprar/', CarteiraCompraView.as_view(), name='store-carteira-comprar'),
    path('planos/', PlanosView.as_view(), name='store-planos'),
    path('planos/comprar/', PlanoCompraView.as_view(), name='store-planos-comprar'),
    path('casa/', CasaView.as_view(), name='store-casa'),
    path('casa/checkout/', CasaCheckoutView.as_view(), name='store-casa-checkout'),
    path('casa/pagamento/<str:casa_id>/', CasaPagamentoView.as_view(), name='store-casa-pagamento'),
    path('planos/assinantes/', PlanoAssinantesView.as_view(), name='store-planos-assinantes'),
    path('planos/assinantes/<uuid:plano_id>/', PlanoAssinanteAjusteView.as_view(),
         name='store-planos-assinante-ajuste'),
    path('conquistas/', ConquistasView.as_view(), name='store-conquistas'),
    path('loyalty/guest-status/', LoyaltyGuestStatusView.as_view(), name='store-loyalty-guest-status'),

    # Histórico do cliente guest por telefone (sem login) — mesma decisão do loyalty/guest-status
    re_path(r'^customer/guest-orders/$', GuestOrdersView.as_view(), name='store-guest-orders'),

    # Customer-facing address management — using re_path to capture store_slug from parent include()
    re_path(r'^customer/my-addresses/$', my_addresses_list, name='my-addresses'),
    re_path(r'^customer/my-addresses/(?P<id>[0-9a-f\-]+)/$', my_addresses_detail, name='my-address-detail'),
    re_path(r'^customer/my-addresses/(?P<id>[0-9a-f\-]+)/set-default/$', my_addresses_set_default, name='my-address-set-default'),

    # Orders CRUD (for slug-based access)
    # Wrapper injects store_slug as store_pk for viewset kwargs
    path('orders/', store_orders_list, name='store-orders-list'),
    path('orders/<uuid:pk>/', store_order_detail, name='store-order-detail'),
    path('orders/<uuid:pk>/adjust/', store_order_adjust, name='store-order-adjust'),
    path('orders/<uuid:pk>/cancel/', store_order_cancel, name='store-order-cancel'),
    path('orders/<uuid:pk>/mark_paid/', store_order_mark_paid, name='store-order-mark-paid'),
    path('orders/<uuid:pk>/registrar-pagamento/', store_order_registrar_pagamento,
         name='store-order-registrar-pagamento'),
    path('orders/<uuid:pk>/desfazer-pagamento/', store_order_desfazer_pagamento,
         name='store-order-desfazer-pagamento'),
    path('orders/<uuid:pk>/generate_payment/', store_order_generate_payment, name='store-order-generate-payment'),
    path('orders/<uuid:pk>/emit_nfce/', store_order_emit_nfce, name='store-order-emit-nfce'),
    path('orders/<uuid:pk>/nfce/', store_order_nfce, name='store-order-nfce'),
    path('orders/<uuid:pk>/cancel_nfce/', store_order_cancel_nfce, name='store-order-cancel-nfce'),

    # Página de Notas fiscais do painel (lista, emissão manual, destinatários)
    path('fiscal/', include('apps.fiscal.urls')),

    # CRM
    path('crm/customers/search/', CustomerSearchView.as_view(), name='store-crm-customer-search'),
    path('crm/customers/<uuid:user_id>/addresses/', CustomerAddressViewSet.as_view({
        'get': 'list',
        'post': 'create',
    }), name='store-crm-customer-addresses'),
    path('crm/customers/<uuid:user_id>/addresses/<uuid:pk>/', CustomerAddressViewSet.as_view({
        'get': 'retrieve',
        'patch': 'partial_update',
        'put': 'update',
        'delete': 'destroy',
    }), name='store-crm-customer-address-detail'),

    # Team
    path('team/', TeamMemberViewSet.as_view({
        'get': 'list',
        'post': 'create',
    }), name='store-team-list'),
    path('team/<uuid:pk>/', TeamMemberViewSet.as_view({
        'get': 'retrieve',
        'patch': 'partial_update',
        'put': 'update',
        'delete': 'destroy',
    }), name='store-team-detail'),
]
app_name = 'stores'

urlpatterns = [
    # Catálogo de templates de cardápio — a fonte para o painel (público: a
    # tela de aparência carrega antes de qualquer escolha de loja).
    path('templates/', TemplateCatalogView.as_view(), name='template-catalog'),
    # Informativos (avisos no cardápio) — antes das rotas por loja.
    path('exibicao-do-cardapio/', ExibicaoDoCardapioView.as_view(), name='exibicao-do-cardapio'),
    path('informativos/', InformativosView.as_view(), name='informativos'),
    path('informativos/<str:informativo_id>/', InformativoView.as_view(), name='informativo'),
    path('informativos/<str:informativo_id>/imagem/', InformativoImagemView.as_view(), name='informativo-imagem'),
    # ==========================================================================
    # ADMIN/MANAGEMENT ENDPOINTS (require auth)
    # ==========================================================================
    path('', include(router.urls)),
    path('', include(stores_router.urls)),
    path('', include(products_router.urls)),

    # Orders delivery (Uber integration)
    *orders_urlpatterns,

    # ==========================================================================
    # PAYMENT WEBHOOKS
    # ==========================================================================
    
    # Global webhook (finds store from order)
    path('webhooks/mercadopago/', MercadoPagoWebhookView.as_view(), name='webhook-mercadopago'),
    
    # Payment status check (requires token for security)
    path('orders/<str:order_id>/payment-status/', PaymentStatusView.as_view(), name='order-payment-status'),
    
    # SECURE: Get order by access token (public endpoint)
    path('orders/by-token/<str:access_token>/', OrderByTokenView.as_view(), name='order-by-token'),
    # Avaliação do pedido pelo cliente (público via token)
    path('orders/by-token/<str:access_token>/review/', OrderReviewByTokenView.as_view(), name='order-review-by-token'),
    
    # ==========================================================================
    # CUSTOMER ORDER ENDPOINTS (public/authenticated)
    # ==========================================================================
    
    # Customer orders list (requires auth)
    path('customer/orders/', CustomerOrdersView.as_view(), name='customer-orders'),
    # Flutter mobile: use this path with ?token= for unauthenticated customer detail
    path('customer/orders/<uuid:order_id>/', CustomerOrderDetailView.as_view(), name='customer-order-detail'),

    # WhatsApp confirmation link
    path('orders/<uuid:order_id>/entrega-ifood/', EntregaIfoodView.as_view(), name='entrega-ifood'),
    path('orders/<uuid:order_id>/ifood/motivos-cancelamento/', PedidoIfoodMotivosView.as_view(),
         name='pedido-ifood-motivos'),
    path('orders/<uuid:order_id>/ifood/cancelar/', PedidoIfoodCancelarView.as_view(), name='pedido-ifood-cancelar'),
    path('orders/<uuid:order_id>/ifood/negociacao/', PedidoIfoodNegociacaoView.as_view(),
         name='pedido-ifood-negociacao'),
    path('orders/<uuid:order_id>/entrega-ifood/chamar/', EntregaIfoodChamarView.as_view(), name='entrega-ifood-chamar'),
    path('orders/<uuid:order_id>/entrega-ifood/cancelar/', EntregaIfoodCancelarView.as_view(),
         name='entrega-ifood-cancelar'),
    path('orders/<uuid:order_id>/entrega-ifood/motivos-cancelamento/', EntregaIfoodMotivosView.as_view(),
         name='entrega-ifood-motivos'),
    path('orders/<uuid:order_id>/entrega-ifood/endereco/', EntregaIfoodEnderecoView.as_view(),
         name='entrega-ifood-endereco'),
    path('orders/<uuid:order_id>/whatsapp/', OrderWhatsAppView.as_view(), name='order-whatsapp'),
    path('orders/<uuid:order_id>/receipt/', OrderReceiptView.as_view(), name='order-receipt'),
    
    # ==========================================================================
    # REPORTS & EXPORT ENDPOINTS (require auth)
    # ==========================================================================
    
    # Insights de IA do painel (resumo diário + análise de conversas)
    path('ai/daily-summary/', AIDailySummaryView.as_view(), name='ai-daily-summary'),
    path('vigias/', VigiasView.as_view(), name='vigias'),
    path('vigias/avisos/', VigiaAvisosView.as_view(), name='vigias-avisos'),
    path('vigias/avisos/<uuid:aviso_id>/util/', VigiaAvisoUtilView.as_view(), name='vigias-aviso-util'),
    path('vigias/previa/', VigiaPreviaView.as_view(), name='vigias-previa'),
    path('vigias/teste/', VigiaTesteView.as_view(), name='vigias-teste'),
    path('vigias/modelo/', VigiaModeloView.as_view(), name='vigias-modelo'),
    path('ai/conversation-insights/', AIConversationInsightsView.as_view(), name='ai-conversation-insights'),

    # Export orders as CSV
    path('reports/orders/export/', OrdersExportView.as_view(), name='orders-export'),
    # Downloads novos: ?format=csv|xlsx nos dois primeiros.
    path('reports/items/export/', VendasPorItemExportView.as_view(), name='items-export'),
    path('reports/revenue/export/', FaturamentoExportView.as_view(), name='revenue-export'),
    path('catalog/pdf/', CardapioPdfView.as_view(), name='catalog-pdf'),
    
    # Revenue report (JSON)
    path('reports/revenue/', RevenueReportView.as_view(), name='revenue-report'),
    
    # Products performance report
    path('reports/products/', ProductsReportView.as_view(), name='products-report'),
    
    # Stock/inventory report
    path('reports/stock/', StockReportView.as_view(), name='stock-report'),
    
    # Customers report
    path('reports/customers/', CustomersReportView.as_view(), name='customers-report'),
    path('reports/customers-insights/', CustomerInsightsReportView.as_view(), name='customer-insights-report'),
    path('reports/saladas/', SaladasReportView.as_view(), name='saladas-report'),
    
    # Dashboard stats overview
    path('reports/dashboard/', StoreDashboardStatsView.as_view(), name='store-dashboard-stats'),

    # Analytics/BI Fase 1 (docs/PLANO_RELATORIOS_BI_2026-07-31.md)
    path('reports/heatmap/', HeatmapReportView.as_view(), name='heatmap-report'),
    path('reports/carrinhos-abandonados/', CarrinhosAbandonadosView.as_view(), name='carrinhos-abandonados-report'),
    path('reports/abc/', AbcReportView.as_view(), name='abc-report'),
    path('reports/channels/', ChannelsReportView.as_view(), name='channels-report'),
    path('reports/99food/extrato/', ImportarExtrato99View.as_view(), name='importar-extrato-99'),
    path('integracoes/', IntegracoesDaLojaView.as_view(), name='integracoes-da-loja'),
    path('integracoes/ifood/', IfoodConfigView.as_view(), name='ifood-config'),
    path('minhas-marcas/', MinhasMarcasView.as_view(), name='minhas-marcas'),
    path('grupo/numeros/', NumerosDoGrupoView.as_view(), name='grupo-numeros'),
    path('metas/', MetasView.as_view(), name='metas-do-mes'),
    path('marcas-do-delivery/', MarcasDoDeliveryView.as_view(), name='marcas-do-delivery'),
    path('marcas-do-delivery/sugestoes/', SugestoesDeMarcasView.as_view(), name='marcas-do-delivery-sugestoes'),
    path('marcas-do-delivery/<int:pk>/', MarcaDoDeliveryView.as_view(), name='marca-do-delivery'),
    path('integracoes/ifood/merchants/', IfoodMerchantsDoWidgetView.as_view(), name='ifood-merchants-widget'),
    path('integracoes/ifood/loja/', LojaNoIfoodView.as_view(), name='ifood-loja'),
    path('integracoes/ifood/loja/rede/', LojaNoIfoodRedeView.as_view(), name='ifood-loja-rede'),
    path('integracoes/ifood/loja/pausar/', LojaNoIfoodPausarView.as_view(), name='ifood-loja-pausar'),
    path('integracoes/ifood/loja/retomar/', LojaNoIfoodRetomarView.as_view(), name='ifood-loja-retomar'),
    path('integracoes/ifood/loja/horarios/', LojaNoIfoodHorariosView.as_view(), name='ifood-loja-horarios'),
    path('integracoes/ifood/desconectar/', IfoodDesconectarView.as_view(), name='ifood-desconectar'),
    path('reports/geography/', GeographyReportView.as_view(), name='geography-report'),
    path('reports/sla/', SlaReportView.as_view(), name='sla-report'),
    path('reports/finance/', FinanceReportView.as_view(), name='finance-report'),
    path('reports/rfm/', RfmReportView.as_view(), name='rfm-report'),
    path('reports/bot-funnel/', BotFunnelReportView.as_view(), name='bot-funnel-report'),
    path('reports/reviews/', ReviewsReportView.as_view(), name='reviews-report'),
    path('reports/coupons/', CouponsReportView.as_view(), name='coupons-report'),
    path('reports/basket/', BasketReportView.as_view(), name='basket-report'),
    path('reports/cancellations/', CancellationsReportView.as_view(), name='cancellations-report'),
    path('reports/scheduling/', SchedulingReportView.as_view(), name='scheduling-report'),
    path('reports/cash-history/', CashHistoryReportView.as_view(), name='cash-history-report'),
    path('reports/staff/', StaffReportView.as_view(), name='staff-report'),
    path('reports/overview/', OverviewReportView.as_view(), name='overview-report'),
    path('reports/menu-matrix/', MenuMatrixReportView.as_view(), name='menu-matrix-report'),
    path('reports/cohort/', CohortReportView.as_view(), name='cohort-report'),
    path('reports/store-score/', StoreScoreView.as_view(), name='store-score'),
    
    # ==========================================================================
    # PAYMENT ENDPOINTS (require auth)
    # ==========================================================================
    
    # Payments CRUD + actions
    # ORDEM IMPORTA: o router de pagamentos registra em r'' e cria a rota de
    # detalhe `payments/<pk>/`. Com ele na frente, `payments/gateways/` casava
    # como pagamento de id "gateways" e devolvia 404 — o CRUD de gateway existia
    # e era inalcançável, e por isso nenhuma loja jamais configurou a conta dela.
    path('payments/gateways/', include(gateway_router.urls)),
    path('payments/webhook-events/', include(webhook_event_router.urls)),

    path('payments/', include(payment_router.urls)),

    # ==========================================================================
    # LOCAL PRINT AGENT ENDPOINTS
    # ==========================================================================
    path('print/agent/heartbeat/', PrintAgentHeartbeatView.as_view(), name='print-agent-heartbeat'),
    path('print/agent/claim-next/', PrintAgentClaimNextJobView.as_view(), name='print-agent-claim-next'),
    path('print/agent/watch/', PrintAgentWatchJobsView.as_view(), name='print-agent-watch'),
    path('print/jobs/<uuid:job_id>/complete/', PrintAgentCompleteJobView.as_view(), name='print-job-complete'),
    path('print/jobs/<uuid:job_id>/fail/', PrintAgentFailJobView.as_view(), name='print-job-fail'),

    # ==========================================================================
    # ADMIN UTILITY ENDPOINTS
    # ==========================================================================
    path('admin/places-search/', places_search_view, name='admin-places-search'),

    # ==========================================================================
    # PUBLIC STOREFRONT ENDPOINTS (by store slug)
    # Base: /api/v1/stores/{store_slug}/
    # Keep these last so catch-all slug routes do not shadow global endpoints.
    # ==========================================================================

    # Legacy alias kept for backwards compatibility with older frontends
    path('s/<slug:store_slug>/', include(store_frontend_patterns)),
    # Store-specific storefront endpoints (canonical)
    path('<slug:store_slug>/', include(store_frontend_patterns)),
]
