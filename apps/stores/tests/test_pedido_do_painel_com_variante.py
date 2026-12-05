"""
Criador de pedidos do painel com VARIANTE (05/12).

Dono: "Tornedor de filé tem 5 e 10 pessoas e no criador de pedidos não consigo
escolher". O pedido do painel só aceitava product_id e gravava variant=None —
cobrava o preço do produto base e a comanda saía sem o tamanho.
"""
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from rest_framework.exceptions import ValidationError

from apps.stores.api.serializers import StoreOrderCreateSerializer
from apps.stores.models import Store, StoreProduct, StoreProductVariant

User = get_user_model()


@pytest.fixture
def loja(db):
    dono = User.objects.create_user(username='dono_var', password='x')
    return Store.objects.create(owner=dono, name='Loja Var', slug='loja-var-test')


@pytest.fixture
def tornedor(loja):
    p = StoreProduct.objects.create(
        store=loja, name='Tornedor', slug='tornedor', price=Decimal('299.00'), track_stock=False,
        status=StoreProduct.ProductStatus.ACTIVE,
    )
    v5 = StoreProductVariant.objects.create(product=p, name='5 pessoas', price=Decimal('299.00'))
    v10 = StoreProductVariant.objects.create(product=p, name='10 pessoas', price=Decimal('580.00'), sku='TOR10')
    return p, v5, v10


def _cria(loja, item):
    return StoreOrderCreateSerializer().create({
        'store': str(loja.id),
        'items': [{'quantity': 1, 'options': {}, 'notes': '', **item}],
        'customer_name': 'Balcão', 'customer_phone': '63999999999',
    })


@pytest.mark.django_db
class TestVarianteNoPedidoDoPainel:

    def test_variante_cobra_o_preco_dela_e_grava_o_tamanho(self, loja, tornedor):
        p, _, v10 = tornedor
        pedido = _cria(loja, {'product_id': str(p.id), 'variant_id': str(v10.id)})
        linha = pedido.items.get()
        assert linha.variant_id == v10.id
        assert linha.variant_name == '10 pessoas'
        assert linha.unit_price == Decimal('580.00')
        assert linha.sku == 'TOR10'
        assert pedido.subtotal == Decimal('580.00')

    def test_variante_de_outro_produto_e_recusada(self, loja, tornedor):
        p, _, _ = tornedor
        outro = StoreProduct.objects.create(
            store=loja, name='Outro', slug='outro', price=Decimal('10'), track_stock=False, status=StoreProduct.ProductStatus.ACTIVE)
        alheia = StoreProductVariant.objects.create(product=outro, name='G', price=Decimal('1.00'))
        with pytest.raises(ValidationError):
            _cria(loja, {'product_id': str(p.id), 'variant_id': str(alheia.id)})

    def test_variante_desativada_e_recusada(self, loja, tornedor):
        p, v5, _ = tornedor
        v5.is_active = False
        v5.save()
        with pytest.raises(ValidationError):
            _cria(loja, {'product_id': str(p.id), 'variant_id': str(v5.id)})

    def test_sem_variante_continua_igual(self, loja, tornedor):
        p, _, _ = tornedor
        linha = _cria(loja, {'product_id': str(p.id)}).items.get()
        assert linha.variant_id is None
        assert linha.unit_price == Decimal('299.00')


@pytest.mark.django_db
def test_estoque_e_o_da_variante(loja):
    p = StoreProduct.objects.create(
        store=loja, name='Bolo', slug='bolo', price=Decimal('50'), track_stock=True,
        stock_quantity=0, status=StoreProduct.ProductStatus.ACTIVE)
    g = StoreProductVariant.objects.create(product=p, name='G', price=Decimal('80'), stock_quantity=3)
    _cria(loja, {'product_id': str(p.id), 'variant_id': str(g.id), 'quantity': 2})
    g.refresh_from_db()
    p.refresh_from_db()
    assert g.stock_quantity == 1
    assert p.stock_quantity == 0
    with pytest.raises(ValidationError):
        _cria(loja, {'product_id': str(p.id), 'variant_id': str(g.id), 'quantity': 2})
