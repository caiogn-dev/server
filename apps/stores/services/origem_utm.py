"""Origem da venda: a marca do anúncio (UTM) que o site guardou na visita.

Só entram as chaves conhecidas, texto, cortado em 100 caracteres. Qualquer
outra coisa vira {} — a origem é informação de marketing e nunca pode
derrubar uma venda.
"""

CHAVES = (
    'utm_source', 'utm_medium', 'utm_campaign', 'utm_content', 'utm_term',
    'fbclid', 'ttclid', 'gclid',
)
LIMITE = 100


def limpar_utm(dado) -> dict:
    if not isinstance(dado, dict):
        return {}
    limpo = {}
    for chave in CHAVES:
        valor = dado.get(chave)
        if not isinstance(valor, str):
            continue
        valor = valor.strip()[:LIMITE]
        if valor:
            limpo[chave] = valor
    return limpo
