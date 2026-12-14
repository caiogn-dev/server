"""Quem está esperando uma pessoa responder — montado a partir da conversa.

A página "Fila humana" lia `HandoverRequest`, tabela que nada preenchia
(0 linhas em 19/09/2026). A verdade sempre esteve na conversa: modo humano +
o cliente escreveu depois da nossa última resposta = esperando.
"""
from django.utils import timezone

from apps.conversations.services.atendimento_humano import ultima_atividade_humana


def _nome(conversa) -> str:
    return (
        (conversa.contact_name or '').strip()
        or (getattr(conversa, 'anno_unified_name', '') or '').strip()
        or conversa.phone_number
    )


def _esta_esperando(conversa) -> bool:
    from apps.conversations.services.operacao_humana import esta_esperando

    return esta_esperando(conversa)


def _item(conversa, agora) -> dict:
    from apps.conversations.services import operacao_humana as op

    handover = getattr(conversa, 'handover', None)
    escreveu = conversa.last_customer_message_at
    motivo = op.motivo(conversa)
    desde = op.esperando_desde(conversa)
    return {
        'id': str(conversa.id),
        'telefone': conversa.phone_number,
        'nome': _nome(conversa),
        'motivo': motivo,
        'humano_desde': getattr(handover, 'last_transfer_at', None),
        'cliente_escreveu_em': escreveu,
        'esperando_desde': desde,
        'esperando_ha_segundos': op.segundos_desde(desde, agora),
        'minutos_esperando': op.segundos_desde(desde, agora) // 60,
        'ultima_mensagem': (getattr(conversa, 'anno_last_text', '') or '')[:160],
        'atendente': op.atendente(conversa),
        'modo': conversa.mode,
    }


def ordenar_esperando(itens: list) -> list:
    """Reclamação primeiro (cliente com pedido errado na mão, 25/09); depois
    quem travou no meio do pedido (venda em risco, 07/10); depois maior
    espera — é quem o atendente pega antes."""
    prioridade = {'cliente_bravo': -1, 'reclamacao': 0, 'travou_no_pedido': 1}
    return sorted(itens, key=lambda i: (
        prioridade.get((i.get('motivo') or {}).get('codigo'), 2),
        -i['esperando_ha_segundos'],
    ))


def montar_fila(conversas, agora=None) -> dict:
    """`conversas`: queryset já restrito ao que o usuário pode ver."""
    from apps.conversations.models import Conversation

    from apps.stores.metrics.indicadores import esperando_resposta

    agora = agora or timezone.now()
    hoje = timezone.localtime(agora).date()
    # "Esperando" é a régua única do painel (Início, Conversas e esta tela):
    # cliente falou por último, sem resposta, nas últimas 48 h — em qualquer
    # modo. Conversa do bot que ficou sem resposta também precisa de uma
    # pessoa. Antes: só modo humano e sem janela (o card mostrava 23 com
    # gente de uma semana atrás; a lista cortava em 24 h e mostrava 10).
    esperando_ids = set()
    esperando = []
    for conversa in esperando_resposta(conversas, agora):
        esperando_ids.add(conversa.pk)
        esperando.append(_item(conversa, agora))
    em_atendimento = []
    for conversa in conversas.filter(mode=Conversation.ConversationMode.HUMAN):
        if conversa.pk in esperando_ids or _esta_esperando(conversa):
            continue
        marco = ultima_atividade_humana(conversa)
        # Humana parada de outro dia não é fila: volta ao bot na próxima
        # mensagem do cliente (decisão do dono, 19/09).
        if marco and timezone.localtime(marco).date() >= hoje:
            em_atendimento.append(_item(conversa, agora))
    esperando = ordenar_esperando(esperando)
    return {
        'esperando': esperando,
        'em_atendimento': em_atendimento,
        'total_esperando': len(esperando),
        'total_em_atendimento': len(em_atendimento),
        'resumo': {
            'esperando': len(esperando),
            'em_atendimento': len(em_atendimento),
            'mais_antiga_segundos': esperando[0]['esperando_ha_segundos'] if esperando else 0,
        },
    }
