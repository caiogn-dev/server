"""Cumprimento esticado é cumprimento (14/12).

Medido de 14/11 a 14/12 na Cê: das 255 mensagens que o robô não entendeu, as
mais comuns eram só um oi — "oii" (9), "oie" (4), "eiii" (3), "bom diaa",
"b dia", "ola bom dia", "oi boa tarde tudo bem?". O padrão aceitava "oi" e
"bom dia" exatos; o resto ia para a IA ou para o "não entendi". É o jeito
do próprio dono escrever ("Oii"), então o robô tem que reconhecer.

Só vira cumprimento a mensagem que é SÓ cumprimento: "oi, quero 2 saladas"
continua indo para o pedido.
"""
import pytest

from apps.whatsapp.intents.detector import IntentDetector, IntentType

ESTICADOS = [
    'oii', 'Oiii', 'oie', 'oiie', 'Oiee!', 'eiii', 'ei', 'olaa', 'Olá!!',
    'bom diaa', 'Bom dia!', 'b dia', 'boa tardee', 'boa noite 😊',
    'ola bom dia', 'oi boa tarde tudo bem?', 'Oii, bom dia!', 'oi td bem',
    'oii 🥰', 'opaa', 'eaii',
]

NAO_SAO_SO_OI = [
    'oi, quero 2 saladas',
    'oi quais saladas disponíveis?',
    'bom dia, qual o cardápio?',
    'oi vc vai almoçar aqui?',
    'eita',
    'oito saladas',
]


@pytest.mark.parametrize('texto', ESTICADOS)
def test_cumprimento_esticado_e_cumprimento(texto):
    assert IntentDetector().detect_regex(texto) == IntentType.GREETING


@pytest.mark.parametrize('texto', NAO_SAO_SO_OI)
def test_oi_com_pedido_nao_vira_so_cumprimento(texto):
    assert IntentDetector().detect_regex(texto) != IntentType.GREETING
