"""
Services for automatic print job generation and agent orchestration.
"""
from __future__ import annotations

from datetime import timedelta
import base64
import logging
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.stores.services.descontos_do_pedido import descontos_do_pedido
from apps.stores.services.pedidos_do_cliente import numero_do_pedido_do_cliente
from apps.stores.models import StoreOrder, StorePrintAgent, StorePrintJob

logger = logging.getLogger(__name__)


# Largura/altura máxima do selo no papel de 80mm. 96 dots ~ 12mm: grande o
# bastante para reconhecer a loja de longe, pequeno o bastante para não comer
# meia comanda. Múltiplo de 8 porque o GS v 0 empacota 8 pixels por byte.
LOGO_MAX_DOTS = 96
LOGO_CACHE_SECONDS = 60 * 60 * 24


def build_store_logo_escpos(store) -> dict | None:
    """Logo da loja como bitmap 1 bit, pronto para o `GS v 0` do print agent.

    A conversão vive aqui, e não no agent, por três motivos: o Pillow já está
    instalado, o resultado é cacheável por loja, e o agent continua sem
    dependência de imagem — ele só decodifica base64 e despeja os bytes.

    Devolve None quando a loja não tem logo; o agent cai no nome em corpo
    duplo e a comanda sai igual.
    """
    logo_file = getattr(store, 'logo', None)
    if not logo_file:
        return None

    # O nome do arquivo entra na chave: trocar a logo no painel gera um nome
    # novo, então o cache velho é abandonado sozinho.
    cache_key = f'print:logo:{store.pk}:{LOGO_MAX_DOTS}:{logo_file.name}'
    cached = cache.get(cache_key)
    if cached is not None:
        return cached or None

    result = None
    try:
        from PIL import Image, ImageOps

        with logo_file.open('rb') as fh:
            image = Image.open(fh)
            image.load()

        # PNG com transparência vira preto sólido no 'L' se não achatar antes.
        if image.mode in ('RGBA', 'LA', 'P'):
            image = image.convert('RGBA')
            image = Image.alpha_composite(
                Image.new('RGBA', image.size, (255, 255, 255, 255)), image
            )

        image = ImageOps.autocontrast(image.convert('L'), cutoff=2)

        ratio = min(LOGO_MAX_DOTS / image.width, LOGO_MAX_DOTS / image.height)
        width = max(8, (int(image.width * ratio) // 8) * 8)
        height = max(1, int(image.height * ratio))
        image = image.resize((width, height), Image.LANCZOS)

        # convert('1') aplica Floyd-Steinberg: sem dithering, foto vira mancha.
        bitmap = image.convert('1').tobytes()
        # No Pillow o bit 1 é branco; no ESC/POS o bit 1 é ponto impresso.
        inverted = bytes((~b) & 0xFF for b in bitmap)

        if len(inverted) == (width // 8) * height:
            result = {
                'width': width,
                'height': height,
                'data': base64.b64encode(inverted).decode('ascii'),
            }
    except Exception as exc:  # noqa: BLE001 — logo quebrada não pode derrubar comanda
        logger.warning('Logo ESC/POS falhou para a loja %s: %s', store.pk, exc)

    cache.set(cache_key, result or {}, LOGO_CACHE_SECONDS)
    return result


def _money(value: Decimal | int | float | str | None) -> str:
    number = Decimal(str(value or 0))
    return f"{number:.2f}"


def _extract_address_lines(order: StoreOrder) -> list[str]:
    if order.delivery_method == StoreOrder.DeliveryMethod.PICKUP:
        return ['PEDIDO PARA RETIRADA']

    address = order.delivery_address or {}
    if not isinstance(address, dict):
        return [str(address)]

    # Pedido antigo pode ter a rua empilhada ("…NS 1, 9, Recepção…, Palmas,
    # TO, 9, Recepção…"): a comanda imprimia o endereço três vezes.
    from apps.core.services.customer_identity import CustomerIdentityService
    rua = CustomerIdentityService.rua_sem_cauda(
        str(address.get('rua') or address.get('street') or ''),
        numero=str(address.get('numero') or address.get('number') or ''),
        complemento=str(address.get('complemento') or address.get('complement') or ''),
        bairro=str(address.get('bairro') or address.get('neighborhood') or ''),
        cidade=str(address.get('cidade') or address.get('city') or ''),
        uf=str(address.get('estado') or address.get('state') or ''),
    )
    line1 = ', '.join(filter(None, [
        rua,
        f"nº {address.get('numero') or address.get('number')}" if address.get('numero') or address.get('number') else '',
    ]))
    line2 = ' - '.join(filter(None, [
        address.get('complemento') or address.get('complement'),
        address.get('bairro') or address.get('neighborhood'),
    ]))
    line3 = ' / '.join(filter(None, [
        address.get('cidade') or address.get('city'),
        address.get('estado') or address.get('state'),
        address.get('cep') or address.get('zip_code'),
    ]))

    # O fallback (endereço em string única) só entra quando os campos
    # estruturados estão vazios — senão a comanda sai com o endereço 2x.
    structured = [line for line in [line1, line2, line3] if line]
    if structured:
        return structured
    fallback = address.get('raw_address') or address.get('address')
    return [fallback] if fallback else []


def _address_warning_lines(order: StoreOrder) -> list[str]:
    """Aviso de endereço divergente (pin do mapa longe do que o cliente escreveu).

    Só serve se chegar antes da moto sair, então vai no papel, não só na tela.
    """
    metadata = order.metadata if isinstance(order.metadata, dict) else {}
    divergencia = metadata.get('endereco_divergente')
    if not isinstance(divergencia, dict):
        return []
    digitado = str(divergencia.get('digitado') or '').strip()
    pin = str(divergencia.get('pin') or '').strip()
    if not digitado or not pin:
        return []
    return [
        '!! CONFERIR ENDERECO ANTES DE SAIR !!',
        f'Cliente escreveu: {digitado}',
        f'Pin do mapa cai em: {pin}',
    ]


def _obs_do_cliente(notes, ingredients) -> str:
    """Tira de `notes` o resumo que o montador de salada grava ("Base: Alface |
    Proteína: Frango"): os mesmos ingredientes já saem nos detalhes do item.
    Fica só o trecho que não é lista de ingredientes — o pedido do cliente."""
    texto = str(notes or '').strip()
    nomes = {
        str(i.get('name') or '').strip().lower()
        for i in ingredients or [] if isinstance(i, dict)
    } - {''}
    if not texto or not nomes:
        return texto
    sobra = []
    for trecho in texto.split('|'):
        rotulo, dois_pontos, lista = trecho.partition(':')
        escolhidos = [n.strip().lower() for n in lista.split(',') if n.strip()]
        if dois_pontos and escolhidos and all(n in nomes for n in escolhidos):
            continue
        if trecho.strip():
            sobra.append(trecho.strip())
    return ' | '.join(sobra)


def _ingredient_lines(ingredients) -> list[str]:
    lines: list[str] = []
    for ingredient in ingredients:
        if isinstance(ingredient, dict):
            name = str(ingredient.get('name') or '').strip()
            if not name:
                continue
            role = str(ingredient.get('role') or '').strip()
            price = Decimal(str(ingredient.get('price') or 0))
            prefix = f"{role}: " if role else ''
            suffix = f" (+R$ {_money(price)})" if price > 0 else ''
            lines.append(f"{prefix}{name}{suffix}")
        elif isinstance(ingredient, str) and ingredient.strip():
            lines.append(ingredient.strip())
    return lines


def _escolhas_do_combo(display_data: dict) -> list[tuple[str, list[tuple[int, str]]]]:
    """Grupos do combo com as escolhas somadas por nome, na ordem do cliente.

    Lê display_data['groups'] (snapshot do checkout). Cada item pode ser uma
    VARIANTE (variant_name) ou um PRODUTO (product_name). O mesmo sabor pode
    vir em entradas separadas (1 + 1) ou numa só (quantity=2): os dois viram
    "2x Assadinho" — a cozinha conta por sabor, não por clique.
    """
    grupos: list[tuple[str, list[tuple[int, str]]]] = []
    groups = display_data.get('groups') if isinstance(display_data, dict) else None
    for group in (groups or []):
        if not isinstance(group, dict):
            continue
        somados: dict[str, int] = {}
        for it in (group.get('items') or []):
            if not isinstance(it, dict):
                continue
            name = str(it.get('product_name') or it.get('variant_name') or '').strip()
            if not name:
                continue
            try:
                qty = int(it.get('quantity') or 1)
            except (TypeError, ValueError):
                qty = 1
            somados[name] = somados.get(name, 0) + max(qty, 1)
        if somados:
            g_name = str(group.get('group_name') or '').strip().rstrip(':')
            grupos.append((g_name, [(q, n) for n, q in somados.items()]))
    return grupos


def _combo_selection_lines(display_data: dict) -> list[str]:
    """Linhas das opções escolhidas no combo (saladas/sabores) p/ a comanda.

    Um sabor por linha, com a quantidade. Com um grupo só, o nome do grupo
    ("Escolha seus 30 pratos") não acrescenta nada e sai; com vários, ele
    vira cabeçalho para a cozinha saber o que é salada e o que é suco.
    """
    grupos = _escolhas_do_combo(display_data)
    lines: list[str] = []
    for g_name, escolhas in grupos:
        com_cabecalho = len(grupos) > 1 and g_name
        if com_cabecalho:
            lines.append(f"{g_name}:")
        for qty, name in escolhas:
            lines.append(f"{'  ' if com_cabecalho else ''}{qty}x {name}")
    return lines


def _combo_selection_ingredients(display_data: dict) -> list[dict]:
    """As mesmas escolhas no formato 'ingredients' que o print-agent imprime
    ("· {role}: {name}"). role vazio com grupo único: a linha fica "· 2x Assadinho".
    """
    grupos = _escolhas_do_combo(display_data)
    return [
        {'role': g_name if len(grupos) > 1 else '', 'name': f"{qty}x {name}", 'price': 0}
        for g_name, escolhas in grupos
        for qty, name in escolhas
    ]


# ── Comanda de PREPARO ────────────────────────────────────────────────────────
# A comanda de entrega responde "o que sai"; a de preparo responde "o que se
# monta". Para a Ivoneth Banqueteria a diferença é o pedido inteiro: "2x Mini
# Hambúrguer" são 100 unidades, e "trio entradas 20 pessoas" são três terrines
# distintas. O catálogo já sabia disso na descrição do produto — só não
# imprimia.

# Só contagem de ITENS conta como rendimento. `500g` é peso e `R$ 43.60` é
# preço; ambos aparecem em descrição e nenhum diz quanto a cozinha produz.
_UNIDADES_DE_RENDIMENTO = (
    'unidades', 'unidade', 'pessoas', 'pessoa', 'porcoes', 'porções', 'porção', 'porcao',
)

_RENDIMENTO_RE = re.compile(
    r'(?<![\d,.])(\d{1,4})\s*(' + '|'.join(_UNIDADES_DE_RENDIMENTO) + r')\b',
    re.IGNORECASE,
)


def rendimento_por_embalagem(descricao: str | None) -> tuple[int, str] | None:
    """Quantos itens UMA unidade vendida rende, lido da descrição do catálogo.

    Reconhece as duas formas que a Ivoneth usa na prática:
      "Vendido em embalagem com 50 unidades."  -> (50, 'unidades')
      "100 unidades de brigadeiro caseiro."    -> (100, 'unidades')

    Devolve None quando não há contagem — o que é o caso da maioria das lojas.
    Sem isso, a comanda passaria a imprimir texto de marketing como se fosse
    instrução de preparo.
    """
    if not descricao:
        return None
    achado = _RENDIMENTO_RE.search(str(descricao))
    if not achado:
        return None
    return int(achado.group(1)), achado.group(2).lower()


def _limpa_markdown_whatsapp(texto: str) -> str:
    """`*delicioso*` é negrito no WhatsApp e ruído no papel térmico."""
    return re.sub(r'[*_~`]', '', texto)


# Sinais de que a linha foi escrita para VENDER, não para montar. Rodando a
# regra contra o catálogo real, sem este filtro a comanda da cozinha saía com
# "Com 15% de desconto!", "Economize: R$ 43.60" e "Peça agora e não fique de
# fora dessa promoção!". Papel térmico é caro; atenção de cozinha em sábado de
# evento é mais ainda.
_MARKETING = re.compile(
    r'R\$|%|\bdesconto|\beconomiz|\bpromo|\bpeça agora|\baproveite|\bperfeito para'
    r'|\bnão fique|\bpara quem ama|\bpara sua vida|\bpara o seu dia|\bpronto para o consumo'
    r'|\bdividir com|\bagilidade|\bpraticidade|\bde graça',
    re.IGNORECASE,
)

# Uma linha vale para a cozinha quando carrega QUANTIDADE ("120 g", "1
# terrine", "500g") ou quando é um nome curto de item ("chocolate e ninho").
# Frase longa sem número é quase sempre texto de venda.
_TEM_QUANTIDADE = re.compile(r'\d\s*(g|kg|ml|l|un|und|unid)\b|^\s*\d+\s+\S', re.IGNORECASE)
_LIMITE_NOME_CURTO = 42


def _linha_serve_para_montar(linha: str) -> bool:
    if _MARKETING.search(linha):
        return False
    if _TEM_QUANTIDADE.search(linha):
        return True
    return len(linha) <= _LIMITE_NOME_CURTO and not linha.endswith('!')


# Uma linha só vira ficha técnica quando é mesmo uma LISTA. Duas vírgulas numa
# frase ("Bolo recheado, feito na hora.") não fazem dela composição, então o
# corte é em 3 pedaços úteis.
_MINIMO_DE_ITENS_NA_LISTA = 3


def _quebra_lista_em_uma_linha(linha: str) -> list[str]:
    """Separa "Provolone, parmesão, ... , tomate seco e snacks" em itens.

    A Tábua de Frios — o item mais caro do pedido da Fabiana — tem a
    composição inteira numa linha só. Exigir quebra de linha empurrava a conta
    para o dono ("recadastre o produto"); o separador da lista é a vírgula.

    Devolve [] quando não é lista, para o chamador seguir tratando como frase.
    """
    cabecalho, _, corpo = linha.partition(':')
    if not corpo.strip():
        # Sem cabeçalho, um ponto final NO MEIO denuncia frase, não lista:
        # "Porção de 35 g. Repolho finamente fatiado, fresco, crocante" emenda
        # duas orações, e a vírgula ali separa ADJETIVO. Quebrar isso mandava
        # a cozinha "montar" fresco e crocante. Uma ficha de verdade
        # ("Provolone, parmesão, gorgonzola") não tem ponto no meio.
        if re.search(r'\.\s+\S', linha):
            return []
        cabecalho, corpo = '', linha

    itens = [p.strip(' .;') for p in corpo.split(',')]
    itens = [p for p in itens if p]
    if not itens:
        return []

    # O ÚLTIMO separador de uma lista em português é " e ", não vírgula:
    # "tomate seco e snacks" são dois frios. Só o último pedaço é quebrado —
    # no meio, " e " pertence ao item ("terrine de gorgonzola e damasco").
    ultimo = itens.pop()
    partes_finais = re.split(r'\s+e\s+|\s+ou\s+', ultimo)
    itens.extend(p.strip(' .;') for p in partes_finais if p.strip(' .;'))

    uteis = [p for p in itens if _linha_serve_para_montar(p)]
    if len(uteis) < _MINIMO_DE_ITENS_NA_LISTA:
        return []

    # O cabeçalho é a ÚLTIMA oração antes do ':'. Em "Suco natural de polpa 1
    # litro. Sabores:" o que interessa à cozinha é "Sabores:" — o resto é o
    # nome do produto, já impresso em corpo duplo logo acima.
    cabecalho = cabecalho.rsplit('.', 1)[-1].strip(' .;')
    # O cabeçalho ("Ingredientes", "Sabores") diz o que a lista É; sem ele,
    # "acerola / caju / goiaba" solto na comanda não significa nada.
    return ([f'{cabecalho}:'] if cabecalho and _linha_serve_para_montar(cabecalho) else []) + uteis


def linhas_de_preparo(
    descricao: str | None,
    quantidade: int,
    variante: str | None = None,
    produto: str | None = None,
) -> list[str]:
    """O que a cozinha precisa ler, derivado do cadastro do produto.

    Duas coisas, nesta ordem:

    1. **O rendimento já multiplicado.** `>> 100 UNIDADES (2 x 50)`. A conta de
       cabeça, num sábado de evento, é onde o erro acontece — então a comanda
       faz a conta e mostra a origem dela. Procura primeiro na descrição e, se
       não achar, no nome da variante: a Tábua de Frios guarda o rendimento em
       "Tábua - 20 Pessoas", e sem isso o item mais caro do pedido saía sem
       dizer para quantas pessoas é.
    2. **A composição**, uma linha por item — mas só as linhas que servem para
       montar (ver `_linha_serve_para_montar`).

    Descrição puramente de venda devolve lista vazia de propósito.
    """
    texto = _limpa_markdown_whatsapp(str(descricao or '')).replace('\r\n', '\n').replace('\r', '\n')
    linhas: list[str] = []

    rendimento = rendimento_por_embalagem(texto) or rendimento_por_embalagem(variante)
    if rendimento:
        por_unidade, unidade = rendimento
        qtd = max(int(quantidade or 1), 1)
        total = por_unidade * qtd
        conta = f' ({qtd} x {por_unidade})' if qtd > 1 else ''
        linhas.append(f'>> {total} {unidade.upper()}{conta}')

    # A descrição já pode trazer o próprio marcador ('- Frango 120 g'); somar
    # outro produz '- - Frango 120 g'.
    partes = [l.strip().lstrip('-•·').strip(' .;') for l in texto.split('\n')]
    partes = [l for l in partes if l]

    if len(partes) == 1:
        # Ficha cadastrada numa linha só, separada por vírgula.
        partes = _quebra_lista_em_uma_linha(partes[0])

    if len(partes) > 1:
        nome_do_produto = str(produto or '').strip().casefold()
        for parte in partes:
            # A ficha costuma abrir repetindo o nome do produto, que já está em
            # corpo duplo na linha do item logo acima. Compara por IGUALDADE:
            # descartar por "contém" apagaria "Massa de bolo 300 g" num produto
            # chamado "Bolo".
            if nome_do_produto and parte.strip().casefold() == nome_do_produto:
                continue
            if not _linha_serve_para_montar(parte):
                continue
            # O que já virou a linha `>>` não se repete embaixo dela.
            if rendimento and rendimento_por_embalagem(parte) == rendimento:
                continue
            linhas.append(f'- {parte}')

    return linhas


def _preparo_do_item(item) -> list[str]:
    """`product` é SET_NULL: pedido antigo sobrevive ao produto excluído."""
    produto = getattr(item, 'product', None)
    if produto is None:
        return []
    return linhas_de_preparo(
        getattr(produto, 'description', ''),
        item.quantity,
        variante=getattr(item, 'variant_name', '') or '',
        produto=getattr(produto, 'name', '') or item.product_name,
    )


def _troco_da_comanda(order: StoreOrder) -> dict:
    from apps.stores.services.troco import troco_a_levar
    change_for = getattr(order, 'change_for', None)
    if change_for is None:
        return {'change_for': None, 'change_due': None}
    return {
        'change_for': _money(change_for),
        'change_due': _money(troco_a_levar(change_for, order.total)),
    }


def _entrega_junto(order: StoreOrder, metadata: dict) -> str:
    """'ENTREGA JUNTO: Pastita #123 + Ivoneth #45' — os outros pedidos da
    mesma sacola da casa. Vazio quando o pedido é de uma marca só."""
    casa = metadata.get('casa') if isinstance(metadata.get('casa'), dict) else None
    numeros = [n for n in (casa or {}).get('pedidos') or [] if n != order.order_number]
    if not numeros:
        return ''
    irmaos = (StoreOrder.objects.filter(order_number__in=numeros, store__owner_id=order.store.owner_id)
              .select_related('store').order_by('store__name'))
    partes = [f'{o.store.name} #{_numero_curto_da_casa(o.order_number)}' for o in irmaos]
    return f"ENTREGA JUNTO: {' + '.join(partes)}" if partes else ''


def _numero_curto_da_casa(numero: str) -> str:
    return str(numero or '')[-4:]


def _notas_da_loja(order: StoreOrder) -> str:
    """Faixa "ATENCAO DA LOJA" da comanda — a única que todo agente imprime.

    Cartão na maquininha ainda não pago: o entregador precisa sair com a
    máquina. "Não veio maquininha" era reclamação recorrente da Cê Saladas
    (relatório de conversas, 02/10). Vai aqui, e não num campo novo, porque os
    PCs das lojas rodam agentes antigos que não leriam um campo novo.
    """
    notas = (order.internal_notes or '').strip()
    # Ocasião do pedido (aniversário, casamento...), quando a loja pergunta.
    from apps.stores.services.ocasiao import CHAVE_DO_PEDIDO, para_comanda
    metadata = order.metadata if isinstance(order.metadata, dict) else {}
    linha_da_ocasiao = para_comanda(metadata.get(CHAVE_DO_PEDIDO))
    if linha_da_ocasiao:
        notas = f'{linha_da_ocasiao} | {notas}' if notas else linha_da_ocasiao
    # Sacola da casa (03/12): o motoboy leva os pedidos das marcas juntos.
    junto = _entrega_junto(order, metadata)
    if junto:
        notas = f'{junto} | {notas}' if notas else junto
    if order.payment_method == 'card_on_delivery' and order.payment_status != 'paid':
        valor = f"{Decimal(order.total or 0):.2f}".replace('.', ',')
        aviso = f'LEVAR MAQUININHA - cobrar R$ {valor} no cartao'
        notas = f'{aviso} | {notas}' if notas else aviso
    return notas


# Templates cuja comanda o servidor monta (contrato docs/comanda-no-servidor.md).
# O recibo do cliente continua montado no agente.
TEMPLATES_COM_ESCPOS = ('kitchen_ticket', 'prep_ticket')


def _com_escpos(payload: dict, store, layout: dict | None) -> dict:
    """Acrescenta `escpos_b64` (bytes prontos, já com as vias). Agente velho
    ignora a chave e monta como sempre; por isso uma falha aqui só registra —
    o resto do payload ainda imprime."""
    if payload.get('template') not in TEMPLATES_COM_ESCPOS:
        return payload
    from apps.stores.services import comanda_linhas
    from apps.stores.services.comanda_escpos import escpos_b64_da_comanda
    try:
        layout = comanda_linhas.validar_layout(layout) if layout is not None else comanda_linhas.layout_da_loja(store)
        if payload['template'] == 'prep_ticket':
            # Quem monta não mexe com dinheiro: mesma regra da via da cozinha.
            layout = comanda_linhas.layout_da_cozinha(layout)
        payload['escpos_b64'] = escpos_b64_da_comanda(payload, layout)
    except Exception as exc:  # noqa: BLE001 — sem escpos_b64 o agente monta sozinho
        logger.exception('Comanda ESC/POS falhou (loja %s): %s', getattr(store, 'pk', '?'), exc)
    return payload


def build_order_print_payload(
    order: StoreOrder,
    *,
    template: str = StorePrintJob.Template.KITCHEN_TICKET,
    layout: dict | None = None,
) -> dict:
    """`layout`: layout da comanda a usar no lugar do salvo na loja (prévia e
    "imprimir teste" com layout ainda não salvo)."""
    return _com_escpos(payload_do_pedido(order, template=template), order.store, layout)


def _numero_do_app(order):
    if order.source not in ('99food', 'ifood'):
        return None
    metadata = order.metadata if isinstance(order.metadata, dict) else {}
    dados = metadata.get(order.source)
    return dados.get('numero') if isinstance(dados, dict) else None


def _nome_da_marca(order: StoreOrder) -> str:
    # Import aqui: `apps.entregas.services.marca` importa `_numero_do_app` deste módulo.
    from apps.entregas.services.marca import marca_do_pedido
    return marca_do_pedido(order)['nome']


def payload_do_pedido(order: StoreOrder, *, template: str) -> dict:
    # Combos ligados a uma linha de item são pulados no loop de combos abaixo
    # (evita duplicar a linha), então os sabores escolhidos precisam entrar
    # nos details do próprio item — senão a comanda sai sem salada/suco.
    combo_by_order_item = {
        combo.order_item_id: combo
        for combo in order.combo_items.all()
        if getattr(combo, 'order_item_id', None)
    }

    items = []
    for item in order.items.all():
        options = item.options if isinstance(item.options, dict) else {}
        details = []
        if item.variant_name:
            details.append(item.variant_name)
        combo_ingredients = []
        linked_combo = combo_by_order_item.get(item.id)
        if linked_combo is not None:
            linked_display = linked_combo.display_data if isinstance(linked_combo.display_data, dict) else {}
            details.extend(_combo_selection_lines(linked_display))
            # O print-agent atual só imprime 'ingredients' (não lê 'details'),
            # então as escolhas do combo também vão como ingredients.
            combo_ingredients = _combo_selection_ingredients(linked_display)
        details.extend(_ingredient_lines(options.get('ingredients') or []))
        items.append({
            'type': 'item',
            'qty': item.quantity,
            'name': item.product_name,
            'unit_price': _money(item.unit_price),
            'subtotal': _money(item.subtotal),
            'details': details,
            'ingredients': combo_ingredients,
            # O que a cozinha monta, não o que o cliente recebe. Ver
            # `linhas_de_preparo`.
            'prep': _preparo_do_item(item),
            'notes': _obs_do_cliente(item.notes, options.get('ingredients')),
        })

    for combo in order.combo_items.all():
        if getattr(combo, 'order_item_id', None):
            continue
        display_data = combo.display_data if isinstance(combo.display_data, dict) else {}
        customizations = display_data.get('customizations') if isinstance(display_data.get('customizations'), dict) else {}
        unit_price = display_data.get('unit_price') or 0
        items.append({
            'type': 'combo',
            'qty': combo.quantity,
            'name': display_data.get('combo_name') or (combo.combo.name if combo.combo else 'Combo'),
            'unit_price': _money(unit_price),
            'subtotal': _money(combo.subtotal),
            'details': [
                'COMBO',
                *_combo_selection_lines(display_data),
                *_ingredient_lines(customizations.get('ingredients') or []),
            ],
            'notes': '',
        })

    scheduled_for = ' '.join(filter(None, [
        order.scheduled_date.isoformat() if order.scheduled_date else '',
        order.scheduled_time or '',
    ])).strip()

    return {
        'template': template,
        'generated_at': timezone.now().isoformat(),
        'store': {
            'id': str(order.store_id),
            # Pedido do iFood sai com a submarca que o cliente comprou (Agrião tem
            # ~12 marcas no iFood); o logo continua o da cozinha.
            'name': _nome_da_marca(order),
            'logo_escpos': build_store_logo_escpos(order.store),
            'slug': order.store.slug,
            'phone': order.store.phone or order.store.whatsapp_number or '',
            'address': order.store.address or '',
            'city': order.store.city or '',
            'state': order.store.state or '',
        },
        'order': {
            'id': str(order.id),
            'order_number': order.order_number,
            'created_at': order.created_at.isoformat(),
            'scheduled_for': scheduled_for,
            'delivery_method': order.delivery_method,
            'payment_method': order.payment_method or '',
            'payment_status': order.payment_status,
            'status': order.status,
            # Canal de origem: WhatsApp, PDV e site se comportam diferente
            # quando dá problema, e a cozinha lê isso na comanda.
            'source': order.source or '',
            # "#16" do app de entrega (99Food, iFood), gravado em metadata[source].
            'numero_do_app': _numero_do_app(order),
            'coupon_code': order.coupon_code or '',
            'customer_notes': order.customer_notes or '',
            'internal_notes': _notas_da_loja(order),
            'delivery_notes': order.delivery_notes or '',
            # Troco do dinheiro. `None` = ninguém perguntou; '0.00' = cliente
            # disse que não precisa; senão "troco para" e quanto levar.
            **_troco_da_comanda(order),
        },
        'customer': {
            'name': order.customer_name,
            'phone': order.customer_phone,
            'email': order.customer_email if order.customer_email and not any(order.customer_email.endswith(s) for s in ('@local.invalid', '@whatsapp.bot', '@cliente.pastita.com.br')) else '',
            # 1 = cliente novo. Agente < 0.5 ignora a chave.
            'pedidos': numero_do_pedido_do_cliente(order),
        },
        'address_lines': _extract_address_lines(order),
        # Pin do mapa x endereço escrito. O painel já avisa disso na comanda
        # que ele imprime; sem isto o papel do print agent saía sem o aviso —
        # e é este papel que o entregador leva.
        'address_warning': _address_warning_lines(order),
        'items': items,
        'totals': {
            'subtotal': _money(order.subtotal),
            'discount': _money(order.discount),
            'delivery_fee': _money(order.delivery_fee),
            # O cliente pagou isto a mais por usar vale; sem a linha, a comanda
            # somava itens + frete e não batia com o total impresso embaixo.
            'voucher_fee': _money(getattr(order, 'voucher_fee', 0) or 0),
            'total': _money(order.total),
            # O `discount` acima é a soma; aqui, de onde veio (cupom com
            # código, resgate com o item grátis, cashback). Agente antigo
            # ignora a chave e segue imprimindo "Desconto".
            'descontos': descontos_do_pedido(order),
        },
    }


@dataclass(slots=True)
class PrintJobResult:
    job: StorePrintJob
    created: bool


def enqueue_order_print_job(
    order: StoreOrder,
    *,
    station: str = 'kitchen',
    template: str = StorePrintJob.Template.KITCHEN_TICKET,
    source: str = StorePrintJob.Source.ORDER_CREATED,
    dedupe: bool = True,
    requested_by: str = '',
    layout: dict | None = None,
) -> PrintJobResult | None:
    from apps.stores.metrics.vendas import FONTES_FORA_DO_HISTORICO
    if (
        order.source in FONTES_FORA_DO_HISTORICO
        and source == StorePrintJob.Source.ORDER_CREATED
    ):
        # Venda de saldo/plano: nada para a cozinha. Reimpressão manual
        # (outra `source`) continua possível.
        return None
    if (
        source == StorePrintJob.Source.ORDER_CREATED
        and (order.metadata or {}).get('casa')
        and order.payment_method == 'pix'
        and order.payment_status != StoreOrder.PaymentStatus.PAID
    ):
        # Sacola da casa no PIX (06/12): a comanda só sai pago — a cozinha
        # preparava pedido que ninguém pagou. `SacolaDaCasa.aplicar_pagamento`
        # imprime quando o PIX entra.
        return None
    payload = build_order_print_payload(order, template=template, layout=layout)
    papel = (
        StorePrintAgent.IMPRIME_RECIBO
        if template == StorePrintJob.Template.CUSTOMER_RECEIPT
        else StorePrintAgent.IMPRIME_COMANDA
    )
    target_agents = [
        a for a in StorePrintAgent.objects.filter(
            store=order.store,
            station=station,
            status=StorePrintAgent.AgentStatus.ACTIVE,
            is_active=True,
        ).order_by('created_at')
        if a.imprime_o(papel)
    ]
    targets: list[StorePrintAgent | None] = target_agents or [None]

    first_result: PrintJobResult | None = None
    any_created = False

    for target_agent in targets:
        dedupe_key = ''
        if dedupe:
            target_part = f":agent:{target_agent.id}" if target_agent else ''
            dedupe_key = f"order:{order.id}:station:{station}:template:{template}:source:{source}{target_part}"

        defaults = {
            'store': order.store,
            'order': order,
            'target_agent': target_agent,
            'station': station,
            'template': template,
            'source': source,
            'payload': payload,
            'title': f"{order.store.name} #{order.order_number}",
            'max_attempts': target_agent.max_retries if target_agent else 3,
            'metadata': {'requested_by': requested_by} if requested_by else {},
        }

        try:
            with transaction.atomic():
                job, created = StorePrintJob.objects.get_or_create(
                    dedupe_key=dedupe_key,
                    defaults=defaults,
                ) if dedupe_key else (StorePrintJob.objects.create(**defaults), True)
        except IntegrityError:
            job = StorePrintJob.objects.get(dedupe_key=dedupe_key)
            created = False

        any_created = any_created or created
        if first_result is None:
            first_result = PrintJobResult(job=job, created=created)

    if first_result is None:
        raise RuntimeError('No print job target resolved')
    return PrintJobResult(job=first_result.job, created=any_created)


# Um agent que pegou o job e morreu no meio (processo encerrado, PowerShell
# pendurado) deixava o job `claimed` para sempre — nenhum outro agent enxergava.
CLAIM_TRAVADO_APOS = timedelta(minutes=5)


def _liberar_claims_travados(agent) -> None:
    limite = timezone.now() - CLAIM_TRAVADO_APOS
    travados = (
        StorePrintJob.objects
        .select_for_update(skip_locked=True)
        .filter(Q(store=agent.store) | Q(target_agent=agent))
        .filter(status=StorePrintJob.JobStatus.CLAIMED, claimed_at__lt=limite)
    )
    for job in travados:
        minutos = int((timezone.now() - job.claimed_at).total_seconds() // 60)
        job.fail(
            error_message=(
                f'Job ficou {minutos} min em claimed sem o agent confirmar a impressão '
                f'(agent {job.claimed_by.name if job.claimed_by else "?"} morreu no meio?)'
            ),
            retryable=True,
            retry_delay_seconds=0,
        )


def claim_next_print_job(agent: StorePrintAgent) -> StorePrintJob | None:
    with transaction.atomic():
        _liberar_claims_travados(agent)
        job = (
            StorePrintJob.objects
            .select_for_update(skip_locked=True)
            .filter(
                station=agent.station,
                status=StorePrintJob.JobStatus.PENDING,
                available_at__lte=timezone.now(),
            )
            # Da loja dele (alvo ele ou ninguém) OU de loja compartilhada, só se o alvo for ele.
            .filter(Q(store=agent.store, target_agent__isnull=True) | Q(target_agent=agent))
            .order_by('created_at')
            .first()
        )
        if not job:
            return None

        job.claim(agent)
        return job


def complete_print_job(job: StorePrintJob, *, printer_name: str = '', metadata: dict | None = None) -> StorePrintJob:
    job.complete(printer_name=printer_name, metadata=metadata)
    return job


# O spooler do Windows mostra `Deleting`/`Deleted` quando alguém cancela o
# trabalho na fila da impressora. O agent relata isso como falha comum.
_CANCELADO_NO_WINDOWS = re.compile(r'status=[^,]*\b(Deleting|Deleted)\b', re.IGNORECASE)

# O agent espera 15 s o trabalho sair da fila do Windows. Lote grande (etiquetas)
# demora mais, e o agent avisava "stayed in queue" como falha: o servidor
# devolvia à fila e o lote 1 saía de novo depois do lote 2 (05/11). Os bytes já
# estão no spooler e vão sair: é entregue. Só com erro da impressora é falha.
_AINDA_NA_FILA = re.compile(r'stayed in queue after \d+s: status=([^\n]*?)(?:, document=|$)', re.IGNORECASE)
_ERRO_NA_FILA = re.compile(r'Error|Offline|PaperOut|Blocked|UserIntervention|Deleting|Deleted', re.IGNORECASE)


def _ainda_imprimindo(error_message: str) -> bool:
    achado = _AINDA_NA_FILA.search(error_message or '')
    return bool(achado) and not _ERRO_NA_FILA.search(achado.group(1))


def fail_print_job(
    job: StorePrintJob,
    *,
    error_message: str,
    retryable: bool = True,
    retry_delay_seconds: int = 15,
) -> StorePrintJob:
    if _CANCELADO_NO_WINDOWS.search(error_message or '') and job.status != StorePrintJob.JobStatus.CANCELLED:
        # Cancelado à mão na impressora: repetir era o loop de 28/10.
        job.cancel(f'Cancelado na fila da impressora ({error_message[:200]})')
        return job
    if _ainda_imprimindo(error_message) and job.status == StorePrintJob.JobStatus.CLAIMED:
        job.complete(metadata={'aviso': f'Entregue; ainda na fila do Windows ao confirmar ({error_message[:200]})'})
        return job
    job.fail(
        error_message=error_message,
        retryable=retryable,
        retry_delay_seconds=retry_delay_seconds,
    )
    return job
