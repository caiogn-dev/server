"""A marca que o cliente comprou — o selo do pedido em painel, app e comanda (spec §6.7)."""
import re

from apps.entregas.regras import COR_NEUTRA

_PALAVRAS_FRACAS = {'de', 'da', 'do', 'das', 'dos', 'e'}
_CANAIS = {'ifood': 'ifood', '99food': '99food'}


def sigla_de(nome: str) -> str:
    palavras = [p for p in re.findall(r'\w+', nome or '') if p.lower() not in _PALAVRAS_FRACAS]
    if not palavras:
        return '?'
    if len(palavras) == 1:
        return palavras[0][:2].upper()
    return (palavras[0][0] + palavras[1][0]).upper()


def _cor_valida(cor) -> str:
    cor = str(cor or '').strip()
    if re.fullmatch(r'#[0-9a-fA-F]{6}', cor) and cor.lower() != '#000000':
        return cor
    return COR_NEUTRA


def marca_do_pedido(pedido) -> dict:
    from apps.stores.services.print_service import _numero_do_app

    loja = pedido.store
    metadata = pedido.metadata if isinstance(pedido.metadata, dict) else {}
    # Marca da rede do app (iFood ou 99): mesma cozinha, outro restaurante no app.
    canal = metadata.get(pedido.source) if pedido.source in _CANAIS else None
    submarca = str(canal.get('marca') or '').strip() if isinstance(canal, dict) else ''

    if submarca:
        config = ((loja.metadata or {}).get('marcas_do_ifood') or {}).get(submarca) or {}
        nome, sigla, cor = submarca, config.get('sigla') or sigla_de(submarca), _cor_valida(config.get('cor'))
    else:
        nome, sigla, cor = loja.name, sigla_de(loja.name), _cor_valida(loja.primary_color)

    numero = _numero_do_app(pedido)
    return {
        'nome': nome,
        'sigla': str(sigla).upper()[:2],
        'cor': cor,
        'canal': _CANAIS.get(pedido.source or '', 'proprio'),
        'numero_no_canal': str(numero) if numero not in (None, '') else pedido.order_number,
    }
