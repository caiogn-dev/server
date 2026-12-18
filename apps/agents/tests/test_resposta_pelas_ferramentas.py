"""Ferramenta rodou e o modelo voltou mudo: o cliente não pode ficar sem resposta.

18/12, Kellen (Cê Saladas): "Eu quero a salada de filé de frango com 2 molhos de
mostarda com mel". O agente consultou a Especial Filé, POS NO CARRINHO e, na
volta final, o modelo devolveu texto vazio. Não dá para refazer a rodada (repetir
ferramenta é pedido em dobro), então o vazio seguia até o genérico "Como posso
te ajudar? 👇" — com a salada já no carrinho e a cliente sem saber.

Regra: se a rodada mexeu no carrinho, a resposta sai das próprias ferramentas.
"""
from unittest.mock import MagicMock

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from apps.agents.graph import nodes


def _ver_carrinho(texto):
    ferramenta = MagicMock()
    ferramenta.name = 'ver_carrinho'
    ferramenta.invoke.return_value = texto
    return ferramenta


def _rodada(*finais, historico=()):
    return [
        *historico,
        HumanMessage(content='Eu quero a salada de filé de frango com 2 molhos de mostarda com mel'),
        AIMessage(content='', tool_calls=[{'name': 'detalhes_do_produto', 'args': {'nome': 'filé'}, 'id': 't1'}]),
        ToolMessage(content='Especial Filé de Frango — R$ 41,99', tool_call_id='t1'),
        AIMessage(content='', tool_calls=[{'name': 'adicionar_ao_carrinho', 'args': {'produto_nome': 'Especial Filé de Frango'}, 'id': 't2'}]),
        ToolMessage(
            content='✓ 1x Especial Filé de Frango (R$ 41.99 cada) adicionado.\nCarrinho: 1 item(ns) | Total: R$ 41.99',
            tool_call_id='t2',
        ),
        *finais,
    ]


def test_carrinho_mexido_e_modelo_mudo_vira_resumo_do_carrinho():
    estado = {
        'messages': _rodada(AIMessage(content='')),
        'tools': [_ver_carrinho('• 1x Especial Filé de Frango — R$ 41.99\nTOTAL: R$ 41.99')],
        'tool_call_count': 2,
    }

    resposta = nodes.extract_response_node(estado)['response']

    assert 'Especial Filé de Frango' in resposta
    assert '41,99' in resposta
    assert '?' in resposta  # devolve a vez para o cliente


def test_limite_com_pedido_de_terceira_ferramenta_tambem_vira_resumo():
    """O roteador encerra no limite com o AIMessage ainda pedindo ferramenta."""
    pedindo = AIMessage(content='', tool_calls=[{'name': 'ver_carrinho', 'args': {}, 'id': 't3'}])
    estado = {
        'messages': _rodada(pedindo),
        'tools': [_ver_carrinho('• 1x Especial Filé de Frango — R$ 41.99\nTOTAL: R$ 41.99')],
        'tool_call_count': 2,
    }

    assert 'Especial Filé de Frango' in nodes.extract_response_node(estado)['response']


def test_pedido_criado_e_modelo_mudo_entrega_o_texto_do_pedido():
    """O texto de `finalizar_pedido` já é a mensagem ao cliente (PIX incluso)."""
    texto_do_pedido = 'Pedido #CE-1 criado ✅\nTotal: R$ 46,99\nPIX copia e cola: 000201...'
    estado = {
        'messages': [
            HumanMessage(content='pode fechar'),
            AIMessage(content='', tool_calls=[{'name': 'finalizar_pedido', 'args': {}, 'id': 'f1'}]),
            ToolMessage(content=texto_do_pedido, tool_call_id='f1'),
            AIMessage(content=''),
        ],
        'tools': [_ver_carrinho('Carrinho vazio.')],
        'tool_call_count': 1,
    }

    assert nodes.extract_response_node(estado)['response'] == texto_do_pedido


def test_so_consulta_e_modelo_mudo_continua_vazio():
    """Sem ação no carrinho não há o que afirmar: o vazio segue para o fallback."""
    estado = {
        'messages': [
            HumanMessage(content='tem salmão?'),
            AIMessage(content='', tool_calls=[{'name': 'buscar_produto', 'args': {'nome': 'salmão'}, 'id': 'b1'}]),
            ToolMessage(content='[Saladas] Salmão Sublime — R$ 54.99', tool_call_id='b1'),
            AIMessage(content=''),
        ],
        'tools': [],
        'tool_call_count': 1,
    }

    assert nodes.extract_response_node(estado)['response'] == ''


def test_carrinho_de_rodada_anterior_nao_conta():
    """Só a rodada da mensagem atual: o 'adicionado' de ontem não é resposta de hoje."""
    estado = {
        'messages': [
            *_rodada(AIMessage(content='Anotei!'))[:-1],
            AIMessage(content='Anotei!'),
            HumanMessage(content='qual o horário?'),
            AIMessage(content=''),
        ],
        'tools': [_ver_carrinho('• 1x Especial Filé de Frango — R$ 41.99\nTOTAL: R$ 41.99')],
        'tool_call_count': 0,
    }

    assert nodes.extract_response_node(estado)['response'] == ''


def test_texto_do_modelo_continua_mandando():
    estado = {
        'messages': _rodada(AIMessage(content='Anotei a Especial Filé! Entrega ou retirada?')),
        'tools': [_ver_carrinho('• 1x Especial Filé de Frango — R$ 41.99\nTOTAL: R$ 41.99')],
        'tool_call_count': 2,
    }

    assert nodes.extract_response_node(estado)['response'] == 'Anotei a Especial Filé! Entrega ou retirada?'
