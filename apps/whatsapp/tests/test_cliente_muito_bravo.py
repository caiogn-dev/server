"""Quem passa a conversa para o dono (11/12).

O dono: "apenas se o cliente ficar muito puto mesmo". Pergunta de atraso,
reclamação leve e palavrão de elogio continuam com o bot; xingamento, ameaça
(Procon, Reclame Aqui, nunca mais, dinheiro de volta) e grito vão para ele.
"""
import pytest

from apps.whatsapp.intents.raiva import cliente_muito_bravo, pergunta_se_e_robo


@pytest.mark.parametrize('texto', [
    'que absurdo, 2 horas esperando e nada!!! quero meu dinheiro de volta',
    'VOCÊS SÃO UM LIXO, NUNCA MAIS PEÇO AQUI',
    'porra, de novo veio errado, palhaçada isso',
    'vou abrir reclamação no procon',
    'ridículo, ninguém responde essa merda',
    'cancela essa porcaria, que vergonha',
])
def test_muito_bravo(texto):
    assert cliente_muito_bravo(texto)


@pytest.mark.parametrize('texto', [
    'ta demorando?',
    'veio sem molho',
    'kkkk que porra boa essa salada',
    'oii, já saiu?',
    'nossa, demorou hein',
    'OK',
    'BOM DIA',
    'quero cancelar o pedido, desculpa, mudei de ideia',
])
def test_nao_e_muito_bravo(texto):
    assert not cliente_muito_bravo(texto)


@pytest.mark.parametrize('texto', [
    'é robô?', 'vc é um robo', 'to falando com uma pessoa?', 'isso é bot?', 'é uma IA?',
    'é humano ou robô', 'quem ta falando é gente de verdade?',
])
def test_pergunta_se_e_robo(texto):
    assert pergunta_se_e_robo(texto)


@pytest.mark.parametrize('texto', ['robô aspirador kkk', 'quero a salada', 'a pessoa que vai receber é minha mãe',
                                   'e a entrega ia chegar que horas?', 'e o bot do pix?'])
def test_nao_pergunta_se_e_robo(texto):
    assert not pergunta_se_e_robo(texto)
