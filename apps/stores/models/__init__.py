"""
Store models - Unified exports.

This module structure divides models into smaller, manageable files.
"""

# Base models
from .base import Store, StoreIntegration, StoreWebhook

# Category
from .category import StoreCategory

# Product models
from .product import (
    StoreProductType,
    StoreProduct,
    StoreProductVariant,
    StoreWishlist,
)

# Customer
from .customer import StoreCustomer, StoreCustomerAddress

# Order models
from .order import StoreOrder, StoreOrderItem
from .order_combo_item import StoreOrderComboItem
from .alerta_de_endereco import AlertaDeEndereco

# Cart models
from .cart import StoreCart, StoreCartItem, StoreCartComboItem

# Combo models
from .combo import StoreCombo
from .combo_group import ComboProductGroup, ComboProductGroupVariantLimit, ComboProductGroupProductOption
from .subscription import StoreSubscription
from .banner import StoreBanner, MAXIMO_DE_BANNERS

# Coupon
from .coupon import StoreCoupon, StoreCouponRedemption
from .roleta import RoletaGiro, RoletaVista
from .grupo import MarcaDaLoja, MetaDoMes

# Delivery
from .delivery import StoreDeliveryZone

# Payment
from .payment import (
    StorePaymentGateway,
    StorePayment,
    StorePaymentWebhookEvent,
)

# Printing
from .printing import (
    StorePrintAgent,
    StorePrintJob,
)

# Team
from .team import StoreTeamMember
from .entregador import Entregador
from .uber_cotacao import UberCotacao

# Review
from .review import StoreReview, StoreProductReview

# Loyalty
from .loyalty import StoreLoyaltyAccount, StoreLoyaltyTransaction
from .cashback import StoreCashbackLot, StoreCashbackRedemption, StoreDeliveryCoupon, StoreDeliveryCouponUse
from .plano_de_saladas import StoreSaladPlan, StoreSaladPlanUse

# Cash (PDV)
from .cash import StoreCashSession, StoreCashMovement

# Bio (Link na Bio)
from .bio import BioClickStat, StoreBioLink

from .ifood import StoreIfoodIntegration


from .salada_salva import SaladaSalva
from .lote import StoreLote

# Vigias (avisos ao dono)
from .vigia import VigiaAviso, VigiaConfig, VigiaEnvio

__all__ = [
    'Entregador',
    'UberCotacao',
    'StoreLote',
    'StoreBanner', 'MAXIMO_DE_BANNERS',
    'StoreIfoodIntegration',
    # Base
    'Store',
    'StoreIntegration',
    'StoreWebhook',
    # Category
    'StoreCategory',
    # Product
    'StoreProductType',
    'StoreProduct',
    'StoreProductVariant',
    'StoreWishlist',
    # Customer
    'StoreCustomer',
    'StoreCustomerAddress',
    # Order
    'StoreOrder',
    'StoreOrderItem',
    'StoreOrderComboItem',
    # Cart
    'StoreCart',
    'StoreCartItem',
    'StoreCartComboItem',
    # Combo
    'StoreCombo',
    'StoreSubscription',
    'ComboProductGroup',
    'ComboProductGroupVariantLimit',
    'ComboProductGroupProductOption',
    # Coupon
    'StoreCoupon',
    'StoreCouponRedemption',
    'RoletaGiro',
    'MarcaDaLoja',
    'MetaDoMes',
    'RoletaVista',
    # Delivery
    'StoreDeliveryZone',
    # Payment
    'StorePaymentGateway',
    'StorePayment',
    'StorePaymentWebhookEvent',
    # Printing
    'StorePrintAgent',
    'StorePrintJob',
    # Team
    'StoreTeamMember',
    # Review
    'StoreReview',
    'StoreProductReview',
    # Loyalty
    'StoreLoyaltyAccount',
    'StoreLoyaltyTransaction',
    'StoreCashbackLot',
    'StoreCashbackRedemption',
    'StoreDeliveryCoupon',
    'StoreDeliveryCouponUse',
    'StoreSaladPlan',
    'StoreSaladPlanUse',
    # Cash (PDV)
    'StoreCashSession',
    'StoreCashMovement',
    # Bio (Link na Bio)
    'BioClickStat',
    'StoreBioLink',
    # Saladas criadas pelo cliente
    'SaladaSalva',
    # Vigias (avisos ao dono)
    'VigiaConfig',
    'VigiaEnvio',
    'VigiaAviso',
]
