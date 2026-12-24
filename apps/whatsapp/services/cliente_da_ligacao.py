"""Quem está ligando? O Dex atende já sabendo (dono, 24/12).

"ele não puxa contexto de cliente". No teste real o Dex gastou ~25 s pedindo
e soletrando o WhatsApp de quem ligava, e tratou cliente da casa como
desconhecido — o número de quem liga chega junto com a ligação.

Antes de atender, a ElevenLabs chama o webhook de início
(`POST /ligacao/<loja>/inicio/`) com o `caller_id` e recebe as variáveis do
roteiro (`VAZIO` lista todas; ela exige todas, sempre).

Privacidade: o endereço completo NUNCA vai para o agente. Ele recebe só a
quadra ("307 Norte"); quem disser "o mesmo de sempre" faz a ferramenta mandar
`usar_endereco_salvo` e o servidor usa o endereço e o pino do último pedido.
Isso importa porque o número na linha SIP pode ser forjado: no pior caso o
golpista ouve um primeiro nome e uma quadra, não a casa de ninguém.

`cliente_ref` é o telefone ASSINADO por esta loja, com validade. A ElevenLabs
o devolve nas ferramentas como variável dinâmica (o modelo não digita nem
inventa); sem ref válida, nada de endereço salvo nem de telefone presumido.

Falha aqui não pode derrubar a ligação (a ElevenLabs não atende quando o
webhook de início dá erro): qualquer exceção volta as variáveis vazias.
"""
from __future__ import annotations

import logging

from django.core import signing
from django.utils import timezone

logger = logging.getLogger(__name__)

SAL = 'ligacao-cliente'
VALIDADE = 3 * 60 * 60  # a ligação mais longa cabe folgada
SAUDACAO_NEUTRA = 'Oi!'
SEM_ROTULO = 'mesmo do último pedido'
ITENS_FALADOS = 3

VAZIO = {
    'saudacao': SAUDACAO_NEUTRA,
    'cliente_nome': '',
    'cliente_final': '',
    'cliente_ref': '',
    'ultimo_pedido': '',
    'endereco_salvo': '',
    'pedidos_na_loja': '0',
}


# ── telefone ────────────────────────────────────────────────────────────────

def telefone_brasileiro(bruto) -> str:
    """'5563981110001' ou '' — a ligação só fecha pedido com número BR."""
    from apps.core.utils import normalize_phone_number

    telefone = normalize_phone_number(str(bruto or ''))
    return telefone if telefone.startswith('55') and len(telefone) >= 12 else ''


def ref_do_telefone(loja, telefone: str) -> str:
    return signing.dumps([str(loja.pk), telefone], salt=SAL)


def telefone_da_ref(loja, ref) -> str:
    if not isinstance(ref, str) or not ref.strip():
        return ''
    try:
        dono, telefone = signing.loads(ref.strip(), salt=SAL, max_age=VALIDADE)
    except (signing.BadSignature, ValueError, TypeError):
        return ''
    return str(telefone) if dono == str(loja.pk) else ''


# ── histórico nesta loja ────────────────────────────────────────────────────

def _historico(loja, telefone: str):
    from apps.core.services.customer_identity import CustomerIdentityService
    from apps.stores.models import StoreOrder

    desfeitos = [
        StoreOrder.OrderStatus.CANCELLED, StoreOrder.OrderStatus.REFUNDED, StoreOrder.OrderStatus.FAILED,
    ]
    return (
        StoreOrder.objects
        .filter(store=loja, customer_phone__in=CustomerIdentityService.phone_candidates(telefone))
        .exclude(status__in=desfeitos)
        .order_by('-created_at')
    )


def _primeiro_nome(nome: str) -> str:
    partes = str(nome or '').split()
    if not partes:
        return ''
    primeiro = partes[0]
    return primeiro.capitalize() if primeiro.isupper() or primeiro.islower() else primeiro


def _o_que_pediu(pedido) -> str:
    from apps.stores.models import StoreOrderItem

    nomes = []
    for nome, quantidade in StoreOrderItem.objects.filter(order_id=pedido.id).values_list('product_name', 'quantity'):
        nomes.append(f'{quantidade} {nome}' if quantidade and quantidade > 1 else nome)
    if not nomes:
        return ''
    resto = len(nomes) - ITENS_FALADOS
    falado = ', '.join(nomes[:ITENS_FALADOS]) + (f' e mais {resto}' if resto > 0 else '')
    return f"{falado} (dia {timezone.localtime(pedido.created_at).strftime('%d/%m')})"


def _texto_do_endereco(endereco: dict) -> str:
    texto = endereco.get('raw_address') or endereco.get('formatted') or ''
    if not texto:
        partes = [endereco.get(chave) for chave in ('street', 'number', 'complement', 'neighborhood', 'city')]
        texto = ', '.join(str(parte) for parte in partes if parte)
    return ' '.join(str(texto).split())


def _rotulo(texto: str, endereco: dict) -> str:
    """O pedaço que dá para falar em voz alta: a quadra, ou o bairro."""
    from apps.stores.services.endereco_de_palmas import analisar

    dado = analisar(texto)
    if 'quadra' in dado and 'setor' in dado:
        return f"{dado['quadra']} {dado['setor']}"
    return ' '.join(str(endereco.get('neighborhood') or '').split())


def endereco_salvo(loja, telefone: str) -> dict | None:
    """Endereço e pino do último pedido ENTREGUE neste número, nesta loja."""
    if not telefone:
        return None
    for pedido in _historico(loja, telefone).filter(delivery_method='delivery')[:5]:
        endereco = pedido.delivery_address if isinstance(pedido.delivery_address, dict) else {}
        texto = _texto_do_endereco(endereco)
        if not texto:
            continue
        lat = pedido.delivery_lat if pedido.delivery_lat is not None else endereco.get('lat')
        lng = pedido.delivery_lng if pedido.delivery_lng is not None else endereco.get('lng')
        tem_pino = lat is not None and lng is not None
        return {
            'texto': texto,
            'lat': float(lat) if tem_pino else None,
            'lng': float(lng) if tem_pino else None,
            'rotulo': _rotulo(texto, endereco),
        }
    return None


# ── o webhook de início ─────────────────────────────────────────────────────

def contexto(loja, caller_id) -> dict:
    from apps.core.services.customer_identity import CustomerIdentityService

    telefone = telefone_brasileiro(caller_id)
    if not telefone:
        return dict(VAZIO)

    historico = _historico(loja, telefone)
    total = historico.count()
    ultimo = historico.first() if total else None
    nome = _primeiro_nome(CustomerIdentityService.melhor_nome(telefone, store=loja))
    salvo = endereco_salvo(loja, telefone) if total else None
    return {
        'saudacao': f'Oi, {nome}!' if nome else SAUDACAO_NEUTRA,
        'cliente_nome': nome,
        'cliente_final': telefone[-4:],
        'cliente_ref': ref_do_telefone(loja, telefone),
        'ultimo_pedido': _o_que_pediu(ultimo) if ultimo else '',
        'endereco_salvo': (salvo['rotulo'] or SEM_ROTULO) if salvo else '',
        'pedidos_na_loja': str(total),
    }


def inicio(loja, corpo) -> dict:
    """Resposta do webhook de início da ElevenLabs. Nunca levanta."""
    caller_id = (corpo or {}).get('caller_id') if isinstance(corpo, dict) else None
    try:
        variaveis = contexto(loja, caller_id)
    except Exception:  # noqa: BLE001 — sem contexto a ligação segue; sem resposta ela cai
        logger.exception('[ligacao] %s início sem contexto do cliente', loja.slug)
        variaveis = dict(VAZIO)
    logger.info(
        '[ligacao] %s início: cliente=%s pedidos=%s',
        loja.slug, f"…{variaveis['cliente_final']}" if variaveis['cliente_final'] else 'sem número',
        variaveis['pedidos_na_loja'],
    )
    return {'type': 'conversation_initiation_client_data', 'dynamic_variables': variaveis}
