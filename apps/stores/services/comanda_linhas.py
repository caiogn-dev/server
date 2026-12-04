"""Comanda montada no servidor: payload do pedido + layout da loja → linhas.

22/10, dono: o desenho da comanda morava no print agent (Node) e toda mudança
exigia atualizar o PC de cada loja à mão. Agora o desenho mora aqui. As linhas
são a fonte única do papel (`comanda_escpos.bytes_da_comanda`) e da prévia do
painel — o que a loja vê na tela é o que sai na impressora.

Contrato: docs/comanda-no-servidor.md (§1 layout, §2 linhas).
"""
from __future__ import annotations

import copy
import logging
import re
from decimal import Decimal, InvalidOperation

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.stores.formas_de_pagamento import ROTULOS as ROTULOS_DE_FORMA

logger = logging.getLogger(__name__)

BLOCOS = (
    'cabecalho', 'numero', 'pagamento', 'cliente', 'endereco', 'avisos',
    'itens', 'totais', 'observacao', 'mensagem', 'codigo_barras',
)
# "mensagem" nasce desligado: texto livre vazio não deve gastar papel.
_DESLIGADOS_DE_FABRICA = {'mensagem'}
SEPARADORES = ('tracejado', 'linha', 'espaco')
COLUNAS = (48, 32)
VIAS = (1, 2)
MENSAGEM_MAX = 200
# 'limpo' (04/12, dono: "centraliza, nome grande em cima, número embaixo"):
# tudo centrado, título de cada bloco em cima e o conteúdo embaixo, nome do
# cliente em tamanho triplo. 'classico' é o desenho de 22/10, mantido.
MODELOS = ('limpo', 'classico')
# 'propria': o papel sai como imagem (comanda_imagem), com a fonte Archivo —
# letra maior e mais nítida que a da impressora. 'impressora': texto ESC/POS.
FONTES = ('propria', 'impressora')

_PADRAO = {
    'versao': 1,
    'blocos': [{'id': b, 'ligado': b not in _DESLIGADOS_DE_FABRICA} for b in BLOCOS],
    'separador': 'tracejado',
    'colunas': 48,
    'vias': 1,
    'itens_grandes': False,
    'precos_nos_itens': True,
    'mensagem': '',
    'modelo': 'limpo',
    'fonte': 'propria',
}


class LayoutInvalido(ValueError):
    pass


def layout_padrao() -> dict:
    return copy.deepcopy(_PADRAO)


def _inteiro_em(dados: dict, chave: str, permitidos: tuple) -> int:
    valor = dados[chave]
    if isinstance(valor, bool):
        raise LayoutInvalido(f'{chave} inválido')
    try:
        valor = int(valor)
    except (TypeError, ValueError):
        raise LayoutInvalido(f'{chave} inválido') from None
    if valor not in permitidos:
        raise LayoutInvalido(f'{chave} precisa ser um de {permitidos}')
    return valor


def validar_layout(layout) -> dict:
    """Layout normalizado. Bloco desconhecido some; bloco faltando entra no
    fim desligado — layout salvo antes de um bloco novo continua válido."""
    if not isinstance(layout, dict):
        raise LayoutInvalido('layout precisa ser um objeto')
    saida = layout_padrao()

    if 'blocos' in layout:
        blocos = layout['blocos']
        if not isinstance(blocos, list):
            raise LayoutInvalido('blocos precisa ser uma lista')
        vistos: list[dict] = []
        for bloco in blocos:
            if not isinstance(bloco, dict) or bloco.get('id') not in BLOCOS:
                continue
            if any(v['id'] == bloco['id'] for v in vistos):
                continue
            vistos.append({'id': bloco['id'], 'ligado': bool(bloco.get('ligado', True))})
        ids = {v['id'] for v in vistos}
        vistos.extend({'id': b, 'ligado': False} for b in BLOCOS if b not in ids)
        saida['blocos'] = vistos

    if 'separador' in layout:
        if layout['separador'] not in SEPARADORES:
            raise LayoutInvalido(f'separador precisa ser um de {SEPARADORES}')
        saida['separador'] = layout['separador']
    if 'colunas' in layout:
        saida['colunas'] = _inteiro_em(layout, 'colunas', COLUNAS)
    if 'vias' in layout:
        saida['vias'] = _inteiro_em(layout, 'vias', VIAS)
    for chave in ('itens_grandes', 'precos_nos_itens'):
        if chave in layout:
            saida[chave] = bool(layout[chave])
    if 'modelo' in layout:
        if layout['modelo'] not in MODELOS:
            raise LayoutInvalido(f'modelo precisa ser um de {MODELOS}')
        saida['modelo'] = layout['modelo']
    if 'fonte' in layout:
        if layout['fonte'] not in FONTES:
            raise LayoutInvalido(f'fonte precisa ser uma de {FONTES}')
        saida['fonte'] = layout['fonte']
    if 'mensagem' in layout:
        mensagem = str(layout['mensagem'] or '').strip()
        if len(mensagem) > MENSAGEM_MAX:
            raise LayoutInvalido(f'mensagem passa de {MENSAGEM_MAX} caracteres')
        saida['mensagem'] = mensagem
    return saida


def layout_da_cozinha(layout: dict) -> dict:
    """Cozinha não vê dinheiro: sem preço nos itens, sem totais, sem pagamento,
    uma via. Espelho de `layoutDaCozinha` no painel (src/utils/comandaHtml.ts)."""
    return {
        **layout,
        'vias': 1,
        'precos_nos_itens': False,
        'blocos': [
            {**b, 'ligado': False} if b['id'] in ('totais', 'pagamento') else b
            for b in layout['blocos']
        ],
    }


def layout_da_loja(store) -> dict:
    """O salvo em `metadata['comanda']`, ou o padrão. Layout corrompido não
    pode deixar a cozinha sem comanda: cai no padrão e registra."""
    salvo = (getattr(store, 'metadata', None) or {}).get('comanda')
    if not salvo:
        return layout_padrao()
    try:
        return validar_layout(salvo)
    except LayoutInvalido as exc:
        logger.warning('Layout de comanda inválido na loja %s: %s', getattr(store, 'pk', '?'), exc)
        return layout_padrao()


# ── Papel: quebra, colunas, estilos ───────────────────────────────────────────

def _dinheiro(valor) -> str:
    try:
        numero = Decimal(str(valor if valor not in (None, '') else 0))
    except (InvalidOperation, ValueError):
        numero = Decimal('0')
    return f'R$ {numero:.2f}'.replace('.', ',')


def _dec(valor) -> Decimal:
    try:
        return Decimal(str(valor if valor not in (None, '') else 0))
    except (InvalidOperation, ValueError):
        return Decimal('0')


def _quebra(texto: str, largura: int) -> list[str]:
    """Quebra por palavra; palavra maior que a linha é cortada à força."""
    linhas: list[str] = []
    atual = ''
    for palavra in str(texto or '').split():
        while len(palavra) > largura:
            if atual:
                linhas.append(atual)
                atual = ''
            linhas.append(palavra[:largura])
            palavra = palavra[largura:]
        if not palavra:
            continue
        if atual and len(atual) + 1 + len(palavra) > largura:
            linhas.append(atual)
            atual = palavra
        else:
            atual = f'{atual} {palavra}' if atual else palavra
    if atual:
        linhas.append(atual)
    return linhas


def _linha(texto='', *, alinhar='esquerda', negrito=False, altura_dupla=False,
           largura_dupla=False, invertido=False, tipo='texto') -> dict:
    return {
        'texto': texto, 'alinhar': alinhar, 'negrito': negrito,
        'altura_dupla': altura_dupla, 'largura_dupla': largura_dupla,
        'invertido': invertido, 'tipo': tipo,
    }


class _Papel:
    def __init__(self, colunas: int):
        self.colunas = colunas

    def largura(self, largura_dupla=False) -> int:
        # Largura dupla: cada caractere ocupa duas colunas.
        return self.colunas // 2 if largura_dupla else self.colunas

    def texto(self, texto, *, recuo=0, **estilo) -> list[dict]:
        largura = self.largura(estilo.get('largura_dupla', False))
        prefixo = ' ' * recuo
        return [_linha(prefixo + parte, **estilo) for parte in _quebra(texto, largura - recuo)]

    def faixa(self, texto, **estilo) -> list[dict]:
        """Faixa invertida de ponta a ponta: o invertido pinta os espaços,
        então o texto já vem preenchido até a borda."""
        largura = self.largura(estilo.get('largura_dupla', False))
        estilo = {'negrito': True, **estilo, 'invertido': True}
        return [_linha(parte.center(largura), **{**estilo, 'alinhar': 'centro'})
                for parte in _quebra(texto, largura)]

    def duas_colunas(self, esquerda, direita, **estilo) -> dict:
        largura = self.largura(estilo.get('largura_dupla', False))
        esquerda, direita = str(esquerda or ''), str(direita or '')
        cabe = largura - len(direita) - 1
        if len(esquerda) > cabe:
            esquerda = esquerda[:max(cabe - 1, 0)] + '.'
        espaco = max(1, largura - len(esquerda) - len(direita))
        # `pares`: a imagem (fonte proporcional) alinha pelas pontas, não por espaços.
        return {**_linha(esquerda + ' ' * espaco + direita, **estilo),
                'pares': [esquerda.strip(), direita.strip()], 'pares_modo': 'pontas'}

    def separador(self, tipo: str) -> list[dict]:
        if tipo == 'espaco':
            return [_linha('', tipo='espaco')]
        if tipo == 'linha':
            return [_linha('─' * self.colunas, tipo='separador')]
        return [_linha(('- ' * (self.colunas // 2))[:self.colunas].rstrip(), tipo='separador')]


# ── Rótulos ───────────────────────────────────────────────────────────────────

# O nome da forma é o do catálogo único (painel, relatório e recibo dizem o
# mesmo); só o gateway antigo `mercadopago` é rótulo de comanda.
_FORMAS = {**ROTULOS_DE_FORMA, 'mercadopago': 'Mercado Pago', 'ifood': 'iFood', '99food': '99Food'}
_SITUACAO = {'failed': 'PAGAMENTO FALHOU', 'refunded': 'REEMBOLSADO'}
_CANAIS = {
    'whatsapp': 'WhatsApp', 'instagram': 'Instagram', 'pdv': 'PDV', 'balcao': 'balcão',
    'web': 'site', 'site': 'site', 'storefront': 'site', 'payment_link': 'link de pagamento',
    '99food': '99Food', 'ifood': 'iFood',
}
# Pedido de app: o número grande é o do app, que é o que o entregador fala.
_PREFIXO_DO_APP = {'99food': '99', 'ifood': 'iFood'}
_AVISO_MAQUININHA = 'LEVAR MAQUININHA'


def _hora_local(iso: str, formato: str) -> str:
    momento = parse_datetime(str(iso or ''))
    if momento is None:
        return ''
    if timezone.is_naive(momento):
        momento = timezone.make_aware(momento)
    return timezone.localtime(momento).strftime(formato)


def _numero_curto(numero: str) -> str:
    """Últimos 4 dígitos: é o que se grita na bancada ("cinco cinco nove zero")."""
    digitos = re.sub(r'\D', '', numero or '')
    return '#' + (digitos[-4:] if digitos else (numero or '')[-4:])


def _modo(order: dict) -> str:
    # Três modos, não dois: 'digital' (cobrança por link) não é entrega.
    modo = order.get('delivery_method') or 'delivery'
    return {'delivery': 'ENTREGA', 'pickup': 'RETIRADA'}.get(modo, 'PAGTO POR LINK')


def _agendamento(texto: str) -> str:
    partes = str(texto or '').split()
    if partes and re.fullmatch(r'\d{4}-\d{2}-\d{2}', partes[0]):
        ano, mes, dia = partes[0].split('-')
        partes[0] = f'{dia}/{mes}'
    return ' '.join(partes)


def _descontos(totals: dict, cupom: str) -> list[tuple[str, str]]:
    """Uma linha por origem do desconto, com o código do cupom garantido —
    mesma regra do `descontosComCupom` do agent."""
    lista = totals.get('descontos') if isinstance(totals.get('descontos'), list) else []
    if lista:
        pares = [
            (f"Fidelidade: {d['item']}" if d.get('tipo') == 'fidelidade' and d.get('item')
             else str(d.get('rotulo') or 'Desconto'), f"- {_dinheiro(d.get('valor'))}")
            for d in lista if isinstance(d, dict)
        ]
    elif _dec(totals.get('discount')) > 0:
        pares = [('Desconto', f"- {_dinheiro(totals.get('discount'))}")]
    else:
        pares = []
    cupom = str(cupom or '').strip()
    if not cupom or any(cupom in esquerda for esquerda, _ in pares):
        return pares
    if len(pares) == 1 and pares[0][0] == 'Desconto':
        return [(f'Cupom {cupom}', pares[0][1])]
    return [*pares, (f'Cupom {cupom}', '')]


def _e_remocao(texto: str) -> bool:
    return bool(re.match(r'^\s*(sem|remover|tirar)\b', texto, re.IGNORECASE))


# ── Blocos ────────────────────────────────────────────────────────────────────

def _bloco_cabecalho(p: _Papel, payload: dict, layout: dict) -> list[dict]:
    loja = payload.get('store') or {}
    linhas = []
    logo = loja.get('logo_escpos')
    if isinstance(logo, dict) and logo.get('data') and logo.get('width') and logo.get('height'):
        # Selo da loja: com quatro lojas na mesma impressora, separa as comandas.
        # A prévia pode ignorar; o ESC/POS despeja o bitmap (GS v 0).
        linhas.append({**_linha('', alinhar='centro', tipo='logo'), 'logo': logo})
    linhas += p.texto(str(loja.get('name') or 'LOJA').upper(), alinhar='centro', negrito=True)
    return linhas


def _bloco_numero(p: _Papel, payload: dict, layout: dict) -> list[dict]:
    order = payload.get('order') or {}
    numero = str(order.get('order_number') or '')
    curto, modo = _numero_curto(numero), _modo(order)
    prefixo = _PREFIXO_DO_APP.get(order.get('source') or '')
    if prefixo and order.get('numero_do_app'):
        curto = f"{prefixo} #{order['numero_do_app']}"
    grande = {'negrito': True, 'altura_dupla': True, 'largura_dupla': True}
    if len(curto) + 1 + len(modo) <= p.largura(True):
        linhas = [p.duas_colunas(curto, modo, **grande)]
    else:
        linhas = [*p.texto(curto, alinhar='centro', **grande), *p.texto(modo, alinhar='centro', **grande)]
    if numero:
        linhas += p.texto(f'Pedido {numero}', alinhar='centro')
    canal = _CANAIS.get(order.get('source') or '', '')
    contexto = '  '.join(filter(None, [
        _hora_local(order.get('created_at'), '%d/%m/%Y %H:%M'),
        f'via {canal}' if canal else '',
    ]))
    if contexto:
        linhas += p.texto(contexto, alinhar='centro')
    return linhas


def _bloco_pagamento(p: _Papel, payload: dict, layout: dict) -> list[dict]:
    order = payload.get('order') or {}
    totals = payload.get('totals') or {}
    metodo = order.get('payment_method') or ''
    forma = _FORMAS.get(metodo, metodo.upper())
    total = _dec(totals.get('total'))
    linhas: list[dict] = []

    if order.get('payment_status') == 'paid':
        linhas += p.texto(' · '.join(filter(None, ['PAGO', forma])), alinhar='centro', negrito=True, altura_dupla=True)
    elif total <= 0 or metodo == 'sem_cobranca':
        linhas += p.texto('SEM COBRANCA', alinhar='centro', negrito=True, altura_dupla=True)
    else:
        # O grito vem antes de tudo: quem entrega precisa saber que vai cobrar.
        largura = p.largura()
        cobrar = p.duas_colunas(' COBRAR', f'{_dinheiro(total)} ', negrito=True, altura_dupla=True, invertido=True)
        cobrar['texto'] = cobrar['texto'].ljust(largura)
        linhas.append(cobrar)
        if metodo == 'card_on_delivery':
            forma = f'{forma} - levar maquininha'
        if forma:
            linhas += p.texto(forma, alinhar='centro', negrito=True)
        situacao = _SITUACAO.get(order.get('payment_status') or '')
        if situacao:
            linhas += p.texto(situacao, alinhar='centro', negrito=True)

    # Troco: None = ninguém perguntou; 0 = cliente disse que não precisa.
    troco_para = order.get('change_for')
    if troco_para not in (None, ''):
        if _dec(troco_para) == 0:
            linhas += p.texto('SEM TROCO', alinhar='centro', negrito=True)
        else:
            levar = order.get('change_due')
            levar = _dec(levar) if levar not in (None, '') else max(Decimal('0'), _dec(troco_para) - total)
            linhas += p.texto(f'Troco para {_dinheiro(troco_para)}', alinhar='centro', negrito=True)
            linhas += p.texto(f'LEVAR {_dinheiro(levar)}', alinhar='centro', negrito=True, altura_dupla=True)
    return linhas


def _bloco_cliente(p: _Papel, payload: dict, layout: dict) -> list[dict]:
    cliente = payload.get('customer') or {}
    nome = str(cliente.get('name') or '').strip().upper()
    try:
        pedidos = int(cliente.get('pedidos'))
    except (TypeError, ValueError):
        pedidos = 0
    estilo = {'negrito': True, 'altura_dupla': True}
    linhas: list[dict] = []
    etiqueta = f'{pedidos}º pedido' if pedidos >= 2 else ''
    if nome and etiqueta and len(nome) + 1 + len(etiqueta) <= p.largura():
        linhas.append(p.duas_colunas(nome, etiqueta, **estilo))
    else:
        if nome:
            linhas += p.texto(nome, **estilo)
        if etiqueta:
            linhas += p.texto(etiqueta, alinhar='direita', negrito=True)
    if pedidos == 1:
        # Cliente novo: a loja quer caprichar, então salta aos olhos.
        linhas += p.faixa('1º PEDIDO · CLIENTE NOVO')
    if cliente.get('phone'):
        linhas += p.texto(str(cliente['phone']))
    return linhas


def _bloco_endereco(p: _Papel, payload: dict, layout: dict) -> list[dict]:
    order = payload.get('order') or {}
    if (order.get('delivery_method') or 'delivery') != 'delivery':
        return []
    linhas: list[dict] = []
    for i, parte in enumerate(payload.get('address_lines') or []):
        # A 2ª linha é complemento - bairro/quadra: é o que o entregador procura.
        if i == 1:
            linhas += p.texto(str(parte), negrito=True, altura_dupla=True)
        else:
            linhas += p.texto(str(parte))
    if order.get('delivery_notes'):
        linhas += p.texto(f"Ref: {order['delivery_notes']}")
    return linhas


def _bloco_avisos(p: _Papel, payload: dict, layout: dict) -> list[dict]:
    order = payload.get('order') or {}
    linhas: list[dict] = []
    agendado = _agendamento(order.get('scheduled_for') or '')
    if agendado:
        linhas += p.faixa(f'AGENDADO {agendado}')
    aviso = payload.get('address_warning') or []
    if aviso:
        linhas += p.faixa('!! CONFERIR ENDERECO !!')
        for parte in aviso[1:]:
            linhas += p.texto(str(parte), alinhar='centro', negrito=True)
    notas = str(order.get('internal_notes') or '').strip()
    pagamento_ligado = any(b['id'] == 'pagamento' and b['ligado'] for b in layout['blocos'])
    if pagamento_ligado and notas.startswith(_AVISO_MAQUININHA):
        # O bloco de pagamento já diz "levar maquininha"; sem ele, o aviso fica.
        notas = notas.split(' | ', 1)[1] if ' | ' in notas else ''
    if notas:
        linhas += p.faixa('!! ATENCAO DA LOJA !!')
        linhas += p.texto(notas, alinhar='centro', negrito=True)
    return linhas


def _bloco_itens(p: _Papel, payload: dict, layout: dict) -> list[dict]:
    itens = payload.get('items') or []
    if not itens:
        return []
    preparo = payload.get('template') == 'prep_ticket'
    unidades = sum(int(i.get('qty') or 1) for i in itens)
    linhas = p.texto(f"{unidades} {'ITEM' if unidades == 1 else 'ITENS'}", alinhar='centro', negrito=True)
    largura = p.largura()
    for n, item in enumerate(itens):
        if n:
            linhas.append(_linha('', tipo='espaco'))
        cabeca = f"{item.get('qty') or 1} x "
        preco = _dinheiro(item.get('subtotal')) if layout['precos_nos_itens'] else ''
        estilo = {'negrito': True, 'altura_dupla': layout['itens_grandes']}
        partes = _quebra(str(item.get('name') or ''), largura - len(cabeca) - (len(preco) + 1 if preco else 0))
        primeira = cabeca + (partes[0] if partes else '')
        linhas.append(p.duas_colunas(primeira, preco, **estilo) if preco else _linha(primeira, **estilo))
        for resto in partes[1:]:
            linhas.append(_linha(' ' * len(cabeca) + resto, **estilo))

        if preparo:
            for prep in item.get('prep') or []:
                linhas += p.texto(str(prep), recuo=4, negrito=str(prep).startswith('>>'))
        for detalhe in item.get('details') or []:
            detalhe = '[COMBO]' if detalhe == 'COMBO' else str(detalhe)
            if _e_remocao(detalhe):
                # Remoção é o que mais volta para a cozinha: invertida.
                linhas += [_linha(f' {t} ', invertido=True, negrito=True) for t in _quebra(detalhe, largura - 2)]
            else:
                linhas += p.texto(detalhe, recuo=4)
        if item.get('notes'):
            texto = f"OBS: {str(item['notes']).upper()}"
            linhas += [_linha(f' {t} ', invertido=True, negrito=True) for t in _quebra(texto, largura - 2)]
    return linhas


def _bloco_totais(p: _Papel, payload: dict, layout: dict) -> list[dict]:
    totals = payload.get('totals') or {}
    order = payload.get('order') or {}
    linhas = [p.duas_colunas('Subtotal', _dinheiro(totals.get('subtotal')))]
    if _dec(totals.get('delivery_fee')) > 0:
        linhas.append(p.duas_colunas('Entrega', _dinheiro(totals.get('delivery_fee'))))
    if _dec(totals.get('voucher_fee')) > 0:
        # Sem a linha, itens + entrega não batem com o TOTAL e o caixa acha que errou.
        linhas.append(p.duas_colunas('Acrescimo vale', _dinheiro(totals.get('voucher_fee'))))
    for esquerda, direita in _descontos(totals, order.get('coupon_code')):
        linhas.append(p.duas_colunas(esquerda, direita))
    linhas.append(p.duas_colunas('TOTAL', _dinheiro(totals.get('total')), negrito=True, altura_dupla=True))
    return linhas


def _bloco_observacao(p: _Papel, payload: dict, layout: dict) -> list[dict]:
    notas = str((payload.get('order') or {}).get('customer_notes') or '').strip()
    if not notas:
        return []
    return [*p.texto('OBSERVACAO DO CLIENTE', alinhar='centro', negrito=True),
            *p.texto(notas, alinhar='centro', negrito=True)]


def _bloco_mensagem(p: _Papel, payload: dict, layout: dict) -> list[dict]:
    return p.texto(layout.get('mensagem') or '', alinhar='centro')


def _bloco_codigo_barras(p: _Papel, payload: dict, layout: dict) -> list[dict]:
    numero = str((payload.get('order') or {}).get('order_number') or '')
    # CODE128 B só leva ASCII imprimível; 22 é o que cabe em 80 mm.
    codigo = re.sub(r'[^\x20-\x7e]', '', numero)[:22]
    if not codigo:
        return []
    return [_linha(codigo, alinhar='centro', tipo='codigo_barras'), *p.texto(numero, alinhar='centro')]


# ── Modelo "limpo" (estilo 99Food) ───────────────────────────────────────────

_MESES = ('jan', 'fev', 'mar', 'abr', 'mai', 'jun', 'jul', 'ago', 'set', 'out', 'nov', 'dez')
_MODO_LIMPO = {'delivery': 'Entrega', 'pickup': 'Retirada no balcão'}


def _centro(p: _Papel, texto, escala: int = 1, **estilo) -> list[dict]:
    """Texto centrado em 1x, 2x (largura+altura) ou 3x. As linhas 3x também
    levam altura/largura dupla: quem não conhece `escala` vê ao menos 2x."""
    if escala >= 2:
        estilo = {**estilo, 'altura_dupla': True, 'largura_dupla': True}
    extra = {'escala': escala} if escala >= 3 else {}
    largura = max(1, p.colunas // escala)
    return [{**_linha(parte, alinhar='centro', **estilo), **extra}
            for parte in _quebra(texto, largura)]


def _grande(p: _Papel, texto, escala: int, **estilo) -> list[dict]:
    """O maior tamanho em que o texto cabe numa linha só (nome, número)."""
    texto = str(texto or '').strip()
    for tamanho in range(escala, 1, -1):
        if len(texto) <= p.colunas // tamanho:
            return _centro(p, texto, tamanho, **estilo)
    return _centro(p, texto, 1, altura_dupla=True, **estilo)


def _titulo(p: _Papel, texto: str) -> list[dict]:
    """Título do bloco em cima ("CLIENTE"), conteúdo centrado embaixo."""
    return [{**l, 'rotulo': True} for l in _centro(p, texto.upper(), negrito=True)]


def _caixa(p: _Papel, texto: str, **estilo) -> list[dict]:
    """Texto centrado numa moldura (o modo do pedido). Na imagem, a moldura é
    um retângulo de verdade: `caixa` marca topo, miolo e base."""
    largura = p.largura()
    miolo = largura - 4
    linhas = [{**_linha('┌' + '─' * (largura - 2) + '┐', tipo='separador'), 'caixa': 'topo'}]
    for parte in _quebra(texto, miolo):
        linhas.append({**_linha('│ ' + parte.center(miolo) + ' │', alinhar='centro', **estilo),
                       'caixa': 'miolo', 'texto_puro': parte})
    linhas.append({**_linha('└' + '─' * (largura - 2) + '┘', tipo='separador'), 'caixa': 'base'})
    return linhas


def _quando(iso: str) -> str:
    momento = parse_datetime(str(iso or ''))
    if momento is None:
        return ''
    if timezone.is_naive(momento):
        momento = timezone.make_aware(momento)
    local = timezone.localtime(momento)
    return f'{local.day:02d}/{_MESES[local.month - 1]} {local:%H:%M}'


# Pedido de app: o integrador junta tudo em `delivery_notes` separado por " | "
# (contato, código, forma, cupom, CPF). No papel cada coisa vai para o seu lugar.
_CODIGO_DO_APP = re.compile(r'^C[óo]digo de (coleta|entrega|retirada)\s*:\s*(\S+)', re.IGNORECASE)
_PAGAMENTO_DO_APP = re.compile(r'^(.+?)\s*\((pago online|cobrar na entrega)\)', re.IGNORECASE)
_CUPOM_DO_APP = re.compile(r'^Cupom\s+R\$\s*([\d.,]+)(?:\s*\((.*)\))?', re.IGNORECASE)
_PATROCINIO = re.compile(r'(iFood|loja|99)\s+R\$\s*([\d.,]+)', re.IGNORECASE)


def _reais_do_texto(texto: str) -> Decimal:
    return _dec(str(texto or '0').replace('.', '').replace(',', '.'))


def _notas_do_app(order: dict) -> dict:
    """Separa as notas do iFood/99. Pedido nosso: tudo vira 'resto'."""
    saida = {'codigo': None, 'contato': '', 'forma': '', 'cupons': [], 'documento': '', 'resto': []}
    notas = str(order.get('delivery_notes') or '')
    if (order.get('source') or '') not in _PREFIXO_DO_APP:
        saida['resto'] = [notas] if notas.strip() else []
        return saida
    for parte in (x.strip() for x in notas.split('|')):
        if not parte:
            continue
        codigo = _CODIGO_DO_APP.match(parte)
        pagamento = _PAGAMENTO_DO_APP.match(parte)
        cupom = _CUPOM_DO_APP.match(parte)
        if codigo:
            saida['codigo'] = (f'Código de {codigo.group(1).lower()}', codigo.group(2))
        elif parte.lower().startswith('ligar para'):
            saida['contato'] = parte[len('ligar para'):].strip()
        elif parte.upper().startswith('CPF/CNPJ NA NOTA'):
            saida['documento'] = parte.split(':', 1)[-1].strip()
        elif cupom:
            quem = _PATROCINIO.findall(cupom.group(2) or '')
            if quem:
                for nome, valor in quem:
                    dono = 'pela loja' if nome.lower() == 'loja' else f'pelo {nome}'
                    rotulo = f'Cupom pago {dono}'
                    # Dois cupons do mesmo patrocinador viram uma linha (soma).
                    ja = next((i for i, (r, _) in enumerate(saida['cupons']) if r == rotulo), None)
                    if ja is None:
                        saida['cupons'].append((rotulo, _reais_do_texto(valor)))
                    else:
                        saida['cupons'][ja] = (rotulo, saida['cupons'][ja][1] + _reais_do_texto(valor))
            else:
                saida['cupons'].append(('Cupom', _reais_do_texto(cupom.group(1))))
        elif pagamento:
            # "PIX (pago online) R$ 46,67" → "PIX"; repetição do iFood ("PIX PIX") some.
            nomes = pagamento.group(1).split()
            saida['forma'] = ' '.join(dict.fromkeys(nomes))
        else:
            saida['resto'].append(parte)
    return saida


def _nome_legivel(nome: str) -> str:
    nome = str(nome or '').strip()
    return nome.title() if nome.isupper() else nome  # iFood manda "MASTER TESTE"


def _nome_curto(nome: str) -> str:
    """Nome e inicial do sobrenome: cabe em tamanho triplo e não expõe à toa."""
    pedacos = _nome_legivel(nome).split()
    if len(pedacos) > 1:
        return f'{pedacos[0]} {pedacos[-1][0]}.'
    return pedacos[0] if pedacos else ''


def _valor_centrado(p: _Papel, rotulo: str, valor: str, **estilo) -> dict:
    """"Subtotal  R$ 54,54" no meio da linha, nada encostado nas bordas."""
    texto = f'{rotulo}  {valor}'.strip()
    if len(texto) > p.largura():
        texto = texto[:p.largura()]
    return {**_linha(texto, alinhar='centro', **estilo), 'pares': [rotulo, valor], 'pares_modo': 'centro'}


def _limpo_cabecalho(p, payload, layout):
    loja = payload.get('store') or {}
    linhas = []
    logo = loja.get('logo_escpos')
    if isinstance(logo, dict) and logo.get('data') and logo.get('width') and logo.get('height'):
        linhas.append({**_linha('', alinhar='centro', tipo='logo'), 'logo': logo})
    linhas += _centro(p, str(loja.get('name') or 'Loja'), negrito=True, altura_dupla=True)
    return linhas


def _limpo_numero(p, payload, layout):
    """Nome do cliente ENORME, o número logo embaixo, o modo na caixa."""
    order = payload.get('order') or {}
    numero = str(order.get('order_number') or '')
    curto = _numero_curto(numero)
    prefixo = _PREFIXO_DO_APP.get(order.get('source') or '')
    if prefixo and order.get('numero_do_app'):
        curto = f"{prefixo} #{order['numero_do_app']}"
    else:
        curto = f'Pedido {curto}'
    linhas: list[dict] = []
    nome = _nome_curto((payload.get('customer') or {}).get('name'))
    if nome:
        linhas += _grande(p, nome, 3, negrito=True)
    linhas += _grande(p, curto, 2, negrito=True)
    modo = (order.get('delivery_method') or 'delivery')
    rotulo = _MODO_LIMPO.get(modo, 'Pagamento por link').upper()
    agendado = _agendamento(order.get('scheduled_for') or '')
    if agendado:
        rotulo = f'{rotulo} · AGENDADO {agendado}'
    linhas += _caixa(p, rotulo, negrito=True, altura_dupla=True)
    codigo = _notas_do_app(order)['codigo']
    if codigo:
        # O entregador do app pede este código na porta.
        linhas += _titulo(p, codigo[0])
        linhas += _grande(p, codigo[1], 3, negrito=True)
    canal = _CANAIS.get(order.get('source') or '', '')
    contexto = ' · '.join(filter(None, [f'Pedido {numero}' if numero else '', f'via {canal}' if canal else '']))
    if contexto:
        linhas += _centro(p, contexto)
    return linhas


def _limpo_cliente(p, payload, layout):
    cliente = payload.get('customer') or {}
    try:
        pedidos = int(cliente.get('pedidos'))
    except (TypeError, ValueError):
        pedidos = 0
    app = _notas_do_app(payload.get('order') or {})
    corpo: list[dict] = []
    nome = _nome_legivel(cliente.get('name'))
    if nome:
        corpo += _centro(p, nome, negrito=True, altura_dupla=True)
    if cliente.get('phone'):
        corpo += _centro(p, str(cliente['phone']), negrito=True)
    if app['contato']:
        # Telefone virtual do app: é para LIGAR, não é o número do cliente.
        corpo += _centro(p, f"Ligar: {app['contato']}")
    if app['documento']:
        corpo += _centro(p, f"CPF na nota: {app['documento']}")
    if pedidos >= 2:
        corpo += _centro(p, f'{pedidos}º pedido')
    linhas: list[dict] = []
    if pedidos == 1:
        linhas += p.faixa('1º PEDIDO · CLIENTE NOVO')
    if corpo:
        linhas += _titulo(p, 'Cliente') + corpo
    return linhas


def _limpo_endereco(p, payload, layout):
    order = payload.get('order') or {}
    if (order.get('delivery_method') or 'delivery') != 'delivery':
        return []
    partes = [re.sub(r'\s*/\s*0{8}$', '', str(x)).strip()
              for x in (payload.get('address_lines') or []) if str(x).strip()]
    if not partes:
        return []
    linhas = _titulo(p, 'Endereço')
    # Rua e número grandes; a 2ª linha (complemento · bairro) em negrito:
    # é o que o entregador procura.
    linhas += _centro(p, partes[0], negrito=True, altura_dupla=True)
    for i, parte in enumerate(partes[1:], start=1):
        linhas += _centro(p, parte, negrito=(i == 1))
    for resto in _notas_do_app(order)['resto']:
        linhas += _centro(p, f'Ref: {resto}')
    return linhas


def _limpo_observacao(p, payload, layout):
    notas = str((payload.get('order') or {}).get('customer_notes') or '').strip()
    if not notas:
        return []
    return [*_titulo(p, '“ Observações do pedido ”'), *_centro(p, notas, negrito=True, altura_dupla=True)]


def _limpo_itens(p, payload, layout):
    itens = payload.get('items') or []
    if not itens:
        return []
    preparo = payload.get('template') == 'prep_ticket'
    unidades = sum(int(i.get('qty') or 1) for i in itens)
    linhas: list[dict] = _titulo(p, f"{unidades} {'item' if unidades == 1 else 'itens'}")
    for n, item in enumerate(itens):
        if n:
            linhas.append(_linha('', tipo='espaco'))
        nome = f"{item.get('qty') or 1}x {item.get('name') or ''}"
        # Item é o que a cozinha lê de longe: letra alta sempre; "itens
        # grandes" dobra também a largura.
        estilo = {'negrito': True, 'altura_dupla': True}
        if layout['itens_grandes']:
            linhas += _centro(p, nome, 2, negrito=True)
            if layout['precos_nos_itens']:
                linhas += _centro(p, _dinheiro(item.get('subtotal')), 2, negrito=True)
        elif layout['precos_nos_itens']:
            preco = _dinheiro(item.get('subtotal'))
            if len(nome) + 2 + len(preco) <= p.largura():
                linhas.append(_valor_centrado(p, nome, preco, **estilo))
            else:
                linhas += _centro(p, nome, **estilo) + _centro(p, preco, **estilo)
        else:
            linhas += _centro(p, nome, **estilo)
        if preparo:
            for prep in item.get('prep') or []:
                linhas += _centro(p, str(prep), negrito=str(prep).startswith('>>'))
        linhas += _detalhes_limpos(p, item.get('details') or [])
        if item.get('notes'):
            linhas += p.faixa(f"OBS: {str(item['notes']).upper()}")
    return linhas


def _marcadores(p: _Papel, nomes: list) -> list[dict]:
    """Um ingrediente por marcador; em 80 mm, duas colunas quando cabem,
    cada uma centrada na sua metade."""
    itens = [f'• {n}' for n in nomes if n]
    meia = p.largura() // 2
    if p.colunas >= 48 and itens and all(len(i) <= meia - 1 for i in itens):
        linhas = []
        for i in range(0, len(itens), 2):
            par = itens[i:i + 2]
            if len(par) == 1:
                linhas.append(_linha(par[0], alinhar='centro'))
            else:
                linhas.append({**_linha((par[0].center(meia) + par[1].center(meia)).rstrip()),
                               'pares': par, 'pares_modo': 'metades'})
        return linhas
    linhas: list[dict] = []
    for item in itens:
        linhas += _centro(p, item)
    return linhas


_PECA_DO_COMBO = re.compile(r'^(\d+)\s*x\s+(.+)$')


def _detalhes_limpos(p: _Papel, detalhes: list) -> list[dict]:
    """Monte sua salada legível: o papel ("Base", "Proteína") vira título e
    os ingredientes viram marcadores. A lista corrida do iFood ("Mostarda e
    Mel, Batata rústica, …") também vira marcadores."""
    linhas: list[dict] = []
    grupos: list[tuple[str, list[str]]] = []

    def descarregar():
        for titulo, nomes in grupos:
            if nomes and all(_PECA_DO_COMBO.match(n) for n in nomes):
                # Peça de combo ("1x Queridinha"): em pilha, à esquerda, e sem
                # repetir o grupo quando ele tem o mesmo nome da peça (04/12).
                repetido = all(_PECA_DO_COMBO.match(n).group(2).strip().lower() == titulo.strip().lower()
                               for n in nomes)
                if titulo and not repetido:
                    linhas.extend(p.texto(f'{titulo}:', recuo=2))
                for n in nomes:
                    linhas.extend(p.texto(n, recuo=2, negrito=True))
                continue
            if titulo:
                linhas.extend(_centro(p, titulo.upper(), negrito=True))
            linhas.extend(_marcadores(p, nomes))
        grupos.clear()

    for bruto in detalhes:
        detalhe = '[COMBO]' if bruto == 'COMBO' else str(bruto)
        texto = detalhe.strip()
        if _e_remocao(texto):
            descarregar()
            linhas += p.faixa(texto.upper())
            continue
        papel, _, resto = texto.partition(':')
        if resto.strip() and len(papel) <= 24 and not papel.strip().endswith(')'):
            nomes = [n.strip() for n in resto.split(',') if n.strip()]
            if grupos and grupos[-1][0] == papel.strip():
                grupos[-1][1].extend(nomes)
            else:
                grupos.append((papel.strip(), nomes))
            continue
        if texto.endswith(':'):
            grupos.append((texto[:-1], []))
            continue
        if texto.count(',') >= 2:
            grupos.append(('', [n.strip() for n in texto.split(',') if n.strip()]))
            continue
        if detalhe.startswith('  ') and grupos:
            grupos[-1][1].append(texto)
            continue
        descarregar()
        linhas += _centro(p, texto)
    descarregar()
    return linhas


def _troco(p: _Papel, order: dict, total: Decimal) -> list[dict]:
    # Troco: None = ninguém perguntou; 0 = cliente disse que não precisa.
    troco_para = order.get('change_for')
    if troco_para in (None, ''):
        return []
    if _dec(troco_para) == 0:
        return _centro(p, 'Sem troco', negrito=True)
    levar = order.get('change_due')
    levar = _dec(levar) if levar not in (None, '') else max(Decimal('0'), _dec(troco_para) - total)
    return [*_centro(p, f'Troco para {_dinheiro(troco_para)}', negrito=True),
            *_centro(p, f'LEVAR {_dinheiro(levar)} DE TROCO', negrito=True, altura_dupla=True)]


def _limpo_totais(p, payload, layout):
    """Subtotal · ajustes · TOTAL grande · como pagou · quanto cobrar na porta."""
    totals = payload.get('totals') or {}
    order = payload.get('order') or {}
    total = _dec(totals.get('total'))
    linhas = [_valor_centrado(p, 'Subtotal', _dinheiro(totals.get('subtotal')))]
    if _dec(totals.get('delivery_fee')) > 0:
        linhas.append(_valor_centrado(p, 'Taxa de entrega', _dinheiro(totals.get('delivery_fee'))))
    if _dec(totals.get('voucher_fee')) > 0:
        linhas.append(_valor_centrado(p, 'Acréscimo do vale', _dinheiro(totals.get('voucher_fee'))))
    app = _notas_do_app(order)
    soma_cupons = sum((v for _, v in app['cupons']), Decimal('0'))
    if app['cupons'] and soma_cupons == _dec(totals.get('discount')):
        # Quem pagou o cupom (iFood x loja) muda o repasse: linha por patrocinador.
        for rotulo, valor in app['cupons']:
            linhas.append(_valor_centrado(p, rotulo, f'-{_dinheiro(valor)}'))
    else:
        for esquerda, direita in _descontos(totals, order.get('coupon_code')):
            linhas.append(_valor_centrado(p, esquerda, direita.replace('- ', '-')))
    linhas += p.separador(layout['separador'])
    linhas += _titulo(p, 'Total do pedido')
    linhas += _centro(p, _dinheiro(total), 2, negrito=True)
    metodo = order.get('payment_method') or ''
    forma = _FORMAS.get(metodo, metodo.upper() if metodo else '')
    pago = order.get('payment_status') == 'paid' or total <= 0 or metodo == 'sem_cobranca'
    if pago:
        if forma and total > 0:
            via = f"{forma} · {app['forma']}" if app['forma'] and app['forma'].lower() != forma.lower() else forma
            linhas += _centro(p, f'Pago · {via}')
        linhas += p.faixa('NADA A COBRAR', altura_dupla=True)
        return linhas
    linhas += p.faixa(f'COBRAR {_dinheiro(total)}', altura_dupla=True, largura_dupla=True)
    if metodo == 'card_on_delivery':
        forma = f'{forma} · levar maquininha'
    if forma:
        linhas += _centro(p, forma, negrito=True)
    situacao = _SITUACAO.get(order.get('payment_status') or '')
    if situacao:
        linhas += _centro(p, situacao, negrito=True)
    linhas += _troco(p, order, total)
    return linhas


def _limpo_pagamento(p, payload, layout):
    """Com os totais ligados, a cobrança sai lá no fecho (COBRAR, forma,
    troco). Sem eles (via da cozinha), sai aqui o mínimo para a porta."""
    totais_ligado = any(b['id'] == 'totais' and b['ligado'] for b in layout['blocos'])
    if totais_ligado:
        return []
    order = payload.get('order') or {}
    total = _dec((payload.get('totals') or {}).get('total'))
    metodo = order.get('payment_method') or ''
    if order.get('payment_status') == 'paid' or total <= 0 or metodo == 'sem_cobranca':
        return _centro(p, 'PAGO', negrito=True, altura_dupla=True)
    return _bloco_pagamento(p, payload, layout)


_BLOCOS_LIMPOS = {
    'cabecalho': _limpo_cabecalho, 'numero': _limpo_numero, 'cliente': _limpo_cliente,
    'endereco': _limpo_endereco, 'observacao': _limpo_observacao, 'itens': _limpo_itens,
    'totais': _limpo_totais, 'pagamento': _limpo_pagamento,
}


_BLOCOS = {
    'cabecalho': _bloco_cabecalho, 'numero': _bloco_numero, 'pagamento': _bloco_pagamento,
    'cliente': _bloco_cliente, 'endereco': _bloco_endereco, 'avisos': _bloco_avisos,
    'itens': _bloco_itens, 'totais': _bloco_totais, 'observacao': _bloco_observacao,
    'mensagem': _bloco_mensagem, 'codigo_barras': _bloco_codigo_barras,
}


def linhas_da_comanda(payload: dict, layout: dict) -> list[dict]:
    """Payload de `build_order_print_payload` + layout validado → linhas."""
    p = _Papel(layout['colunas'])
    limpo = layout.get('modelo', 'limpo') == 'limpo'
    desenho = {**_BLOCOS, **_BLOCOS_LIMPOS} if limpo else _BLOCOS
    ordem = list(layout['blocos'])
    if limpo:
        # O recado do cliente vem ANTES dos itens — é lido por quem
        # monta, não por quem confere o total.
        ids = [b['id'] for b in ordem]
        if 'observacao' in ids and 'itens' in ids and ids.index('observacao') > ids.index('itens'):
            obs = ordem.pop(ids.index('observacao'))
            ordem.insert([b['id'] for b in ordem].index('itens'), obs)
    blocos = [
        desenho[b['id']](p, payload, layout)
        for b in ordem if b['ligado'] and b['id'] in desenho
    ]
    linhas: list[dict] = []
    for bloco in filter(None, blocos):
        if linhas:
            linhas += p.separador(layout['separador'])
        linhas += bloco

    loja = (payload.get('store') or {}).get('name') or ''
    hora = _hora_local(payload.get('generated_at'), '%H:%M:%S') or timezone.localtime().strftime('%H:%M:%S')
    linhas.append(_linha('', tipo='espaco'))
    if limpo:
        feito = _quando((payload.get('order') or {}).get('created_at'))
        if feito:
            linhas += _centro(p, f'Pedido feito {feito}')
    linhas += p.texto(' · '.join(filter(None, [f'Impresso {hora}', loja])), alinhar='centro')
    linhas.append(_linha('', tipo='corte'))
    return linhas


def pedido_de_exemplo(store=None) -> dict:
    """Pedido fictício para a prévia de loja sem pedido nenhum. Mostra o
    máximo de blocos de uma vez: cobrança, cupom, remoção, observação."""
    loja = {
        'name': getattr(store, 'name', None) or 'Sua Loja',
        'phone': getattr(store, 'phone', '') or '',
        'logo_escpos': None,
    }
    agora = timezone.now().isoformat()
    return {
        'template': 'kitchen_ticket',
        'generated_at': agora,
        'store': loja,
        'order': {
            'order_number': 'EX-2610221234', 'created_at': agora, 'scheduled_for': '',
            'delivery_method': 'delivery', 'payment_method': 'card_on_delivery',
            'payment_status': 'pending', 'source': 'whatsapp', 'coupon_code': 'BEMVINDO10',
            'customer_notes': 'Tocar o interfone, por favor.', 'internal_notes': '',
            'delivery_notes': '', 'change_for': None, 'change_due': None,
        },
        'customer': {'name': 'Ana Paula Souza', 'phone': '(63) 98888-1234', 'pedidos': 3},
        'address_lines': ['Rua das Palmeiras, nº 145', 'Apto 302 - Plano Diretor Sul', 'Palmas / TO'],
        'address_warning': [],
        'items': [
            {'type': 'item', 'qty': 1, 'name': 'Salada Caesar Grande', 'unit_price': '42.90',
             'subtotal': '42.90', 'details': ['Proteína: Frango grelhado', 'Sem cebola'],
             'ingredients': [], 'prep': [], 'notes': ''},
            {'type': 'item', 'qty': 2, 'name': 'Suco de Laranja 500ml', 'unit_price': '12.00',
             'subtotal': '24.00', 'details': [], 'ingredients': [], 'prep': [], 'notes': ''},
        ],
        'totals': {
            'subtotal': '66.90', 'discount': '6.69', 'delivery_fee': '8.00', 'voucher_fee': '0.00',
            'total': '68.21',
            'descontos': [{'tipo': 'cupom', 'rotulo': 'Cupom BEMVINDO10', 'valor': '6.69', 'codigo': 'BEMVINDO10'}],
        },
    }
