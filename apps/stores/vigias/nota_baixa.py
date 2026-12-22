"""Vigia "Avaliação de 1 a 3": avisa o dono, uma vez por avaliação.

Antes, nota baixa entrava no banco e ninguém ficava sabendo (a nota 3 de 21/12
está lá sem motivo e sem aviso). O aviso fica no painel e vai por e-mail, se
cadastrado, e respeita o vigia ligado, a pausa ("PARAR AVISOS") e o tipo
desligado no painel.

Pelo WhatsApp NÃO: desde 01/10 a Meta cobra até a mensagem dentro da janela de
24 h, e o dono não quer gastar com isso (22/12).

Espera alguns minutos antes de avisar: o voto do WhatsApp chega sem motivo e o
robô pede o motivo logo em seguida. Avisar na hora mandaria só "nota 2" — o
dono precisa ler O QUE deu errado.
"""
from __future__ import annotations

import logging

from django.conf import settings
from django.db import IntegrityError, transaction

from apps.stores.vigias import por_email

logger = logging.getLogger(__name__)

TIPO = 'nota_baixa'
NOTA_MAXIMA = 3
ESPERA_EM_SEGUNDOS = 10 * 60
PRIORIDADE = 9

PILARES = (
    ('rating_comida', 'Comida'),
    ('rating_entrega', 'Entrega'),
    ('rating_atendimento', 'Atendimento'),
)


def link_do_pedido(pedido) -> str:
    painel = (getattr(settings, 'BILLING_PANEL_URL', '') or 'https://painel.cardapidex.com.br').rstrip('/')
    return f'{painel}/orders/{pedido.id}'


def compor(avaliacao) -> tuple[str, str]:
    """(título, texto do painel e do e-mail)."""
    pedido = avaliacao.order
    quem = (avaliacao.customer_name or pedido.customer_name or 'O cliente').strip()
    titulo = f'Nota {avaliacao.rating} no pedido #{pedido.order_number}'
    motivo = ' '.join((avaliacao.comment or '').split())
    explicacao = f'“{motivo}”' if motivo else 'sem dizer o motivo'
    pilares = ' · '.join(
        f'{nome} {getattr(avaliacao, campo)}' for campo, nome in PILARES
        if getattr(avaliacao, campo, None) is not None
    )
    texto = f'{quem}: {explicacao}' + (f' ({pilares})' if pilares else '')
    return titulo, texto


def _config_ligada(loja):
    from apps.stores.models import VigiaConfig

    config = VigiaConfig.objects.filter(store=loja).first()
    if config is None or not config.em_operacao or not config.tipo_ligado(TIPO):
        return None
    return config


def avisar(avaliacao_id: str):
    """Roda na tarefa. Devolve o `VigiaAviso` criado, ou None se não havia o que avisar."""
    from apps.stores.models import StoreReview, VigiaAviso

    avaliacao = (StoreReview.objects.select_related('order', 'store')
                 .filter(pk=avaliacao_id).first())
    if avaliacao is None or avaliacao.rating > NOTA_MAXIMA:
        return None
    loja = avaliacao.store
    config = _config_ligada(loja)
    if config is None:
        return None

    titulo, texto = compor(avaliacao)
    try:
        with transaction.atomic():  # savepoint: a repetição não estraga a transação de quem chamou
            aviso = VigiaAviso.objects.create(
                store=loja, tipo=TIPO, chave=f'{TIPO}:{avaliacao.id}', grupo=f'{TIPO}:{avaliacao.order_id}',
                prioridade=PRIORIDADE, titulo=titulo[:120], texto=texto[:400],
                dados={'nota': avaliacao.rating, 'pedido': str(avaliacao.order_id),
                       'numero': avaliacao.order.order_number, 'link': link_do_pedido(avaliacao.order)},
            )
    except IntegrityError:
        return None  # já avisado (a tarefa roda a cada salvamento de nota baixa)

    enviado = bool(config.email) and por_email.enviar(
        loja, config.email, 'alerta', aviso.criado_em.date(), [aviso])
    logger.info('[vigia] nota baixa %s na loja %s: painel%s', avaliacao.id, loja.id,
                ' + e-mail' if enviado else '')
    return aviso


def agendar(avaliacao) -> None:
    """Chamado pelo sinal. Só agenda — a tarefa relê a avaliação e decide."""
    if avaliacao.rating is None or avaliacao.rating > NOTA_MAXIMA:
        return
    from apps.stores.tasks import avisar_nota_baixa

    avaliacao_id = str(avaliacao.id)

    def _enfileirar():
        # O aviso é extra: fila fora do ar não pode virar 500 para quem avaliou.
        try:
            avisar_nota_baixa.apply_async(args=[avaliacao_id], countdown=ESPERA_EM_SEGUNDOS)
        except Exception:  # noqa: BLE001
            logger.exception('[vigia] não deu para agendar o aviso da nota baixa %s', avaliacao_id)

    transaction.on_commit(_enfileirar)
