"""A resposta do bot sai em balões, como o dono escreve (11/12).

O estudo do atendimento: "Oii" / "Bom dia" / "Qual seria o pedido?" em três
mensagens, nunca um bloco. O modelo separa por linha em branco; o envio manda
cada bloco como uma mensagem, no máximo três.
"""
from unittest.mock import patch

import pytest

from apps.whatsapp.services.baloes import baloes


def test_linha_em_branco_separa():
    assert baloes('Oii Ana, bom dia!\n\nQual seria o pedido hoje?') == ['Oii Ana, bom dia!', 'Qual seria o pedido hoje?']


def test_quebra_simples_fica_no_mesmo_balao():
    assert baloes('Temos os molhos:\n- Lemon Pepper\n- Mostarda e mel') == ['Temos os molhos:\n- Lemon Pepper\n- Mostarda e mel']


def test_no_maximo_tres_o_resto_junta_no_ultimo():
    assert baloes('a\n\nb\n\nc\n\nd\n\ne') == ['a', 'b', 'c\n\nd\n\ne']


def test_vazio():
    assert baloes('  \n\n ') == []


@pytest.mark.django_db
def test_envio_manda_um_balao_por_vez():
    from apps.whatsapp import tasks

    with patch('apps.whatsapp.services.MessageService') as servico, patch('time.sleep'):
        tasks.send_agent_response(
            account_id='00000000-0000-0000-0000-000000000000', to='5563999999999',
            response_text='Oii, bom dia!\n\nTem simmm 🫶', reply_to=None, response_source='unified_llm',
        )
    textos = [c.kwargs['text'] for c in servico.return_value.send_text_message.call_args_list]
    assert textos == ['Oii, bom dia!', 'Tem simmm 🫶']
