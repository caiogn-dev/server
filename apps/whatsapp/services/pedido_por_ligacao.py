"""O Dex fecha o pedido pela LIGAÇÃO (dono, 23/12).

"porque ele nao fecha pela chamada? quero que ele envie e lance o pedido".

O agente de voz roda na ElevenLabs e não tem banco, preço nem frete. Tudo o
que vale dinheiro sai daqui, pelo MESMO caminho do robô do WhatsApp
(`create_order_from_whatsapp` → `CheckoutService`): preço do catálogo, frete
calculado no backend, Pix do Mercado Pago. A ligação só escolhe os itens —
preço ou taxa que venham no corpo são ignorados.

Depois do pedido, o resumo e o Pix vão no WhatsApp do cliente:
- janela de 24 h aberta → texto livre (resumo + o código copia e cola sozinho,
  como o robô faz);
- fechada (quem liga e nunca escreveu para a loja) → modelo `aviso_de_pedido`
  com o link da página do pedido, onde o Pix está. A Meta recusaria o texto
  livre com 131047.

A chave da loja mora em `Store.metadata['atendimento']['ligacao_chave_sha256']`
— só o hash; a chave em si fica no cofre da ElevenLabs e vai no cabeçalho
`X-Dex-Chave`.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import unicodedata

logger = logging.getLogger(__name__)

CAMPO_DA_CHAVE = 'ligacao_chave_sha256'


def _atendimento(loja) -> dict:
    valor = (getattr(loja, 'metadata', None) or {}).get('atendimento')
    return valor if isinstance(valor, dict) else {}


def chave_confere(loja, recebida: str) -> bool:
    guardada = str(_atendimento(loja).get(CAMPO_DA_CHAVE) or '')
    if not guardada or not recebida:
        return False
    return hmac.compare_digest(guardada, hashlib.sha256(recebida.encode()).hexdigest())


def _sem_acento(texto) -> str:
    return unicodedata.normalize('NFD', str(texto or '')).encode('ascii', 'ignore').decode().lower().strip()


def _dinheiro(valor) -> float:
    return round(float(valor or 0), 2)


def _a_venda(loja):
    from apps.stores.models import StoreProduct

    return (
        StoreProduct.disponiveis(loja)
        .exclude(tags__contains=['ingrediente'])
        .select_related('category')
        .prefetch_related('variants')
    )


def _quando_abre(loja) -> str:
    from django.utils import timezone

    from apps.agents.services.contexto_da_loja import _proxima_abertura

    return _proxima_abertura(getattr(loja, 'operating_hours', None) or {}, timezone.localtime())


# ── cardápio ────────────────────────────────────────────────────────────────

def cardapio(loja) -> dict:
    itens = []
    for produto in sorted(_a_venda(loja), key=lambda p: (getattr(p.category, 'name', '') or '', p.name)):
        preco = produto.preco_vigente()
        item = {
            'id': str(produto.id),
            'nome': produto.name,
            'categoria': getattr(produto.category, 'name', '') or 'Outros',
            'preco': _dinheiro(preco),
        }
        if preco < produto.price:
            item['promocao_hoje'] = True
            item['preco_normal'] = _dinheiro(produto.price)
        sabores = [
            {'id': str(v.id), 'nome': v.name}
            for v in produto.variants.all() if getattr(v, 'is_active', True)
        ]
        if sabores:
            item['sabores'] = sabores
        itens.append(item)

    aberta = loja.is_open()
    resposta = {'loja': loja.name, 'aberta': aberta, 'itens': itens}
    if not aberta:
        resposta['abre'] = _quando_abre(loja)
    return resposta


# ── entrega ─────────────────────────────────────────────────────────────────

def _falta_quadra(loja, endereco: str) -> bool:
    """Em Palmas alameda e lote se repetem em TODA quadra: sem quadra e setor a
    cotação acerta a rua errada (o robô do WhatsApp pergunta pelo mesmo motivo)."""
    from apps.stores.services.endereco_de_palmas import analisar

    if _sem_acento(getattr(loja, 'city', '')) != 'palmas':
        return False
    dado = analisar(endereco)
    return not ('quadra' in dado and 'setor' in dado)


def _cotar(loja, endereco: str) -> dict:
    from apps.stores.services.unified_delivery_service import UnifiedDeliveryService

    return UnifiedDeliveryService.calculate_delivery_fee(loja, delivery_method='delivery', address_text=endereco) or {}


def cotar_entrega(loja, endereco: str) -> dict:
    endereco = ' '.join(str(endereco or '').split())
    if _falta_quadra(loja, endereco):
        return {
            'disponivel': False, 'falta': 'quadra',
            'mensagem': 'Pergunte a quadra e o setor (ex.: 307 Norte). Em Palmas alameda e lote se repetem.',
        }
    cotacao = _cotar(loja, endereco)
    if cotacao.get('fee') is None:
        # O motivo (raio, zona, região) é regra interna: fica no log.
        logger.info('[ligacao] %s fora da área: %s', loja.slug, cotacao.get('reason'))
        return {
            'disponivel': False,
            'mensagem': 'Não entregamos nesse endereço. Ofereça retirada na loja.',
        }
    resposta = {
        'disponivel': True,
        'taxa': _dinheiro(cotacao['fee']),
        'endereco_entendido': cotacao.get('raw_address') or endereco,
    }
    # O prazo é o da LOJA (preparo + trajeto). O `duration_minutes` da cotação
    # é só a moto: com ele o Dex prometia "chega em 10 minutos".
    from apps.stores.services.prazo_de_entrega import texto as prazo_de_entrega
    faixa = prazo_de_entrega(loja)
    if faixa:
        resposta['prazo'] = f'{faixa} depois do pagamento'
    return resposta


# ── pedido ──────────────────────────────────────────────────────────────────

def _recusa(motivo: str, mensagem: str) -> dict:
    return {'ok': False, 'motivo': motivo, 'mensagem': mensagem}


def _lista_de_itens(bruto) -> list:
    if isinstance(bruto, str):
        try:
            bruto = json.loads(bruto)
        except ValueError:
            return []
    if isinstance(bruto, dict):
        bruto = [bruto]
    return [i for i in (bruto or []) if isinstance(i, dict)]


def _achar_produto(produtos: list, item: dict):
    pid = str(item.get('produto_id') or item.get('id') or '').strip()
    if pid:
        for produto in produtos:
            if str(produto.id) == pid:
                return produto
    nome = _sem_acento(item.get('produto') or item.get('nome'))
    if not nome:
        return None
    candidatos = [p for p in produtos if nome in _sem_acento(p.name)]
    # Empate vai para o nome exato, depois o mais curto: "molho" ≠ "molho especial".
    candidatos.sort(key=lambda p: (_sem_acento(p.name) != nome, len(p.name)))
    return candidatos[0] if candidatos else None


def _achar_sabor(produto, item: dict):
    vid = str(item.get('sabor_id') or item.get('variant_id') or '').strip()
    nome = _sem_acento(item.get('sabor'))
    for sabor in produto.variants.all():
        if not getattr(sabor, 'is_active', True):
            continue
        if (vid and str(sabor.id) == vid) or (nome and nome in _sem_acento(sabor.name)):
            return sabor
    return None


def _itens_do_pedido(loja, bruto) -> tuple[list, list]:
    """(itens para o checkout, nomes que não estão à venda)."""
    produtos = list(_a_venda(loja))
    itens, faltou = [], []
    for item in _lista_de_itens(bruto):
        produto = _achar_produto(produtos, item)
        if produto is None:
            faltou.append(str(item.get('produto') or item.get('nome') or item.get('produto_id') or '?'))
            continue
        try:
            quantidade = max(int(item.get('quantidade') or item.get('quantity') or 1), 1)
        except (TypeError, ValueError):
            quantidade = 1
        linha = {'product_id': str(produto.id), 'quantity': quantidade}
        sabor = _achar_sabor(produto, item)
        if sabor is not None:
            linha['variant_id'] = str(sabor.id)
        itens.append(linha)
    return itens, faltou


def _quer_retirar(valor) -> bool:
    return _sem_acento(valor) in {'retirada', 'retirar', 'pickup', 'balcao', 'buscar', 'retira'}


def lancar_pedido(loja, dados: dict) -> dict:
    from apps.core.services.customer_identity import CustomerIdentityService
    from apps.core.utils import normalize_phone_number
    from apps.stores import billing as billing_service
    from apps.whatsapp.services.order_service import create_order_from_whatsapp

    telefone = normalize_phone_number(str(dados.get('telefone') or ''))
    if len(telefone) < 12 or not telefone.startswith('55'):
        return _recusa('telefone', 'Preciso do número do WhatsApp com DDD para mandar o resumo e o Pix.')

    if not loja.is_open():
        abre = _quando_abre(loja)
        return _recusa('fechada', f'A loja está fechada agora{f" — abre {abre}" if abre else ""}.')

    if not billing_service.store_accepts_orders(loja) or not billing_service.within_order_limit(
        loja, billing_service.orders_in_current_month(loja),
    ):
        logger.info('[ligacao] %s não aceita pedido agora (plano)', loja.slug)
        return _recusa('indisponivel', 'Não consigo lançar pedido agora. Peça pelo site ou WhatsApp.')

    itens, faltou = _itens_do_pedido(loja, dados.get('itens'))
    if faltou:
        return _recusa('item', f'Não está à venda agora: {", ".join(faltou)}. Confira no cardápio.')
    if not itens:
        return _recusa('item', 'Nenhum item no pedido.')

    metodo = 'pickup' if _quer_retirar(dados.get('entrega')) else 'delivery'
    endereco = ' '.join(str(dados.get('endereco') or '').split()) if metodo == 'delivery' else ''
    addr_info = None
    if metodo == 'delivery':
        if not endereco:
            return _recusa('endereco', 'Preciso do endereço de entrega, com quadra e setor.')
        if _falta_quadra(loja, endereco):
            return _recusa('endereco', 'Falta a quadra e o setor do endereço (ex.: 307 Norte).')
        cotacao = _cotar(loja, endereco)
        if cotacao.get('fee') is None:
            logger.info('[ligacao] %s pedido fora da área: %s', loja.slug, cotacao.get('reason'))
            return _recusa('fora_da_area', 'Não entregamos nesse endereço. Ofereça retirada na loja.')
        # Só o PONTO segue: a taxa o checkout calcula de novo, sem confiar em ninguém.
        addr_info = {
            chave: cotacao.get(chave)
            for chave in ('lat', 'lng', 'distance_km', 'duration_minutes', 'address_components')
            if cotacao.get(chave) is not None
        }

    nome = ' '.join(str(dados.get('nome') or '').split()) or CustomerIdentityService.melhor_nome(telefone, store=loja)
    observacoes = ' '.join(str(dados.get('observacoes') or '').split())

    resultado = create_order_from_whatsapp(
        loja.slug, telefone, itens,
        customer_name=nome or '',
        delivery_address=endereco,
        customer_notes=observacoes,
        delivery_method=metodo,
        payment_method='pix',
        addr_info=addr_info,
    )
    if not resultado.get('success'):
        logger.warning('[ligacao] %s pedido recusado: %s', loja.slug, resultado.get('error'))
        return _recusa('recusado', f"Não consegui lançar: {resultado.get('error') or 'erro no sistema'}.")

    pedido = resultado['order']
    pedido.metadata = {**(pedido.metadata or {}), 'origem': 'ligacao'}
    pedido.save(update_fields=['metadata'])

    pix = resultado.get('pix_data') if isinstance(resultado.get('pix_data'), dict) else {}
    codigo_pix = pix.get('pix_code') if pix.get('success') else ''
    whatsapp = _mandar_no_whatsapp(loja, pedido, telefone, codigo_pix)
    logger.info('[ligacao] %s pedido %s lançado (whatsapp=%s)', loja.slug, pedido.order_number, whatsapp)

    return {
        'ok': True,
        'numero': pedido.order_number,
        'total': _dinheiro(pedido.total),
        'taxa_entrega': _dinheiro(pedido.delivery_fee),
        'pix': bool(codigo_pix),
        'whatsapp': whatsapp,
        'mensagem': _o_que_dizer(whatsapp, bool(codigo_pix)),
    }


def _o_que_dizer(whatsapp: str, tem_pix: bool) -> str:
    if whatsapp == 'enviado':
        return 'Resumo e Pix enviados no WhatsApp do cliente.' if tem_pix else (
            'Resumo enviado no WhatsApp. O Pix não saiu: a loja chama para combinar o pagamento.'
        )
    if whatsapp == 'modelo':
        return 'Mandamos no WhatsApp o link do pedido, onde está o Pix.'
    return 'Não consegui mandar no WhatsApp. Diga o número do pedido e peça para chamar a loja no WhatsApp.'


# ── WhatsApp ────────────────────────────────────────────────────────────────

def _resumo(loja, pedido) -> str:
    from apps.whatsapp.formatacao import moeda
    from apps.stores.models import StoreOrderItem

    itens = '\n'.join(
        f'• {item.quantity}x {item.product_name}'
        for item in StoreOrderItem.objects.filter(order_id=pedido.id)
    )
    entrega = (
        f"🛵 Entrega: {moeda(pedido.delivery_fee)}\n" if pedido.delivery_fee else ''
    )
    return (
        f'🧾 *Pedido #{pedido.order_number} recebido pela ligação!*\n\n'
        f'{itens}\n\n'
        f'{entrega}'
        f'💰 *Total: {moeda(pedido.total)}*\n\n'
        '💳 *Para confirmar, pague o PIX* — o código está na próxima mensagem 👇\n\n'
        '_Mudou de ideia? Responda *cancelar*._'
    )


def _mandar_no_whatsapp(loja, pedido, telefone: str, codigo_pix: str) -> str:
    """'enviado' | 'modelo' | 'nao_enviado'. Falha aqui não desfaz o pedido."""
    from apps.automation.mensageiro import janela, modelo
    from apps.stores.services.links_da_vitrine import link_da_vitrine
    from apps.whatsapp.services.message_service import MessageService

    conta = loja.get_whatsapp_account()
    if conta is None:
        return 'nao_enviado'
    servico = MessageService()
    meta = {'origem': 'ligacao', 'order_number': pedido.order_number}
    try:
        if janela.aberta(conta, telefone):
            servico.send_text_message(account_id=str(conta.id), to=telefone, text=_resumo(loja, pedido), metadata=meta)
            if codigo_pix:
                # Código SOZINHO na mensagem: segurar → copiar.
                servico.send_text_message(account_id=str(conta.id), to=telefone, text=codigo_pix, metadata=meta)
            return 'enviado'
        if modelo.modelo_aprovado(conta):
            link = link_da_vitrine(loja, f'orders/{pedido.access_token}')
            servico.send_template_message(
                account_id=str(conta.id), to=telefone,
                template_name=modelo.NOME_DO_MODELO, language_code=modelo.IDIOMA,
                components=modelo.componentes(
                    pedido.customer_name, pedido.order_number, loja.name,
                    f'foi recebido pela ligação. Pague o Pix por aqui: {link}',
                ),
                metadata={**meta, 'por_modelo': True},
            )
            return 'modelo'
    except Exception as erro:  # noqa: BLE001 — o pedido já existe; o agente avisa o cliente
        logger.warning('[ligacao] %s pedido %s sem WhatsApp: %s', loja.slug, pedido.order_number, erro)
    return 'nao_enviado'
