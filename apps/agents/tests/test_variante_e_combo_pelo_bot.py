"""O robô fecha pedido com SABOR e com COMBO — do jeito que o cliente fala.

18/12/2026, Kellen (Cê Saladas): "1 Especial Filé e 2 molhos mostarda e mel
extra". O "Molho" (R$ 5) tem 4 sabores cadastrados como variante (Mostarda e
mel, Maracujá, Lemon Pepper, Red Pepper), mas `adicionar_ao_carrinho` só sabia
nome de produto: o carrinho ficava "2x Molho" e a cozinha não sabia qual.
No dia 16 o robô chegou a dizer "Molho de maracujá não temos" — e tem.

E combo cujo grupo é de VARIANTES (ex.: "escolha o molho") era recusado com
"está sem opções cadastradas": a ferramenta só lia grupos de PRODUTOS.
"""
import json
from decimal import Decimal
from unittest.mock import Mock, patch

import pytest

from apps.agents.models import Agent
from apps.agents.services.langchain_service import LangchainService
from apps.stores.models import (
    ComboProductGroup, ComboProductGroupProductOption, ComboProductGroupVariantLimit,
    StoreCombo, StoreOrderItem,
)
from apps.stores.tests.factories import make_product, make_store, make_variant
from apps.whatsapp.services.order_service import WhatsAppOrderService


class _RedisDeMentira:
    def __init__(self):
        self.dados = {}

    def get(self, chave):
        return self.dados.get(chave)

    def setex(self, chave, _ttl, valor):
        self.dados[chave] = valor

    def delete(self, chave):
        self.dados.pop(chave, None)


def _tools(agent, store, phone='5563999990001'):
    redis = _RedisDeMentira()
    with patch.object(LangchainService, '_create_llm', return_value=Mock()), \
         patch.object(LangchainService, '_create_redis_client', return_value=redis):
        svc = LangchainService(agent)
    return {t.name: t for t in svc._build_tools(phone_number=phone, store=store)}, redis


def _carrinho(redis):
    bruto = next(iter(redis.dados.values()), None)
    return json.loads(bruto) if bruto else {'items': []}


@pytest.fixture
def agent(db):
    return Agent.objects.create(name='Atendente', provider=Agent.AgentProvider.NVIDIA)


@pytest.fixture
def loja(db):
    store = make_store()
    salada = make_product(store, name='Especial Filé de Frango', price=Decimal('41.99'))
    molho = make_product(store, name='Molho', price=Decimal('5.00'))
    sabores = {
        nome: make_variant(molho, name=nome, price=Decimal('5.00'))
        for nome in ('Mostarda e mel', 'Maracujá', 'Lemon Pepper', 'Red Pepper')
    }
    return store, salada, molho, sabores


# ── sabor (variante) no carrinho ─────────────────────────────────────────────

def test_sabor_pelo_parametro_opcao(agent, loja):
    store, _, molho, sabores = loja
    tools, redis = _tools(agent, store)

    r = tools['adicionar_ao_carrinho'].invoke(
        {'produto_nome': 'Molho', 'quantidade': 2, 'opcao': 'mostarda com mel'})

    assert r.startswith('✓ 2x Molho Mostarda e mel'), r
    item = _carrinho(redis)['items'][0]
    assert item['variant_id'] == str(sabores['Mostarda e mel'].id)
    assert item['product_id'] == str(molho.id)


def test_sabor_dentro_do_nome_do_jeito_que_o_cliente_fala(agent, loja):
    """O modelo repassa a frase do cliente: "molhos de mostarda com mel"."""
    store, _, _, sabores = loja
    tools, redis = _tools(agent, store)

    r = tools['adicionar_ao_carrinho'].invoke(
        {'produto_nome': 'molho de mostarda com mel', 'quantidade': 2})

    assert r.startswith('✓ 2x Molho Mostarda e mel'), r
    assert _carrinho(redis)['items'][0]['variant_id'] == str(sabores['Mostarda e mel'].id)


def test_produto_com_sabores_sem_sabor_pergunta_qual(agent, loja):
    store, *_ = loja
    tools, redis = _tools(agent, store)

    r = tools['adicionar_ao_carrinho'].invoke({'produto_nome': 'Molho', 'quantidade': 1})

    assert 'NÃO adicione' in r
    for sabor in ('Mostarda e mel', 'Maracujá', 'Lemon Pepper', 'Red Pepper'):
        assert sabor in r
    assert _carrinho(redis)['items'] == []


def test_sabor_que_nao_existe_e_recusado_com_as_opcoes(agent, loja):
    store, *_ = loja
    tools, redis = _tools(agent, store)

    r = tools['adicionar_ao_carrinho'].invoke(
        {'produto_nome': 'Molho', 'quantidade': 1, 'opcao': 'barbecue'})

    assert 'NÃO adicione' in r and 'Maracujá' in r
    assert _carrinho(redis)['items'] == []


def test_dois_sabores_viram_duas_linhas(agent, loja):
    store, *_ = loja
    tools, redis = _tools(agent, store)

    tools['adicionar_ao_carrinho'].invoke({'produto_nome': 'Molho', 'quantidade': 1, 'opcao': 'Maracujá'})
    tools['adicionar_ao_carrinho'].invoke({'produto_nome': 'Molho', 'quantidade': 2, 'opcao': 'Mostarda e mel'})
    tools['adicionar_ao_carrinho'].invoke({'produto_nome': 'Molho', 'quantidade': 1, 'opcao': 'Maracujá'})

    itens = _carrinho(redis)['items']
    assert sorted((i['product_name'], i['quantity']) for i in itens) == [
        ('Molho Maracujá', 2), ('Molho Mostarda e mel', 2)]


def test_ver_carrinho_mostra_o_sabor(agent, loja):
    store, *_ = loja
    tools, _ = _tools(agent, store)
    tools['adicionar_ao_carrinho'].invoke({'produto_nome': 'Especial Filé de Frango', 'quantidade': 1})
    tools['adicionar_ao_carrinho'].invoke({'produto_nome': 'Molho', 'quantidade': 2, 'opcao': 'Mostarda e mel'})

    texto = tools['ver_carrinho'].invoke({})

    assert '2x Molho Mostarda e mel' in texto
    assert '51.99' in texto or '51,99' in texto


def test_produto_sem_sabores_ignora_opcao_que_e_observacao(agent, loja):
    """O modelo às vezes manda "sem cebola" em `opcao`: não pode travar o item."""
    store, salada, *_ = loja
    tools, redis = _tools(agent, store)

    r = tools['adicionar_ao_carrinho'].invoke(
        {'produto_nome': 'Especial Filé de Frango', 'quantidade': 1, 'opcao': 'sem manga'})

    assert r.startswith('✓ 1x Especial Filé de Frango'), r
    assert _carrinho(redis)['items'][0].get('variant_id') in (None, '')


def test_sabor_chega_na_sessao_do_pedido(agent, loja):
    """O fluxo de pedido por botões lê a sessão: o sabor não pode se perder lá."""
    from apps.automation.models import CompanyProfile
    from apps.automation.services.session_manager import get_session_manager

    store, _, molho, sabores = loja
    CompanyProfile.objects.get_or_create(store=store)
    phone = '5563981008080'
    tools, _ = _tools(agent, store, phone=phone)

    tools['adicionar_ao_carrinho'].invoke({'produto_nome': 'Molho', 'quantidade': 2, 'opcao': 'Maracujá'})

    sm = get_session_manager(CompanyProfile.objects.get(store=store), phone)
    itens = sm.get_pending_order_items()
    assert [(i['product_id'], i['variant_id'], i['quantity']) for i in itens] == [
        (str(molho.id), str(sabores['Maracujá'].id), 2)]


# ── sabor no pedido ──────────────────────────────────────────────────────────

def _pedir(store, itens):
    return WhatsAppOrderService(
        store=store, phone_number='5563999999999', customer_name='Kellen',
    ).create_order_from_cart(items=itens, delivery_method='pickup', payment_method='cash')


def test_pedido_leva_o_sabor_para_a_cozinha(loja):
    store, salada, molho, sabores = loja

    r = _pedir(store, [
        {'product_id': str(salada.id), 'quantity': 1},
        {'product_id': str(molho.id), 'variant_id': str(sabores['Mostarda e mel'].id), 'quantity': 2},
    ])

    assert r.get('success') is True, r
    itens = {i.product_name: i for i in StoreOrderItem.objects.filter(order=r['order'])}
    linha_do_molho = next(i for i in itens.values() if i.product_id == molho.id)
    assert linha_do_molho.variant_name == 'Mostarda e mel'
    assert linha_do_molho.quantity == 2
    assert r['order'].total == Decimal('51.99')


def test_resumo_do_pedido_na_sessao_guarda_o_sabor(loja):
    """O robô responde "qual molho eu pedi?" lendo o last_order da sessão."""
    from apps.automation.models import CompanyProfile, CustomerSession

    store, salada, molho, sabores = loja
    CompanyProfile.objects.get_or_create(store=store)

    r = _pedir(store, [
        {'product_id': str(salada.id), 'quantity': 1},
        {'product_id': str(molho.id), 'variant_id': str(sabores['Mostarda e mel'].id), 'quantity': 2},
    ])

    assert r.get('success') is True, r
    sessao = CustomerSession.objects.filter(phone_number='5563999999999').latest('updated_at')
    nomes = sorted(i['product_name'] for i in sessao.cart_data['last_order']['items'])
    assert nomes == ['Especial Filé de Frango', 'Molho Mostarda e mel']


def test_dois_sabores_do_mesmo_produto_no_mesmo_pedido(loja):
    store, _, molho, sabores = loja

    r = _pedir(store, [
        {'product_id': str(molho.id), 'variant_id': str(sabores['Mostarda e mel'].id), 'quantity': 2},
        {'product_id': str(molho.id), 'variant_id': str(sabores['Maracujá'].id), 'quantity': 1},
    ])

    assert r.get('success') is True, r
    linhas = sorted(
        (i.variant_name, i.quantity) for i in StoreOrderItem.objects.filter(order=r['order']))
    assert linhas == [('Maracujá', 1), ('Mostarda e mel', 2)]


def test_variante_de_outro_produto_nao_entra(loja):
    """variant_id vem do carrinho: tem que pertencer ao produto da linha."""
    store, salada, _, sabores = loja

    r = _pedir(store, [
        {'product_id': str(salada.id), 'variant_id': str(sabores['Maracujá'].id), 'quantity': 1},
    ])

    assert r.get('success') is True, r
    linha = StoreOrderItem.objects.get(order=r['order'])
    assert linha.variant_id is None
    assert linha.unit_price == Decimal('41.99')


# ── combo ────────────────────────────────────────────────────────────────────

def test_combo_com_grupo_de_sabores(agent, loja):
    store, salada, molho, sabores = loja
    combo = StoreCombo.objects.create(
        store=store, name='Especial + Molho', slug='esp-molho', price=Decimal('44.00'), is_active=True)
    g_salada = ComboProductGroup.objects.create(
        combo=combo, title='Salada', is_required=True, min_selections=1, max_selections=1, position=0)
    ComboProductGroupProductOption.objects.create(group=g_salada, product=salada, max_selections=1)
    g_molho = ComboProductGroup.objects.create(
        combo=combo, product=molho, title='Molho', is_required=True,
        min_selections=1, max_selections=1, position=1)
    for v in sabores.values():
        ComboProductGroupVariantLimit.objects.create(group=g_molho, variant=v, max_selections=1)
    tools, redis = _tools(agent, store)

    r = tools['adicionar_combo_ao_carrinho'].invoke(
        {'nome': 'Especial + Molho', 'sabores': 'Especial Filé de Frango, Maracujá'})

    assert r.startswith('✓ 1x Especial + Molho'), r
    item = _carrinho(redis)['items'][0]
    assert item['group_selections'] == {
        str(g_salada.id): [str(salada.id)],
        str(g_molho.id): [str(sabores['Maracujá'].id)],
    }


def test_combo_sem_escolha_fecha_sem_perguntar_sabor(agent, loja):
    """"Queridinha + Especial Filé" (Cê): cada grupo tem UMA opção. Não há o que
    escolher — o robô não pode travar pedindo "sabores"."""
    store, salada, *_ = loja
    queridinha = make_product(store, name='Queridinha', price=Decimal('24.99'))
    combo = StoreCombo.objects.create(
        store=store, name='Queridinha + Especial Filé de Frango', slug='q-esp',
        price=Decimal('59.90'), is_active=True)
    for pos, prod in enumerate((queridinha, salada)):
        g = ComboProductGroup.objects.create(
            combo=combo, title=prod.name, is_required=True, min_selections=1, max_selections=1, position=pos)
        ComboProductGroupProductOption.objects.create(group=g, product=prod, max_selections=1)
    tools, redis = _tools(agent, store)

    r = tools['adicionar_combo_ao_carrinho'].invoke(
        {'nome': 'Queridinha + Especial', 'sabores': ''})

    assert r.startswith('✓ 1x Queridinha + Especial Filé de Frango'), r
    assert len(_carrinho(redis)['items'][0]['group_selections']) == 2


def test_combo_no_carrinho_vai_para_a_sessao_no_formato_dos_botoes(agent, loja):
    """Linha de combo não tem product_id: a cópia para a sessão estourava
    KeyError e NENHUM item chegava ao fluxo do pedido. Agora o combo vai junto,
    no formato que a montagem por botões já grava (montagem_de_combo)."""
    from apps.automation.models import CompanyProfile
    from apps.automation.services.session_manager import get_session_manager

    store, salada, *_ = loja
    queridinha = make_product(store, name='Queridinha', price=Decimal('24.99'))
    combo = StoreCombo.objects.create(
        store=store, name='Combo Duo', slug='duo', price=Decimal('59.90'), is_active=True)
    g = ComboProductGroup.objects.create(
        combo=combo, title='Saladas', is_required=True, min_selections=1, max_selections=1, position=0)
    ComboProductGroupProductOption.objects.create(group=g, product=queridinha, max_selections=1)
    CompanyProfile.objects.get_or_create(store=store)
    phone = '5563981009090'
    tools, _ = _tools(agent, store, phone=phone)

    tools['adicionar_combo_ao_carrinho'].invoke({'nome': 'Combo Duo', 'sabores': 'Queridinha'})
    tools['adicionar_ao_carrinho'].invoke({'produto_nome': 'Especial Filé de Frango', 'quantidade': 1})

    sm = get_session_manager(CompanyProfile.objects.get(store=store), phone)
    itens = sm.get_pending_order_items()
    assert [i.get('combo_id') or i.get('product_id') for i in itens] == [str(combo.id), str(salada.id)]
    linha_do_combo = itens[0]
    assert linha_do_combo['quantity'] == 1
    assert linha_do_combo['group_selections'] == {str(g.id): [str(queridinha.id)]}

    # Outra conversa (Redis vazio) remonta o carrinho pela sessão — com o combo.
    tools_de_novo, _ = _tools(agent, store, phone=phone)
    carrinho = tools_de_novo['ver_carrinho'].invoke({})
    assert 'Combo Duo' in carrinho
    assert 'Especial Filé de Frango' in carrinho


def test_cardapio_da_ia_mostra_os_sabores(loja):
    """16/12: "Molho de maracujá não temos no cardápio" — e tinha."""
    from apps.agents.graph.nodes import _catalog_summary

    store, *_ = loja
    texto = _catalog_summary(store)

    linha = next(l for l in texto.splitlines() if 'Molho' in l)
    for sabor in ('Lemon Pepper', 'Maracujá', 'Mostarda e mel', 'Red Pepper'):
        assert sabor in linha


# ── resumo do fluxo por botões ───────────────────────────────────────────────

def test_resumo_dos_botoes_mostra_o_sabor_e_o_preco_dele(db):
    """O "Finalizar" pelos botões lê a mesma sessão que o robô preencheu."""
    from apps.whatsapp.intents.handlers.interactive import InteractiveReplyHandler

    store = make_store()
    molho = make_product(store, name='Molho', price=Decimal('5.00'))
    trufado = make_variant(molho, name='Trufado', price=Decimal('8.00'))

    handler = InteractiveReplyHandler.__new__(InteractiveReplyHandler)
    handler.store = store
    texto = handler._texto_do_carrinho([
        {'product_id': str(molho.id), 'variant_id': str(trufado.id), 'quantity': 2},
    ])

    assert '2x Molho Trufado' in texto
    assert 'R$ 16,00' in texto
