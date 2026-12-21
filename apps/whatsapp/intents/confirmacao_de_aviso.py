"""Resposta curta a aviso de pedido: "ok", "beleza", "sim. obrigado".

21/12 (pedido do Bethoven): o robô respondeu "Como posso te ajudar? 👇" ao "Ok"
dado ao aviso de "em preparo", "Qual seria o pedido hoje?" ao "Beleza" do
"entregador chegando" e a IA puxou cardápio no "Sim. Obrigado" do "Bom
apetite!". O cliente só estava dizendo que leu.

Quem atende de verdade não responde "ok". Responde agradecimento uma vez, no
jeito do dono ("Obrigada!" → "Eu que agradeço 🫶", apps/agents/jeito_do_dono.py).
"""
from __future__ import annotations

import re
import unicodedata
from datetime import timedelta

from django.utils import timezone

# Avisos do pedido que só informam (a chave `evento` que o mensageiro grava).
# Os do Pix ("Quer o código aqui?") ficam de fora de propósito: lá "sim" é
# resposta e pede o código.
EVENTOS_DE_AVISO = frozenset({
    'order_confirmed', 'order_preparing', 'order_ready', 'order_out_for_delivery',
    'order_arriving', 'order_delivered', 'order_paid', 'order_cancelled',
    'feedback_request',
})
FECHO_DO_AGRADECIMENTO = 'Eu que agradeço 🫶'
# Passou disso, "ok" já não é resposta ao aviso.
JANELA = timedelta(hours=12)

_AGRADECIMENTO = {
    'obrigado', 'obrigada', 'obrigadao', 'obg', 'obgd', 'obgda', 'brigado', 'brigada',
    'grato', 'grata', 'agradeco', 'valeu', 'vlw', 'gratidao',
}
_CONFIRMACAO = _AGRADECIMENTO | {
    'ok', 'okay', 'okk', 'okey', 'oks', 'blz', 'beleza', 'sim', 's', 'ss', 'certo', 'certinho',
    'otimo', 'perfeito', 'show', 'top', 'joia', 'combinado', 'entendi', 'tranquilo',
    'recebi', 'recebido', 'chegou', 'massa', 'amem', 'tabom',
}
# Só acompanham: sozinhas não dizem nada ("ta" sozinho, "muito").
_ENCHIMENTO = {'muito', 'mt', 'mto', 'viu', 'ja', 'aqui', 'tudo', 'bom', 'ta', 'e', 'entao', 'ai', 'mesmo', 'demais', 'vc', 'voce'}
_EMOJI_DE_OK = set('👍🙏❤♥😋🥰😍😊🫶👏✅👌🤝😁😀🙂☺💚💛🧡💜🤍')
_MAX_PALAVRAS = 8


def _palavras(texto: str) -> list[str]:
    sem_acento = ''.join(
        c for c in unicodedata.normalize('NFKD', texto.lower()) if not unicodedata.combining(c)
    )
    # "tá bom" é uma confirmação só, feita de duas palavras que sozinhas não dizem nada.
    sem_acento = re.sub(r'\bta\s+bom\b', 'tabom', sem_acento)
    return re.findall(r'[a-z0-9]+', sem_acento)


def _so_emoji_de_ok(texto: str) -> bool:
    simbolos = [c for c in texto if not c.isspace() and unicodedata.category(c) not in ('Mn', 'Cf', 'Sk')]
    # Variação de cor de pele e seletor de variação entram como Sk/Mn/Cf acima.
    simbolos = [c for c in simbolos if not ('\U0001F3FB' <= c <= '\U0001F3FF') and c != '\ufe0f']
    return bool(simbolos) and all(c in _EMOJI_DE_OK for c in simbolos)


def eh_so_confirmacao(texto: str) -> bool:
    """Só diz "li", "certo", "obrigado" — nada a responder além de, no máximo, um fecho."""
    texto = (texto or '').strip()
    if not texto:
        return False
    palavras = _palavras(texto)
    if not palavras:
        return _so_emoji_de_ok(texto)
    if len(palavras) > _MAX_PALAVRAS:
        return False
    if not all(p in _CONFIRMACAO or p in _ENCHIMENTO for p in palavras):
        return False
    return any(p in _CONFIRMACAO for p in palavras)


def agradece(texto: str) -> bool:
    return any(p in _AGRADECIMENTO for p in _palavras(texto or ''))


def o_que_o_robo_disse_por_ultimo(conversation, agora=None) -> str | None:
    """'aviso' (aviso de pedido), 'fecho' (o nosso "Eu que agradeço") ou None.

    Olha só a última mensagem que saiu nesta conversa nas últimas 12 h. Reação
    e mensagem apagada não contam: o "👍" que o atendente pôs no aviso não muda
    a quem o cliente está respondendo.
    """
    if conversation is None:
        return None
    from apps.whatsapp.models import Message

    agora = agora or timezone.now()
    ultima = (
        Message.objects
        .filter(conversation=conversation, direction='outbound', created_at__gte=agora - JANELA)
        .exclude(message_type__in=('reaction', 'revoke'))
        .order_by('-created_at')
        .only('text_body', 'metadata')
        .first()
    )
    if ultima is None:
        return None
    if (ultima.metadata or {}).get('evento') in EVENTOS_DE_AVISO:
        return 'aviso'
    if (ultima.text_body or '').strip() == FECHO_DO_AGRADECIMENTO:
        return 'fecho'
    return None
