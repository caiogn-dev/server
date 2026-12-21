"""Convite de avaliação: por qual canal ele sai e, quando não sai, por quê.

Cê Saladas, 30 dias até 21/12/2026: 144 entregues com telefone, 44 convites
tentados, 21 chegaram. 23 falharam fora da janela de 24 h (131047) e 100 nem
foram tentados — 82 em conversa no modo humano, que calava o convite sem
deixar rastro. Agrião e Ivoneth não têm conta de WhatsApp: nunca convidaram.

Decisões do dono (21/12):
1. O convite sai mesmo com a conversa no modo humano (a exceção mora no canal).
2. Sem WhatsApp possível, vai por e-mail se o cliente tiver e-mail.

Ordem: WhatsApp (conta + telefone + janela aberta) → e-mail → motivo gravado.

Rastro: `StoreOrder.metadata['convite_avaliacao']` e uma linha de log
`[convite_avaliacao] ... motivo=<motivo>`. Sem migration: o metadata já é o
lugar de "o que aconteceu com este pedido", e a contagem sai por SQL.
"""
from __future__ import annotations

import json
import logging

from django.db.models.expressions import RawSQL
from django.utils import timezone

logger = logging.getLogger(__name__)

CHAVE = 'convite_avaliacao'
EVENTO = 'feedback_request'

# Motivos de o convite NÃO sair.
NAO_ENTREGUE = 'nao_entregue'
CANCELADO = 'cancelado'
PEDIDO_DE_TESTE = 'pedido_de_teste'
PEDIDO_DE_MARKETPLACE = 'pedido_de_marketplace'
JA_AVALIADO = 'ja_avaliado'
JA_CONVIDADO = 'ja_convidado'
DESLIGADO = 'desligado'          # loja desligou (ou nunca teve) o convite no painel
SEM_CONTATO = 'sem_contato'      # sem celular e sem e-mail
SEM_CANAL = 'sem_canal'          # loja sem WhatsApp e cliente sem e-mail
SEM_JANELA = 'sem_janela'        # janela de 24 h fechada e cliente sem e-mail
SEM_TELEFONE = 'sem_telefone'    # (só no campo `whatsapp`: por que foi por e-mail)
WHATSAPP_FALHOU = 'whatsapp_falhou'
RECUSOU_EMAIL = 'recusou_email'  # saiu da lista de e-mail da loja
EMAIL_FALHOU = 'email_falhou'

STATUS_CANCELADOS = ('cancelled', 'refunded', 'failed')
#: Avaliação de pedido de app é do app: quem pediu pelo iFood avalia no iFood.
FONTES_DE_MARKETPLACE = ('ifood', '99food')
#: Situação da inscrição que diz "não me mande e-mail".
INSCRICAO_RECUSADA = ('unsubscribed', 'bounced', 'complained')


def convidar(order) -> str:
    """Manda o convite pelo melhor canal. Devolve o canal ou o motivo."""
    motivo = _motivo_para_nao_convidar(order)
    if motivo:
        return _nao_saiu(order, motivo)

    texto = _texto_do_whatsapp(order)
    if texto is None:
        return _nao_saiu(order, DESLIGADO)

    por_que_nao_whatsapp = _tentar_whatsapp(order, texto)
    if por_que_nao_whatsapp is None:
        return _saiu(order, 'whatsapp')

    email = _email_do_cliente(order)
    if not email:
        motivo = {SEM_TELEFONE: SEM_CONTATO, SEM_CANAL: SEM_CANAL}.get(por_que_nao_whatsapp, por_que_nao_whatsapp)
        return _nao_saiu(order, motivo)
    if _recusou_email(order, email):
        return _nao_saiu(order, RECUSOU_EMAIL, whatsapp=por_que_nao_whatsapp)

    from apps.marketing.services.email_marketing_service import email_marketing_service

    resultado = email_marketing_service.send_review_invite_email(order, email)
    if not resultado.get('success'):
        return _nao_saiu(order, EMAIL_FALHOU, whatsapp=por_que_nao_whatsapp)
    return _saiu(order, 'email', whatsapp=por_que_nao_whatsapp)


# ── Filtros ────────────────────────────────────────────────────────────────

def _motivo_para_nao_convidar(order) -> str | None:
    if order.status in STATUS_CANCELADOS:
        return CANCELADO
    if order.status != 'delivered':
        return NAO_ENTREGUE
    if (order.metadata or {}).get('is_test') is True:
        return PEDIDO_DE_TESTE
    if order.source in FONTES_DE_MARKETPLACE:
        return PEDIDO_DE_MARKETPLACE
    if _ja_avaliado(order):
        return JA_AVALIADO
    if ja_convidado(order):
        return JA_CONVIDADO
    return None


def _ja_avaliado(order) -> bool:
    from apps.stores.models import StoreReview

    return StoreReview.objects.filter(order_id=order.pk).exists()


def ja_convidado(order) -> bool:
    """Já saiu convite por algum canal?

    O registro no pedido nasceu em 21/12; antes disso o único rastro é a
    mensagem no inbox. Convite que falhou não conta — ele não chegou.
    """
    from django.db.models import Q

    from apps.whatsapp.models import Message

    registro = (order.metadata or {}).get(CHAVE) or {}
    if registro.get('canal'):
        return True
    # `created_at` primeiro: é indexado e corta a tabela inteira de mensagens
    # para as poucas depois do pedido; o metadata não tem índice.
    return Message.objects.filter(
        Q(metadata__evento=EVENTO) | Q(metadata__source=EVENTO),
        created_at__gte=order.created_at, direction='outbound', metadata__order_id=str(order.pk),
    ).exclude(status=Message.MessageStatus.FAILED).exists()


def _texto_do_whatsapp(order) -> str | None:
    """Texto do convite, ou `None` quando a loja não quer convite.

    O interruptor é a mensagem automática "Solicitar avaliação" do painel: vale
    para os dois canais. Desligada lá, não vai nem por e-mail.
    """
    from apps.automation.models import AutoMessage

    perfil = getattr(order.store, 'automation_profile', None)
    if perfil is None:
        return None
    modelo = AutoMessage.objects.filter(company=perfil, event_type=EVENTO, is_active=True).first()
    if modelo is None:
        return None
    return modelo.render_message({
        'customer_name': order.customer_name,
        'order_number': order.order_number,
    })


# ── WhatsApp ───────────────────────────────────────────────────────────────

def _tentar_whatsapp(order, texto: str) -> str | None:
    """`None` = saiu. Senão, o motivo de não ter saído pelo WhatsApp."""
    from apps.automation import mensageiro
    from apps.automation.mensageiro import janela
    from apps.core.utils import telefone_para_envio_e164
    from apps.whatsapp.tasks.automation_tasks import _get_account_for_profile

    telefone = telefone_para_envio_e164(order.customer_phone or '')
    if not telefone:
        return SEM_TELEFONE
    conta = _get_account_for_profile(getattr(order.store, 'automation_profile', None))
    if conta is None:
        return SEM_CANAL
    # Fora da janela, texto livre é 131047 certo — 23 de 44 convites em 30 dias.
    # Não há modelo aprovado de avaliação na Meta (21/12); quando houver, entra aqui.
    if not janela.aberta(conta, telefone):
        return SEM_JANELA

    try:
        enviada = mensageiro.enviar_botoes(
            conta, telefone, texto,
            [
                {'id': f'rating_5_{order.id}', 'title': '⭐⭐⭐⭐⭐'},
                {'id': f'rating_3_{order.id}', 'title': '⭐⭐⭐'},
                {'id': f'rating_1_{order.id}', 'title': '⭐'},
            ],
            evento=EVENTO,
            extra={'source': EVENTO, 'order_id': str(order.id), 'order_number': order.order_number},
        )
    except mensageiro.EnvioFalhou as erro:
        logger.warning('[convite_avaliacao] pedido=%s WhatsApp recusou: %s', order.order_number, erro)
        return SEM_JANELA if janela.e_janela_fechada(erro) else WHATSAPP_FALHOU
    if enviada is None:  # o canal segurou (janela fechou entre a checagem e o envio)
        return SEM_JANELA
    return None


# ── E-mail ─────────────────────────────────────────────────────────────────

def _email_do_cliente(order) -> str:
    """E-mail de verdade do cliente: o do pedido, senão o da conta dele."""
    from apps.core.services.customer_identity import CustomerIdentityService
    from apps.marketing.services.marca_da_loja import contatos_reais

    candidatos = [order.customer_email, getattr(getattr(order, 'customer', None), 'email', '')]
    for email in candidatos:
        email = (email or '').strip()
        if contatos_reais([email]) and not CustomerIdentityService.is_placeholder_email(email):
            return email
    return ''


def _recusou_email(order, email: str) -> bool:
    from apps.marketing.models import Subscriber

    return Subscriber.objects.filter(
        store_id=order.store_id, email__iexact=email, status__in=INSCRICAO_RECUSADA,
    ).exists()


# ── Registro ───────────────────────────────────────────────────────────────

def _saiu(order, canal: str, whatsapp: str | None = None) -> str:
    registro = {'canal': canal, 'em': timezone.now().isoformat()}
    if whatsapp:
        registro['whatsapp'] = whatsapp
    _gravar(order, registro)
    logger.info('[convite_avaliacao] pedido=%s loja=%s canal=%s%s', order.order_number,
                order.store.slug, canal, f' whatsapp={whatsapp}' if whatsapp else '')
    return canal


def _nao_saiu(order, motivo: str, whatsapp: str | None = None) -> str:
    logger.info('[convite_avaliacao] pedido=%s loja=%s motivo=%s%s', order.order_number,
                getattr(order.store, 'slug', ''), motivo, f' whatsapp={whatsapp}' if whatsapp else '')
    # Convite que já saiu não perde o registro para a rodada repetida.
    if not ((order.metadata or {}).get(CHAVE) or {}).get('canal'):
        registro = {'motivo': motivo, 'em': timezone.now().isoformat()}
        if whatsapp:
            registro['whatsapp'] = whatsapp
        _gravar(order, registro)
    return motivo


def _gravar(order, registro: dict) -> None:
    """Merge atômico só desta chave: não pisa no metadata que outro processo
    gravou no meio (pagamento, impressão) e não dispara o post_save do pedido."""
    from apps.stores.models import StoreOrder

    StoreOrder.objects.filter(pk=order.pk).update(
        metadata=RawSQL("COALESCE(metadata, '{}'::jsonb) || %s::jsonb", (json.dumps({CHAVE: registro}),)),
    )
    order.metadata = {**(order.metadata or {}), CHAVE: registro}
