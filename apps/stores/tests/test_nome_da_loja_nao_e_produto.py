"""O nome da loja não é produto (14/12).

Izabel, Cê Saladas, 14/12 11h41: "Ola! Quero fazer um pedido na Cê Saladas."
O "Saladas" do nome da loja casou com o combo "Monte sua Salada" e o robô
respondeu, fora de contexto, com o cartão "🥗 *Monte sua Salada* 💰 R$ 9.99".
Dono: "totalmente fora de contexto e sem humanizar nada".
"""
import pytest

from apps.automation.services.triagem import Intencao, triar
from apps.stores.models import StoreCombo, StoreProduct
from apps.stores.services.busca_de_produto import candidatos_de_produto
from apps.stores.services.leitura_do_pedido import ler_pedido
from apps.stores.tests.factories import make_store


@pytest.fixture
def loja(db):
    store = make_store(name='Cê Saladas')
    StoreCombo.objects.create(store=store, name='Monte sua Salada', slug='monte-sua-salada', price=9.99, is_active=True)
    StoreProduct.objects.create(store=store, name='Basic Lombo', slug='basic-lombo', price=42.99, is_active=True)
    return store


@pytest.mark.parametrize('texto', [
    'Ola! Quero fazer um pedido na Cê Saladas.',
    'oi quero fazer um pedido do ce saladas',
    'Boa tarde, é da Cesaladas?',
    'quero pedir na cê saladas',
])
def test_nome_da_loja_nao_casa_produto(loja, texto):
    assert candidatos_de_produto(loja, texto) == []
    assert triar(texto, store=loja).intencao is not Intencao.ITEM
    assert not ler_pedido(loja, texto).itens


def test_produto_citado_junto_do_nome_da_loja_continua_casando(loja):
    assert [o.name for o in candidatos_de_produto(loja, 'quero uma basic lombo da Cê Saladas')] == ['Basic Lombo']
    assert [o.name for o in candidatos_de_produto(loja, 'quero montar uma salada')] == ['Monte sua Salada']
