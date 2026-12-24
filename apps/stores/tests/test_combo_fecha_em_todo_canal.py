"""Combo montado com produtos fecha em TODO canal — catálogo, texto, IA e ligação.

24/12/2026, dono: "os combos montados com produtos, na aba combos, não aparecem
para o bot do zap nem da call, exemplo a almôndega + especial ou queridinha +
especial, ele não consegue fechar o pedido pelo zap nem pela chamada (...) são
apenas 2 itens obrigatórios, tecnicamente não tem o que selecionar".

Medido antes do conserto, na Cê Saladas:

- catálogo: o feed põe o combo como `combo-<slug>` e o resolvedor só entendia
  UUID e SKU — o item chegava SEM NOME ("1x — R$ 59,90"), 4 pedidos em 30 dias;
- texto: `casar_combo` escolhia o nome mais curto entre os que tinham UMA
  palavra em comum — "almôndega + especial" virava "Queridinha + Especial";
- montagem: parte com uma opção só contava como escolha — perguntava qual
  almôndega (só existe uma) e fechava sem a segunda parte;
- botão "🛒 Quero esse" do combo: lido como produto → "Erro ao buscar produto";
- IA: buscar_produto e listar_categorias não enxergavam combo nenhum;
- ligação: o cardápio do Dex não tinha combo e o pedido só aceitava produto.

Regra única (selecao_de_combo): parte com UMA opção se preenche sozinha; parte
com escolha lista as opções para o atendente oferecer.
"""
import json
from decimal import Decimal
from unittest.mock import MagicMock, Mock, patch

import pytest

from apps.stores.models import (
    ComboProductGroup, ComboProductGroupProductOption, StoreCombo,
)
from apps.stores.tests.factories import make_product, make_store


def _grupo(combo, titulo, produtos, minimo=1, maximo=1, pos=0, repetir=False):
    g = ComboProductGroup.objects.create(
        combo=combo, title=titulo, is_required=minimo > 0, min_selections=minimo,
        max_selections=maximo, position=pos, allow_duplicate_variants=repetir,
    )
    for p in produtos:
        ComboProductGroupProductOption.objects.create(group=g, product=p, max_selections=maximo)
    return g


@pytest.fixture
def cardapio(db):
    store = make_store(name='Cê Teste')
    almondega = make_product(store, name='Almôndega Premium', price=Decimal('44.99'))
    queridinha = make_product(store, name='Queridinha', price=Decimal('28.99'))
    especial = make_product(store, name='Especial Filé de Frango', price=Decimal('32.99'))
    caesar = make_product(store, name='Caesar', price=Decimal('30.00'))

    combo_alm = StoreCombo.objects.create(
        store=store, name='Almôndega Premium + Especial Filé de Frango',
        slug='almondega-premium-especial-file-de-frango', price=Decimal('71.98'), is_active=True)
    _grupo(combo_alm, 'Almôndega Premium', [almondega], pos=0)
    _grupo(combo_alm, 'Especial Filé de Frango', [especial], pos=1)

    combo_q = StoreCombo.objects.create(
        store=store, name='Queridinha + Especial Filé de Frango',
        slug='queridinha-especial-file-de-frango', price=Decimal('59.90'), is_active=True)
    _grupo(combo_q, 'Queridinha', [queridinha], pos=0)
    _grupo(combo_q, 'Especial Filé de Frango', [especial], pos=1)

    # Combo COM escolha: 2 saladas entre 3, mais o Especial fixo.
    combo_2 = StoreCombo.objects.create(
        store=store, name='Dupla da Casa', slug='dupla-da-casa',
        price=Decimal('80.00'), is_active=True)
    _grupo(combo_2, 'Escolha 2 saladas', [queridinha, caesar, almondega], minimo=2, maximo=2, repetir=True)
    _grupo(combo_2, 'Especial Filé de Frango', [especial], pos=1)

    return {
        'store': store, 'almondega': almondega, 'queridinha': queridinha,
        'especial': especial, 'caesar': caesar,
        'combo_alm': combo_alm, 'combo_q': combo_q, 'combo_2': combo_2,
    }


# ── busca por texto ──────────────────────────────────────────────────────────

@pytest.mark.parametrize('frase,esperado', [
    ('quero o combo almôndega + especial', 'combo_alm'),
    ('almondega + especial', 'combo_alm'),
    ('1 almondega e 1 especial file', 'combo_alm'),
    ('queridinha + especial', 'combo_q'),
    ('quero a queridinha com a especial de frango', 'combo_q'),
])
def test_casar_combo_escolhe_o_que_tem_mais_palavras_em_comum(cardapio, frase, esperado):
    from apps.stores.services.busca_de_produto import casar_combo

    assert casar_combo(cardapio['store'], frase) == cardapio[esperado]


# ── a regra única ────────────────────────────────────────────────────────────

def test_combo_sem_escolha_monta_sozinho(cardapio):
    from apps.stores.services.selecao_de_combo import montar

    m = montar(cardapio['combo_alm'], [])

    assert m.ok, m.mensagem()
    assert sorted(m.group_selections.values()) == sorted([
        [str(cardapio['almondega'].id)], [str(cardapio['especial'].id)],
    ])


def test_parte_sem_escolha_nao_conta_como_escolha(cardapio):
    from apps.stores.services.selecao_de_combo import partes_com_escolha, partes_do_combo

    assert partes_com_escolha(partes_do_combo(cardapio['combo_alm'])) == []
    assert [p.rotulo for p in partes_com_escolha(partes_do_combo(cardapio['combo_2']))] == [
        'Escolha 2 saladas']


def test_combo_com_escolha_faltando_lista_as_opcoes(cardapio):
    from apps.stores.services.selecao_de_combo import montar

    m = montar(cardapio['combo_2'], ['Caesar'])

    assert not m.ok
    texto = m.mensagem()
    assert 'Escolha 2 saladas' in texto
    for nome in ('Queridinha', 'Caesar', 'Almôndega Premium'):
        assert nome in texto
    assert 'Especial' not in texto, 'a parte fixa não é escolha'


def test_combo_com_escolha_completo_fecha_com_a_parte_fixa(cardapio):
    from apps.stores.services.selecao_de_combo import montar

    m = montar(cardapio['combo_2'], ['caesar', 'queridinha'])

    assert m.ok, m.mensagem()
    grupos = {g.title: str(g.id) for g in cardapio['combo_2'].groups.all()}
    assert sorted(m.group_selections[grupos['Escolha 2 saladas']]) == sorted([
        str(cardapio['caesar'].id), str(cardapio['queridinha'].id)])
    assert m.group_selections[grupos['Especial Filé de Frango']] == [str(cardapio['especial'].id)]


def test_opcao_que_nao_existe_e_recusada(cardapio):
    from apps.stores.services.selecao_de_combo import montar

    m = montar(cardapio['combo_2'], ['caesar', 'pizza'])

    assert not m.ok
    assert 'pizza' in m.mensagem()


def test_montagem_por_botoes_nao_pergunta_parte_fixa(cardapio):
    from apps.automation.services.montagem_de_combo import grupos_do_combo, iniciar

    assert grupos_do_combo(cardapio['combo_alm']) == []
    texto, estado = iniciar(cardapio['combo_alm'], grupos_do_combo(cardapio['combo_alm']))
    assert estado is None


# ── botão "🛒 Quero esse" ────────────────────────────────────────────────────

class _Sessao:
    def __init__(self):
        self.itens = []

    def get_pending_order_items(self):
        return list(self.itens)

    def save_pending_order_items(self, itens):
        self.itens = list(itens)


def test_botao_quero_esse_do_combo_vai_para_o_carrinho(cardapio):
    from apps.whatsapp.intents.handlers.interactive import InteractiveReplyHandler

    handler = InteractiveReplyHandler.__new__(InteractiveReplyHandler)
    handler.store = cardapio['store']
    sessao = _Sessao()
    handler._get_session_manager = lambda: sessao

    r = handler._handle_add_to_cart(f"add_combo_{cardapio['combo_q'].id}_1")

    texto = (r.response_text or '') + json.dumps(r.interactive_data, ensure_ascii=False)
    assert 'Erro' not in texto, texto
    assert len(sessao.itens) == 1
    item = sessao.itens[0]
    assert item['combo_id'] == str(cardapio['combo_q'].id)
    assert len(item['group_selections']) == 2


def test_botao_de_combo_de_outra_loja_e_recusado(cardapio):
    from apps.whatsapp.intents.handlers.interactive import InteractiveReplyHandler

    outra = make_store(name='Outra')
    handler = InteractiveReplyHandler.__new__(InteractiveReplyHandler)
    handler.store = outra
    sessao = _Sessao()
    handler._get_session_manager = lambda: sessao

    handler._handle_add_to_cart(f"add_combo_{cardapio['combo_q'].id}_1")

    assert sessao.itens == []


# ── catálogo do WhatsApp ─────────────────────────────────────────────────────

def test_catalogo_reconhece_combo_pelo_slug(cardapio):
    from apps.whatsapp.services.webhook_service import resolve_catalog_combos

    rid = 'combo-queridinha-especial-file-de-frango'
    assert resolve_catalog_combos(cardapio['store'], [rid, 'CS-QUE']) == {rid: cardapio['combo_q']}


def test_pedido_do_catalogo_com_combo_vai_para_o_carrinho_com_nome(cardapio):
    from apps.whatsapp.services.webhook_service import WebhookService

    store = cardapio['store']
    message = MagicMock()
    message.id = 'm1'
    message.from_number = '5563999990009'
    message.content = {'order': {'catalog_id': 'c', 'product_items': [
        {'product_retailer_id': 'combo-almondega-premium-especial-file-de-frango',
         'quantity': 1, 'item_price': 71.98, 'currency': 'BRL'},
    ]}}
    event = MagicMock()
    sessao = MagicMock()
    with patch('apps.automation.services.get_session_manager', return_value=sessao):
        r = WebhookService()._build_catalog_order_response(event, message, store=store)

    assert 'Almôndega Premium + Especial Filé de Frango' in r.content
    assert 'R$ 71,98' in r.content
    assert not r.metadata.get('handoff')
    itens = sessao.save_pending_order_items.call_args[0][0]
    assert itens[0]['combo_id'] == str(cardapio['combo_alm'].id)
    assert len(itens[0]['group_selections']) == 2


# ── robô com IA ──────────────────────────────────────────────────────────────

def _tools(store):
    from apps.agents.models import Agent
    from apps.agents.services.langchain_service import LangchainService

    agent = Agent.objects.create(name='Atendente', provider=Agent.AgentProvider.NVIDIA)
    redis = MagicMock()
    redis.get.return_value = None
    with patch.object(LangchainService, '_create_llm', return_value=Mock()), \
         patch.object(LangchainService, '_create_redis_client', return_value=redis):
        svc = LangchainService(agent)
    return {t.name: t for t in svc._build_tools(phone_number='5563999990001', store=store)}


def test_ia_acha_combo_na_busca(cardapio):
    r = _tools(cardapio['store'])['buscar_produto'].invoke({'nome': 'especial'})

    assert 'Queridinha + Especial Filé de Frango' in r
    assert 'Almôndega Premium + Especial Filé de Frango' in r


def test_ia_lista_os_combos_junto_com_as_categorias(cardapio):
    r = _tools(cardapio['store'])['listar_categorias'].invoke({})

    assert 'Queridinha + Especial Filé de Frango' in r


def test_ia_acha_o_combo_certo_pelo_jeito_que_o_cliente_fala(cardapio):
    r = _tools(cardapio['store'])['detalhes_do_combo'].invoke({'nome': 'almondega + especial'})

    assert r.startswith('Almôndega Premium + Especial Filé de Frango'), r


# ── ligação (Dex) ────────────────────────────────────────────────────────────

def test_cardapio_da_ligacao_traz_os_combos(cardapio):
    from apps.whatsapp.services.pedido_por_ligacao import cardapio as cardapio_da_ligacao

    combos = {c['nome']: c for c in cardapio_da_ligacao(cardapio['store'])['combos']}

    alm = combos['Almôndega Premium + Especial Filé de Frango']
    assert alm['preco'] == 71.98
    assert alm['vem'] == ['Almôndega Premium', 'Especial Filé de Frango']
    assert 'escolher' not in alm
    dupla = combos['Dupla da Casa']
    assert dupla['escolher'][0]['quantos'] == 2
    assert set(dupla['escolher'][0]['opcoes']) == {'Queridinha', 'Caesar', 'Almôndega Premium'}


def test_pedido_da_ligacao_aceita_combo_sem_escolha(cardapio):
    from apps.whatsapp.services.pedido_por_ligacao import _itens_do_pedido

    itens, faltou = _itens_do_pedido(cardapio['store'], [
        {'combo': 'Queridinha + Especial Filé de Frango', 'quantidade': 1},
    ])

    assert faltou == []
    assert itens[0]['combo_id'] == str(cardapio['combo_q'].id)
    assert len(itens[0]['group_selections']) == 2


def test_pedido_da_ligacao_casa_combo_pelo_nome_tambem(cardapio):
    """O Dex pode mandar o combo no campo `nome`, como faz com produto."""
    from apps.whatsapp.services.pedido_por_ligacao import _itens_do_pedido

    itens, faltou = _itens_do_pedido(cardapio['store'], [
        {'nome': 'Almôndega Premium + Especial Filé de Frango', 'quantidade': 2},
    ])

    assert faltou == []
    assert itens[0]['combo_id'] == str(cardapio['combo_alm'].id)
    assert itens[0]['quantity'] == 2


def test_pedido_da_ligacao_com_escolha_faltando_devolve_as_opcoes(cardapio):
    from apps.whatsapp.services.pedido_por_ligacao import lancar_pedido

    store = cardapio['store']
    with patch.object(type(store), 'is_open', return_value=True), \
         patch('apps.stores.billing.store_accepts_orders', return_value=True), \
         patch('apps.stores.billing.within_order_limit', return_value=True):
        r = lancar_pedido(store, {
            'telefone': '5563981110001', 'entrega': 'retirada',
            'itens': [{'combo': 'Dupla da Casa', 'escolhas': ['Caesar']}],
        })

    assert r['ok'] is False
    assert r['motivo'] == 'combo'
    assert 'Queridinha' in r['mensagem'] and 'Almôndega Premium' in r['mensagem']


def test_pedido_da_ligacao_aceita_id_do_combo_no_campo_de_produto(cardapio):
    """O schema antigo da ferramenta só tinha `produto_id`: o id do combo do
    ver_cardapio pode chegar ali."""
    from apps.whatsapp.services.pedido_por_ligacao import _itens_do_pedido

    itens, faltou = _itens_do_pedido(cardapio['store'], [
        {'produto_id': str(cardapio['combo_q'].id), 'quantidade': 1},
    ])

    assert faltou == []
    assert itens[0]['combo_id'] == str(cardapio['combo_q'].id)
