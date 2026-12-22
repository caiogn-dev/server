"""
Django signals for the stores app.
"""
import logging
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.db.models.signals import post_save, post_delete, pre_save
from django.dispatch import receiver

logger = logging.getLogger(__name__)

# Tracks previous status so we can detect transitions in post_save
_ORDER_PREV_STATUS = {}


@receiver(post_save, sender='stores.Store')
def invalidate_store_slug_cache(sender, instance, **kwargs):
    """Bust the storefront slug cache when a store is saved."""
    try:
        cache.delete(f'store:slug:{instance.slug}')
        cache.delete(f'catalog:{instance.slug}')
    except Exception as e:
        logger.warning("Failed to invalidate store cache for %s: %s", instance.slug, e)


@receiver(pre_save, sender='stores.StoreProduct')
@receiver(pre_save, sender='stores.StoreCombo')
@receiver(pre_save, sender='stores.StoreProductVariant')
@receiver(pre_save, sender='stores.StoreCategory')
@receiver(pre_save, sender='stores.StoreProductType')
def padronizar_foto_do_cardapio(sender, instance, **kwargs):
    """Foto nova vira WebP ≤1280px antes de gravar (services/foto_do_cardapio)."""
    from apps.stores.services.foto_do_cardapio import normalizar_instancia
    normalizar_instancia(instance)


@receiver(post_save, sender='stores.StoreProduct')
@receiver(post_delete, sender='stores.StoreProduct')
def invalidate_catalog_on_product_change(sender, instance, **kwargs):
    """Bust the catalog + agent menu cache whenever a product is saved OR deleted.

    O delete é essencial: o cardápio do agente lista só produtos e o bot oferece
    APENAS o que está nele; sem post_delete um produto removido continuaria sendo
    oferecido por até 30min (TTL do cache).
    """
    try:
        slug = instance.store.slug if instance.store_id else None
        if slug:
            cache.delete(f'catalog:{slug}')
    except Exception as e:
        logger.warning("Failed to invalidate catalog cache on product save: %s", e)
    try:
        from apps.agents.services.langchain_service import invalidate_menu_context
        invalidate_menu_context(instance.store_id)
    except Exception as e:
        logger.warning("Failed to invalidate agent menu_ctx: %s", e)


@receiver(post_save, sender='stores.StoreProduct')
def pausar_ou_retomar_por_estoque(sender, instance, **kwargs):
    """Produto salvo (painel, importação) com a flag `pausar_ao_zerar`: zerou, sai; repôs, volta."""
    if not getattr(instance, 'pausar_ao_zerar', False):
        return
    from apps.stores.services.pausa_por_estoque import pausar_se_zerou, retomar_se_repos
    if pausar_se_zerou([instance.id]):
        instance.status = 'out_of_stock'
    elif retomar_se_repos([instance.id]):
        instance.status = 'active'


@receiver(post_save, sender='stores.StoreCategory')
@receiver(post_delete, sender='stores.StoreCategory')
def invalidate_catalog_on_category_change(sender, instance, **kwargs):
    """Bust the catalog + agent menu cache whenever a category is saved OR deleted."""
    try:
        slug = instance.store.slug if instance.store_id else None
        if slug:
            cache.delete(f'catalog:{slug}')
    except Exception as e:
        logger.warning("Failed to invalidate catalog cache on category save: %s", e)
    try:
        from apps.agents.services.langchain_service import invalidate_menu_context
        invalidate_menu_context(instance.store_id)
    except Exception as e:
        logger.warning("Failed to invalidate agent menu_ctx: %s", e)


@receiver(post_save, sender='stores.StoreCombo')
def invalidate_catalog_on_combo_change(sender, instance, **kwargs):
    """Bust the catalog cache whenever a combo is saved."""
    try:
        slug = instance.store.slug if instance.store_id else None
        if slug:
            cache.delete(f'catalog:{slug}')
    except Exception as e:
        logger.warning("Failed to invalidate catalog cache on combo save: %s", e)


@receiver(post_save, sender='stores.Store')
@receiver(post_save, sender='stores.StoreProduct')
@receiver(post_delete, sender='stores.StoreProduct')
@receiver(post_save, sender='stores.StoreProductVariant')
@receiver(post_delete, sender='stores.StoreProductVariant')
@receiver(post_save, sender='stores.StoreProductType')
@receiver(post_delete, sender='stores.StoreProductType')
@receiver(post_save, sender='stores.StoreCategory')
@receiver(post_delete, sender='stores.StoreCategory')
@receiver(post_save, sender='stores.StoreCombo')
@receiver(post_delete, sender='stores.StoreCombo')
def avisar_o_cardapio(sender, instance, **kwargs):
    """Catálogo mudou → o cardápio refaz a página da loja (services/aviso_ao_cardapio).

    Variação e tipo também apagam o catálogo cacheado aqui: antes ninguém
    apagava, e a mudança esperava os 5 min do TTL.
    """
    try:
        if sender.__name__ == 'Store':
            slug = instance.slug
        elif sender.__name__ == 'StoreProductVariant':
            slug = instance.product.store.slug
        else:
            slug = instance.store.slug if instance.store_id else None
        if not slug:
            return
        cache.delete(f'catalog:{slug}')
        from apps.stores.services.aviso_ao_cardapio import avisar_que_o_cardapio_mudou
        avisar_que_o_cardapio_mudou(slug)
    except Exception as e:
        logger.warning("Failed to notify storefront of catalog change: %s", e)


@receiver(pre_save, sender='stores.StoreOrder')
def capture_order_previous_status(sender, instance, **kwargs):
    """Capture previous status before save for transition detection.

    Sets instance._pre_save_status so the automation signals module can skip
    its own duplicate DB query.
    """
    if not instance.pk:
        return

    if hasattr(instance, '_pre_save_status'):
        _ORDER_PREV_STATUS[instance.pk] = instance._pre_save_status
        return

    previous_status = (
        sender.objects
        .filter(pk=instance.pk)
        .values_list('status', flat=True)
        .first()
    )
    instance._pre_save_status = previous_status
    _ORDER_PREV_STATUS[instance.pk] = previous_status


@receiver(post_save, sender='stores.StoreOrder')
def descartar_status_anterior_em_cache(sender, instance, **kwargs):
    """`_pre_save_status` vale para UM save, não para a vida do objeto.

    O pk do pedido é UUID com default, então já existe antes do INSERT: o
    pre_save do create grava `_pre_save_status = None` na instância. Sem este
    descarte, o próximo save do MESMO objeto (ex.: lançar pagamento sem mexer
    no status, ou salvar de novo depois de `update_status`) lia aquele valor
    velho, achava que o status tinha mudado e reenviava o aviso de status ao
    cliente. Os consumidores leem os dicionários `_ORDER_PREV_STATUS`, já
    preenchidos no pre_save, então descartar aqui não lhes tira nada.
    """
    instance.__dict__.pop('_pre_save_status', None)


@receiver(post_save, sender='stores.StoreOrder')
def avisar_quadro_da_mudanca_de_status(sender, instance, created, **kwargs):
    """Status mudou → o quadro de pedidos do painel fica sabendo (01/12/2026).

    O aviso era chamado à mão em cada lugar que muda o status, e vários
    esqueciam (iFood/99, entregador iFood, comandos do WhatsApp, edição do
    pedido): o cartão ficava no status velho até o F5. Aqui vale para todo
    `save()`. Precisa vir ANTES dos receivers que fazem `pop` no
    `_ORDER_PREV_STATUS`. Aviso repetido (quem já avisava à mão) é inofensivo:
    o painel só reaplica o mesmo status.

    Tipo explícito (não o padrão): o padrão vira `order.paid` em pedido pago,
    e no painel isso toca o som de PIX a cada mudança de status.
    """
    if created or not instance.pk:
        return
    anterior = _ORDER_PREV_STATUS.get(instance.pk)
    if anterior is None or anterior == instance.status:
        return
    tipo = 'order.cancelled' if instance.status == 'cancelled' else 'order.updated'
    try:
        from apps.stores.services import realtime_service
        transaction.on_commit(lambda: realtime_service.broadcast_order_event(instance, event_type=tipo))
    except Exception:
        logger.exception("avisar_quadro_da_mudanca_de_status: pedido %s", instance.pk)


@receiver(post_save, sender='stores.StoreOrder')
def on_order_created(sender, instance, created, **kwargs):
    """Trigger push notification when a new order is created."""
    if not created:
        return
    try:
        from apps.stores.tasks import notify_new_order_push
        order_id = str(instance.id)
        transaction.on_commit(lambda: notify_new_order_push.delay(order_id))
    except Exception as e:
        logger.error(f"on_order_created signal error: {e}")


@receiver(post_save, sender='stores.StoreOrder')
def update_customer_stats_for_order(sender, instance, update_fields, **kwargs):
    """Keep customer dashboard numbers aligned with paid orders.

    Only fires when payment_status transitions to 'paid'; delegates work to
    a Celery task to avoid N+1 queries on the hot request path.
    """
    if instance.payment_status != 'paid':
        return
    # Skip if this save didn't touch payment_status at all
    if update_fields is not None and 'payment_status' not in update_fields:
        return
    try:
        from apps.stores.tasks import update_customer_stats_on_payment
        order_id = str(instance.id)
        transaction.on_commit(lambda: update_customer_stats_on_payment.delay(order_id))
    except Exception as e:
        logger.error("update_customer_stats_for_order signal error: %s", e)


@receiver(post_save, sender='stores.StoreOrder')
def update_customer_sessions_for_order(sender, instance, **kwargs):
    """Keep automation customer sessions aligned with the linked order."""
    try:
        from apps.automation.models import CustomerSession

        sessions = CustomerSession.objects.filter(
            Q(order=instance) |
            Q(external_order_id=instance.order_number) |
            Q(payment_id=str(instance.id))
        ).distinct()
        if not sessions.exists():
            return

        if instance.status in {'delivered', 'completed'}:
            session_status = CustomerSession.SessionStatus.COMPLETED
        elif instance.payment_status == 'paid':
            session_status = CustomerSession.SessionStatus.PAYMENT_CONFIRMED
        elif instance.status in {'cancelled', 'failed', 'refunded'} or instance.payment_status in {'failed', 'refunded'}:
            session_status = CustomerSession.SessionStatus.EXPIRED
        elif instance.payment_status in {'pending', 'processing'}:
            session_status = CustomerSession.SessionStatus.PAYMENT_PENDING
        else:
            session_status = CustomerSession.SessionStatus.ORDER_PLACED

        update = {
            'order': instance,
            'external_order_id': instance.order_number,
            'cart_total': instance.total,
            'cart_items_count': instance.items.count(),
            'status': session_status,
        }
        if instance.customer_name:
            update['customer_name'] = instance.customer_name
        if instance.customer_email:
            update['customer_email'] = instance.customer_email

        sessions.update(**update)
    except Exception as e:
        logger.error("update_customer_sessions_for_order signal error: %s", e)


@receiver(post_save, sender='stores.StoreOrder')
def entregador_ifood_pelo_status(sender, instance, created, **kwargs):
    """iFood Entrega: chama o entregador sozinho e cancela junto com o pedido.

    - "Ao confirmar o pedido" / "Quando ficar pronto" (escolha da loja na aba
      Integrações) → enfileira `chamar_entregador_ifood` depois do commit.
    - Pedido cancelado com entrega iFood ativa → cancela a entrega, senão o
      entregador vai buscar um pedido que não existe (e a loja paga).

    Fica ANTES do receiver da Toca porque aquele faz `pop` do status anterior.
    """
    prev_status = _ORDER_PREV_STATUS.get(instance.pk)
    if prev_status == instance.status and not created:
        return
    from apps.stores.services import entrega_ifood
    order_id = str(instance.id)

    if instance.status == 'cancelled':
        if instance.external_delivery_provider == entrega_ifood.PROVEDOR \
                and instance.external_delivery_status in entrega_ifood.ATIVOS:
            def _cancelar():
                from apps.stores.tasks import cancelar_entregador_ifood
                try:
                    cancelar_entregador_ifood.delay(order_id)
                except Exception as exc:
                    logger.warning('entregador_ifood: não enfileirou cancelamento de %s: %s', order_id, exc)
            transaction.on_commit(_cancelar)
        return

    try:
        preparo_s = entrega_ifood.deve_chamar_sozinho(instance, instance.status)
    except Exception as exc:  # decidir nunca derruba o save do pedido
        logger.warning('entregador_ifood: não decidiu %s: %s', order_id, exc)
        return
    if preparo_s is None:
        return

    def _chamar():
        from apps.stores.tasks import chamar_entregador_ifood
        try:
            chamar_entregador_ifood.delay(order_id)
        except Exception as exc:
            logger.warning('entregador_ifood: não enfileirou %s: %s', order_id, exc)
    transaction.on_commit(_chamar)


@receiver(post_save, sender='stores.StoreOrder')
def on_order_confirmed_dispatch_toca(sender, instance, created, **kwargs):
    """
    When a delivery order becomes 'confirmed', auto-dispatch to Toca Delivery
    if the store has it enabled and the order hasn't been dispatched yet.
    """
    from django.conf import settings

    if not getattr(settings, 'TOCA_DELIVERY_ENABLED', False):
        meta = getattr(instance.store, 'metadata', None) or {}
        if meta.get('delivery_provider') != 'toca':
            return

    if instance.status != 'confirmed':
        return

    prev_status = _ORDER_PREV_STATUS.pop(instance.pk, None)
    if prev_status == 'confirmed':
        return  # status didn't change

    if instance.delivery_method != 'delivery':
        return

    if instance.external_delivery_id:
        return  # already dispatched

    try:
        from apps.stores.tasks import dispatch_order_to_toca_delivery
        order_id = str(instance.id)
        transaction.on_commit(lambda: dispatch_order_to_toca_delivery.delay(order_id))
    except Exception as exc:
        logger.error('on_order_confirmed_dispatch_toca: failed to enqueue task: %s', exc)


@receiver(post_save, sender='stores.StoreOrder')
def conferir_endereco_ao_criar_pedido(sender, instance, created, **kwargs):
    """Pin e endereço escrito têm que concordar — ninguém conferia.

    Só na criação: a conferência custa uma chamada de reverse geocode, e o
    endereço não muda a cada troca de status. Vai para a fila porque é rede —
    o cliente não espera o Google para fechar pedido.

    Origem: CE-2608140823, pin a 5,15 km do endereço digitado. O Maps segue a
    coordenada, e o frete também.
    """
    if not created or not instance.delivery_address:
        return

    from django.db import transaction

    def _enfileirar():
        from apps.stores.tasks import conferir_endereco_do_pedido
        try:
            conferir_endereco_do_pedido.delay(str(instance.id))
        except Exception as exc:
            # Broker fora do ar não pode derrubar a venda.
            logger.warning('Não consegui conferir o endereço do pedido %s: %s',
                           instance.id, exc)

    transaction.on_commit(_enfileirar)


@receiver(post_save, sender='stores.StoreOrder')
def ativar_plano_quando_a_venda_e_paga(sender, instance, update_fields, **kwargs):
    """Venda do plano (cartão, vale ou maquininha) paga → plano ativo. Idempotente."""
    if getattr(instance, 'source', '') != 'plano' or instance.payment_status != 'paid':
        return
    if update_fields is not None and 'payment_status' not in update_fields:
        return
    meta = instance.metadata or {}
    if not (meta.get('pago_pela_venda') or meta.get('maquininha')):
        return  # Pix ativa no webhook, antes de a venda nascer paga.
    from apps.stores.services.plano_de_saladas import PlanoDeSaladas
    PlanoDeSaladas.ativar_pela_venda(instance)


@receiver(post_save, sender='stores.StoreReview')
def avisar_dono_de_nota_baixa(sender, instance, **kwargs):
    """Nota de 1 a 3 → aviso ao dono pelo canal dos vigias, depois de alguns minutos
    (o motivo costuma chegar logo depois do voto do WhatsApp). Ver `vigias/nota_baixa.py`."""
    from apps.stores.vigias.nota_baixa import agendar

    agendar(instance)
