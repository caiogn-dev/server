"""Tarefas do módulo de entregas."""
import logging

from celery import shared_task

logger = logging.getLogger(__name__)

TEXTO = '{oi}! O entregador está chegando aí 🛵'


def _conta_da_loja(loja):
    return getattr(loja, 'whatsapp_account', None)


@shared_task
def avisar_que_o_entregador_esta_chegando(pedido_id: str):
    """WhatsApp ao cliente quando o GPS do entregador chega perto (ver `services.chegada`).

    Pelo canal, como os avisos de status: dentro da janela de 24 h sai o texto;
    fora dela não sai nada (sem template — dono, 05/10). O aviso desligado da
    loja (avisos de status) também cala este.
    """
    from apps.automation.mensageiro import enviar_texto
    from apps.automation.textos_de_aviso import renderizar_aviso, variaveis_do_pedido
    from apps.core.utils import telefone_para_envio_e164
    from apps.stores.models import StoreOrder

    pedido = StoreOrder.objects.select_related('store').filter(pk=pedido_id).first()
    if pedido is None or pedido.status != 'out_for_delivery':
        return
    perfil = getattr(pedido.store, 'automation_profile', None) or _perfil(pedido.store)
    if perfil is not None and not getattr(perfil, 'order_status_notification_enabled', True):
        return
    conta, destino = _conta_da_loja(pedido.store), telefone_para_envio_e164(pedido.customer_phone or '')
    if conta is None or not destino:
        return
    texto = renderizar_aviso(TEXTO, variaveis_do_pedido(pedido))
    enviada = enviar_texto(conta, destino, texto, evento='order_arriving', extra={
        'source': 'entregador_chegando', 'order_id': str(pedido.pk), 'order_number': pedido.order_number,
    })
    if enviada is None:
        logger.info('[chegando] %s: fora da janela de 24 h, não saiu', pedido.order_number)


def _perfil(loja):
    from apps.automation.models import CompanyProfile
    return CompanyProfile.objects.filter(store=loja).first()
