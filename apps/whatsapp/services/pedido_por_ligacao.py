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
    combos = _combos_do_cardapio(loja)
    if combos:
        resposta['combos'] = combos
    if not aberta:
        resposta['abre'] = _quando_abre(loja)
    return resposta


def _combos_ativos(loja):
    from apps.stores.models import StoreCombo

    return StoreCombo.objects.filter(store=loja, is_active=True).order_by('sort_order', 'name')


def _combos_do_cardapio(loja) -> list:
    """Combo no cardápio do Dex (24/12): sem isto ele lançava Queridinha +
    Especial avulsos (R$ 61,98) em vez do combo (R$ 59,90), e inventava
    "combo fechado" quando o cliente perguntava.

    `vem` = partes fixas (não pergunte); `escolher` = o que oferecer ao cliente.
    """
    from apps.stores.services.selecao_de_combo import partes_do_combo

    saida = []
    for combo in _combos_ativos(loja):
        partes = partes_do_combo(combo)
        if not partes:
            continue
        item = {'id': str(combo.id), 'nome': combo.name, 'preco': _dinheiro(combo.price)}
        vem = [p.opcoes[0].nome for p in partes if p.automatica]
        escolher = [
            {'parte': p.rotulo, 'quantos': p.minimo or p.maximo, 'opcoes': [o.nome for o in p.opcoes]}
            for p in partes if not p.automatica
        ]
        if vem:
            item['vem'] = vem
        if escolher:
            item['escolher'] = escolher
        saida.append(item)
    return saida


# ── entrega ─────────────────────────────────────────────────────────────────

def _falta_quadra(loja, endereco: str) -> bool:
    """Em Palmas alameda e lote se repetem em TODA quadra: sem quadra e setor a
    cotação acerta a rua errada (o robô do WhatsApp pergunta pelo mesmo motivo)."""
    from apps.stores.services.endereco_de_palmas import analisar

    if _sem_acento(getattr(loja, 'city', '')) != 'palmas':
        return False
    dado = analisar(endereco)
    return not ('quadra' in dado and 'setor' in dado)


def _cotar(loja, endereco: str, lat=None, lng=None) -> dict:
    """Com pino (endereço salvo) a taxa sai do PONTO, como no checkout."""
    from apps.stores.services.unified_delivery_service import UnifiedDeliveryService

    return UnifiedDeliveryService.calculate_delivery_fee(
        loja, delivery_method='delivery', address_text=endereco, lat=lat, lng=lng,
    ) or {}


def _sim(valor) -> bool:
    if isinstance(valor, bool):
        return valor
    return _sem_acento(valor) in {'true', 'sim', '1', 'yes', 's'}


def _salvo_de_quem_ligou(loja, cliente_ref):
    from apps.whatsapp.services import cliente_da_ligacao

    return cliente_da_ligacao.endereco_salvo(loja, cliente_da_ligacao.telefone_da_ref(loja, cliente_ref))


SEM_ENDERECO_SALVO = 'Não achei endereço salvo desse número. Peça o endereço com quadra e setor.'


def cotar_entrega(loja, endereco: str, *, cliente_ref='', usar_endereco_salvo=False) -> dict:
    endereco = ' '.join(str(endereco or '').split())
    if _sim(usar_endereco_salvo) and not endereco:
        salvo = _salvo_de_quem_ligou(loja, cliente_ref)
        if salvo is None:
            return {'disponivel': False, 'falta': 'endereco', 'mensagem': SEM_ENDERECO_SALVO}
        # O agente fala só a quadra: o endereço completo não sai daqui.
        falado = salvo['rotulo'] or 'o endereço do último pedido'
        return _resposta_da_cotacao(loja, _cotar(loja, salvo['texto'], salvo['lat'], salvo['lng']), falado)
    if _falta_quadra(loja, endereco):
        return {
            'disponivel': False, 'falta': 'quadra',
            'mensagem': 'Pergunte a quadra e o setor (ex.: 307 Norte). Em Palmas alameda e lote se repetem.',
        }
    cotacao = _cotar(loja, endereco)
    return _resposta_da_cotacao(loja, cotacao, cotacao.get('raw_address') or endereco)


def _resposta_da_cotacao(loja, cotacao: dict, endereco_falado: str) -> dict:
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
        'endereco_entendido': endereco_falado,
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


class ComboIncompleto(Exception):
    """O combo pedido tem escolha que o cliente ainda não fez."""


def _achar_combo(loja, item: dict):
    from apps.stores.services.busca_de_produto import casar_combo, normalizar

    # O Dex pode mandar o id do combo no campo de produto: aceita os dois.
    cid = str(item.get('combo_id') or item.get('produto_id') or item.get('id') or '').strip()
    combos = list(_combos_ativos(loja))
    if cid:
        for combo in combos:
            if str(combo.id) == cid:
                return combo
    pediu_combo = bool(item.get('combo'))
    nome = str(item.get('combo') or item.get('nome') or item.get('produto') or '').strip()
    if not nome:
        return None
    alvo = normalizar(nome)
    exato = [c for c in combos if normalizar(c.name) == alvo]
    if exato:
        return exato[0]
    if pediu_combo:
        return casar_combo(loja, nome)
    # Veio no campo `nome` (como produto): só aceita combo de nome inteiro,
    # senão "Salada Caesar" esgotada viraria o combo "Monte sua Salada".
    contidos = [c for c in combos if alvo in normalizar(c.name)]
    return contidos[0] if len(contidos) == 1 else None


def _linha_de_combo(combo, item: dict, quantidade: int) -> dict:
    from apps.stores.services.selecao_de_combo import montar

    escolhas = item.get('escolhas') or item.get('sabores') or []
    if isinstance(escolhas, str):
        escolhas = [e for e in escolhas.split(',')]
    montagem = montar(combo, escolhas)
    if not montagem.ok:
        raise ComboIncompleto(f'{combo.name}: {montagem.mensagem()}')
    return {'combo_id': str(combo.id), 'quantity': quantidade, 'group_selections': montagem.group_selections}


def _itens_do_pedido(loja, bruto) -> tuple[list, list]:
    """(itens para o checkout, nomes que não estão à venda).

    Levanta `ComboIncompleto` quando um combo veio sem a escolha do cliente.
    """
    produtos = list(_a_venda(loja))
    itens, faltou = [], []
    for item in _lista_de_itens(bruto):
        try:
            quantidade = max(int(item.get('quantidade') or item.get('quantity') or 1), 1)
        except (TypeError, ValueError):
            quantidade = 1
        # Combo primeiro quando o Dex disse que é combo; pelo nome, só se
        # nenhum produto casar ("Queridinha" é produto, "Queridinha +
        # Especial Filé de Frango" é combo).
        produto = None if (item.get('combo') or item.get('combo_id')) else _achar_produto(produtos, item)
        if produto is None:
            combo = _achar_combo(loja, item)
            if combo is not None:
                itens.append(_linha_de_combo(combo, item, quantidade))
                continue
            faltou.append(str(item.get('combo') or item.get('produto') or item.get('nome') or item.get('produto_id') or '?'))
            continue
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

    from apps.whatsapp.services.cliente_da_ligacao import telefone_da_ref

    # Número dito na ligação vale; sem ele, o de quem ligou (ref assinada).
    telefone = normalize_phone_number(str(dados.get('telefone') or ''))
    if len(telefone) < 12 or not telefone.startswith('55'):
        telefone = telefone_da_ref(loja, dados.get('cliente_ref'))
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

    try:
        itens, faltou = _itens_do_pedido(loja, dados.get('itens'))
    except ComboIncompleto as erro:
        # O Dex oferece as opções ao cliente e chama de novo com `escolhas`.
        return _recusa('combo', f'{erro} Pergunte ao cliente e mande as escolhas.')
    if faltou:
        return _recusa('item', f'Não está à venda agora: {", ".join(faltou)}. Confira no cardápio.')
    if not itens:
        return _recusa('item', 'Nenhum item no pedido.')

    metodo = 'pickup' if _quer_retirar(dados.get('entrega')) else 'delivery'
    endereco = ' '.join(str(dados.get('endereco') or '').split()) if metodo == 'delivery' else ''
    addr_info = None
    if metodo == 'delivery':
        if not endereco and _sim(dados.get('usar_endereco_salvo')):
            salvo = _salvo_de_quem_ligou(loja, dados.get('cliente_ref'))
            if salvo is None:
                return _recusa('endereco', SEM_ENDERECO_SALVO)
            endereco = salvo['texto']
            cotacao = _cotar(loja, endereco, salvo['lat'], salvo['lng'])
        elif not endereco:
            return _recusa('endereco', 'Preciso do endereço de entrega, com quadra e setor.')
        elif _falta_quadra(loja, endereco):
            return _recusa('endereco', 'Falta a quadra e o setor do endereço (ex.: 307 Norte).')
        else:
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
