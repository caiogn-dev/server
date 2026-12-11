"""
WhatsApp Automation Tasks (Celery)

Tarefas proativas automatizadas:
- Lembretes de pagamento PIX
- Recuperação de carrinho abandonado
- Notificações de status de pedido
- Solicitações de feedback
"""
from celery import shared_task
from django.utils import timezone
from datetime import timedelta
import logging

from apps.core.pii import mask_phone

from apps.automation.mensageiro import envio_unico

logger = logging.getLogger(__name__)


def _get_store_profile(store):
    """
    Return the CompanyProfile for a Store.

    CompanyProfile uses related_name='automation_profile' on its store FK,
    so store.automation_profile is the correct accessor.
    """
    return getattr(store, 'automation_profile', None)


def _notifications_suppressed(order) -> bool:
    """Este pedido deve ficar em silêncio?

    DUAS DECISÕES DIFERENTES, e as duas calam:

    1. A LOJA, sobre ESTE pedido (`metadata.suppress_notifications`): venda de
       balcão, cliente que já está ali na frente.

    2. O CLIENTE, sobre TODOS os dele (`preferences.notifications_whatsapp`).
       O interruptor existia no perfil desde sempre e nunca foi lido por
       ninguém: o cliente desligava e as mensagens continuavam chegando. Um
       botão que não controla nada é pior que botão nenhum, porque a pessoa
       acredita nele e para de reclamar.

    Sem preferência gravada, AVISA. O checkout é guest-first e a maioria dos
    pedidos não tem usuário: ninguém pediu silêncio, e deixar de avisar sobre
    um pedido pago é pior que uma mensagem a mais.
    """
    metadata = order.metadata if isinstance(order.metadata, dict) else {}
    if metadata.get('suppress_notifications'):
        return True

    perfil = getattr(getattr(order, 'customer', None), 'profile', None)
    preferencias = getattr(perfil, 'preferences', None) or {}
    return preferencias.get('notifications_whatsapp') is False


def _get_account_for_profile(profile):
    """Return the first active WhatsAppAccount linked to a CompanyProfile."""
    if profile is None:
        return None
    from apps.whatsapp.models import WhatsAppAccount
    return WhatsAppAccount.objects.filter(company_profile=profile).first()


#: Templates de lembrete em ordem de preferência: o nome específico da etapa
#: primeiro, o nome semeado em todas as lojas como fallback.
#:
#: Antes disso a busca era por um único nome por etapa — e nenhum deles existia
#: no banco. O seeder cria `pix_reminder`, `pix_expired` e `cart_abandoned`; as
#: tasks pediam `payment_reminder_1` e `cart_reminder_30`. Toda tentativa caía
#: em AutoMessage.DoesNotExist e virava um logger.warning, então nenhum cliente
#: recebeu lembrete de PIX ou de carrinho. `payment_expired` era pior: nem
#: constava em EventType, era um valor impossível de casar.
PIX_TEMPLATES = {
    'first': ('payment_reminder_1', 'pix_reminder'),
    'second': ('payment_reminder_2', 'pix_reminder'),
    'final': ('pix_expired',),
}

# O lembrete de sessão (carrinho do BOT) não tem AutoMessage no painel: o texto
# mora aqui, mas como TABELA, do mesmo jeito que os outros — três variações da
# mesma mensagem, não três blocos de if.
TEXTOS_DO_LEMBRETE_DE_SESSAO = {
    '5min': (
        "Oi, {nome}! 👋 Parece que você estava finalizando um pedido.\n\n"
        "Ainda quer continuar? Estou aqui pra ajudar! 😊"
    ),
    '20min': (
        "Oi, {nome}! 👋 Você deixou itens no carrinho.\n\n"
        "Quer continuar seu pedido? 😊"
    ),
    '2h': (
        "Ei, {nome}! 🥗 Seu carrinho ainda está te esperando.\n\n"
        "Posso te ajudar a finalizar o pedido?"
    ),
}

#: Quando a etapa 2h/24h não tem template próprio e cai no `cart_abandoned`
#: semeado, o cliente recebia o MESMO texto três vezes (09–10/nov). A primeira
#: etapa usa o texto da loja; as seguintes, estas variações.
TEXTOS_DO_LEMBRETE_DE_CARRINHO = {
    '2h': (
        "Oi, {nome}! 🛒 Seus itens ainda estão no carrinho.\n\n"
        "Total: *R$ {total}*. Quer finalizar?"
    ),
    '24h': (
        "Oi, {nome}! 🥗 Passando pra lembrar do seu carrinho de ontem "
        "(R$ {total}).\n\nSe quiser, é só tocar em *Finalizar Pedido*."
    ),
}

CART_TEMPLATES = {
    '30min': ('cart_reminder_30', 'cart_abandoned'),
    '2h': ('cart_reminder_2h', 'cart_abandoned'),
    '24h': ('cart_reminder_24h', 'cart_abandoned'),
}


def _resolve_template(profile, candidates):
    """Primeiro template ativo da lista de preferência, ou None se não houver."""
    from apps.automation.models import AutoMessage
    for event_type in candidates:
        template = AutoMessage.objects.filter(
            company=profile,
            event_type=event_type,
            is_active=True,
        ).first()
        if template is not None:
            return template
    return None


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_payment_reminder(self, order_id: str, reminder_type: str):
    """
    Envia lembrete de pagamento PIX

    Args:
        order_id: ID do pedido
        reminder_type: 'first' (30min), 'second' (2h), 'final' (24h)
    """
    from apps.stores.models.order import StoreOrder as Order
    from apps.automation.mensageiro import enviar_texto

    with envio_unico(f"pix_reminder:{order_id}:{reminder_type}", 3600) as envio:
        if envio is None:
            logger.info("Duplicate pix_reminder task for order %s type %s — skipped", order_id, reminder_type)
            return

        try:
            order = Order.objects.select_related('store').get(id=order_id)

            if order.payment_status not in ('pending', 'processing'):
                logger.info(f"Order {order_id} payment_status={order.payment_status}, skipping reminder")
                return

            profile = _get_store_profile(order.store)
            if not profile:
                logger.warning(f"No CompanyProfile for store {order.store_id}, skipping payment reminder")
                return

            candidates = PIX_TEMPLATES.get(reminder_type, PIX_TEMPLATES['first'])
            template = _resolve_template(profile, candidates)
            if template is None:
                logger.warning(
                    "Nenhum template ativo (%s) na loja %s — lembrete de PIX não enviado",
                    '/'.join(candidates), order.store_id,
                )
                return

            time_remaining = {'first': '30 minutos', 'second': '2 horas'}.get(reminder_type, 'expirado')

            message = template.render_message({
                'customer_name': order.customer_name,
                'order_number': order.order_number,
                'amount': order.total,
                'pix_code': order.pix_code or 'N/A',
                'time_remaining': time_remaining,
            })

            account = _get_account_for_profile(profile)
            if account:
                enviar_texto(account, order.customer_phone, message, evento='pix_reminder')
                envio.saiu()
                logger.info("Payment reminder sent to %s for order %s", mask_phone(order.customer_phone), order_id)

                if not order.metadata:
                    order.metadata = {}
                order.metadata[f'payment_reminder_{reminder_type}_sent'] = timezone.now().isoformat()
                order.save(update_fields=['metadata'])

        except Order.DoesNotExist:
            logger.error(f"Order {order_id} not found")
        except Exception as e:
            logger.error(f"Error sending payment reminder: {str(e)}")
            raise self.retry(exc=e)


@shared_task
def check_pending_payments():
    """
    Verifica pagamentos PIX pendentes e agenda lembretes (StoreOrder).
    Executado a cada 10 minutos.

    Exclui pedidos que já têm CustomerSession com PIX ativo — esses são
    cobertos pelo check_pending_pix_payments do apps.automation.tasks
    (evita lembrete duplicado em pedidos criados pelo WhatsApp bot).
    """
    from apps.stores.models.order import StoreOrder as Order
    from apps.automation.models import CustomerSession

    now = timezone.now()
    # IDs de orders já cobertos pela fila CustomerSession
    whatsapp_order_ids = set(
        CustomerSession.objects.filter(
            order__isnull=False,
            pix_code__gt='',
        ).values_list('order_id', flat=True)
    )
    base_qs = Order.objects.filter(
        payment_status='pending',
        payment_method='pix',
    ).exclude(id__in=whatsapp_order_ids)
    # Sacola da casa: um PIX paga 2-3 pedidos; lembrete por pedido seria a
    # mesma cobrança repetida para a cliente. Fica fora dos LEMBRETES, mas
    # vence em 24h como qualquer PIX (senão ficaria pendente para sempre).
    lembraveis = base_qs.exclude(metadata__has_key='casa')

    # Lembrete 1: criado há 30-35 min
    first_30 = list(
        lembraveis.filter(
            created_at__lte=now - timedelta(minutes=30),
            created_at__gt=now - timedelta(minutes=35),
        ).exclude(metadata__has_key='payment_reminder_first_sent')
        .values_list('id', flat=True)
    )
    for oid in first_30:
        send_payment_reminder.delay(str(oid), 'first')
    if first_30:
        logger.info("Scheduled first PIX reminders for %d orders", len(first_30))

    # Lembrete 2: criado há 2h-2h05
    second_2h = list(
        lembraveis.filter(
            created_at__lte=now - timedelta(hours=2),
            created_at__gt=now - timedelta(hours=2, minutes=5),
        ).exclude(metadata__has_key='payment_reminder_second_sent')
        .values_list('id', flat=True)
    )
    for oid in second_2h:
        send_payment_reminder.delay(str(oid), 'second')
    if second_2h:
        logger.info("Scheduled second PIX reminders for %d orders", len(second_2h))

    # Expirado: criado há mais de 24h — cancela sempre; notifica só uma vez.
    # Busca id + metadata juntos para checar o lembrete no loop sem query extra,
    # mas sem excluir da query: um crash entre o delay e o cancel_order deixaria
    # o pedido pendente para sempre se usássemos exclude aqui.
    expired = list(
        base_qs.filter(
            created_at__lte=now - timedelta(hours=24),
        ).values_list('id', 'metadata')
    )
    from apps.stores.services.order_service import OrderService
    for oid, meta in expired:
        if 'casa' not in (meta or {}) and not (meta or {}).get('payment_reminder_final_sent'):
            send_payment_reminder.delay(str(oid), 'final')
        # Pelo serviço, não por `.update()` cru: cancelar devolve estoque e cupom,
        # liquida o pagamento e dispara o aviso de cancelado (com trava). O
        # `.update()` pulava tudo isso e não gravava `cancelled_at`.
        pedido = Order.objects.select_related('store').filter(id=oid).first()
        if pedido is not None:
            OrderService().cancel_order(pedido, reason='PIX não pago em 24h')
    if expired:
        logger.info("Cancelled %d PIX-expired orders", len(expired))


@shared_task(bind=True, max_retries=2, default_retry_delay=30)
def send_cart_reminder(self, cart_id: str, reminder_type: str):
    """
    Envia lembrete de carrinho abandonado

    Args:
        cart_id: ID do carrinho
        reminder_type: '30min', '2h', '24h'
    """
    from apps.stores.models.cart import StoreCart as Cart
    from apps.automation.mensageiro import enviar_botoes

    with envio_unico(f"cart_reminder:{cart_id}:{reminder_type}", 3600) as envio:
        if envio is None:
            logger.info("Duplicate cart_reminder task for cart %s type %s — skipped", cart_id, reminder_type)
            return

        try:
            cart = Cart.objects.select_related('store').get(id=cart_id)
            cart_metadata = cart.metadata or {}
            customer_phone = (
                cart_metadata.get('customer_phone')
                or cart_metadata.get('phone_number')
                or getattr(cart.user, 'phone_number', '')
                or getattr(cart.user, 'phone', '')
            )
            customer_name = (
                cart_metadata.get('customer_name')
                or getattr(cart.user, 'name', '')
                or getattr(cart.user, 'first_name', '')
                # "Oi Cliente!" (09/11): sem nome, o tratamento é "você",
                # como nas campanhas.
                or 'você'
            )

            if not customer_phone:
                logger.info(f"Cart {cart_id} has no customer phone, skipping reminder")
                return

            if not cart.items.exists():
                logger.info(f"Cart {cart_id} is empty, skipping reminder")
                return

            from apps.stores.models.order import StoreOrder as Order
            recent_order = Order.objects.filter(
                customer_phone=customer_phone,
                created_at__gte=cart.updated_at
            ).first()

            if recent_order:
                logger.info("Customer already placed order, skipping cart reminder")
                return

            profile = _get_store_profile(cart.store)
            if not profile:
                logger.warning(f"No CompanyProfile for store {cart.store_id}, skipping cart reminder")
                return

            candidates = CART_TEMPLATES.get(reminder_type, CART_TEMPLATES['30min'])
            template = _resolve_template(profile, candidates)
            if template is None:
                logger.warning(
                    "Nenhum template ativo (%s) na loja %s — lembrete de carrinho não enviado",
                    '/'.join(candidates), cart.store_id,
                )
                return

            # `subtotal`, não `total`: nenhum dos dois modelos tem `total` — o
            # lembrete levantava AttributeError sempre que achava um telefone.
            items_summary = "\n".join([
                f"• {item.product.name} x{item.quantity} = R$ {item.subtotal}"
                for item in cart.items.all()[:5]
            ])

            if (
                template.event_type == 'cart_abandoned'
                and reminder_type in TEXTOS_DO_LEMBRETE_DE_CARRINHO
            ):
                message = TEXTOS_DO_LEMBRETE_DE_CARRINHO[reminder_type].format(
                    nome=customer_name, total=cart.subtotal,
                )
            else:
                message = template.render_message({
                    'customer_name': customer_name,
                    'cart_items': items_summary,
                    'cart_total': cart.subtotal,
                    'cart_item_count': cart.items.count(),
                })

            account = _get_account_for_profile(profile)
            if account:
                enviar_botoes(
                    account, customer_phone, message,
                    [
                        {'id': f'checkout_{cart.id}', 'title': '✅ Finalizar Pedido'},
                        {'id': f'view_cart_{cart.id}', 'title': '🛒 Ver Carrinho'},
                    ],
                    evento='cart_reminder',
                )
                envio.saiu()
                logger.info("Cart reminder sent to %s for cart %s", mask_phone(customer_phone), cart_id)

        except Cart.DoesNotExist:
            logger.error(f"Cart {cart_id} not found")
        except Exception as e:
            logger.error(f"Error sending cart reminder: {str(e)}")
            raise self.retry(exc=e)


@shared_task(name='apps.whatsapp.tasks.check_abandoned_store_carts')
def check_abandoned_carts():
    """
    Verifica carrinhos abandonados (StoreCart)
    Executado a cada 15 minutos
    """
    from apps.stores.models.cart import StoreCart as Cart

    now = timezone.now()

    # 30 minutos
    abandoned_30min = Cart.objects.filter(
        updated_at__lte=now - timedelta(minutes=30),
        updated_at__gt=now - timedelta(minutes=35),
        items__isnull=False,
    ).exclude(
        metadata__has_key='reminder_30min_sent'
    ).distinct()

    for cart in abandoned_30min:
        send_cart_reminder.delay(str(cart.id), '30min')
        if not cart.metadata:
            cart.metadata = {}
        cart.metadata['reminder_30min_sent'] = now.isoformat()
        cart.save(update_fields=['metadata'])

    # 2 horas
    abandoned_2h = Cart.objects.filter(
        updated_at__lte=now - timedelta(hours=2),
        updated_at__gt=now - timedelta(hours=2, minutes=5),
        items__isnull=False,
    ).exclude(
        metadata__has_key='reminder_2h_sent'
    ).distinct()

    for cart in abandoned_2h:
        send_cart_reminder.delay(str(cart.id), '2h')
        if not cart.metadata:
            cart.metadata = {}
        cart.metadata['reminder_2h_sent'] = now.isoformat()
        cart.save(update_fields=['metadata'])

    # 24 horas
    abandoned_24h = Cart.objects.filter(
        updated_at__lte=now - timedelta(hours=24),
        updated_at__gt=now - timedelta(hours=24, minutes=5),
        items__isnull=False,
    ).exclude(
        metadata__has_key='reminder_24h_sent'
    ).distinct()

    for cart in abandoned_24h:
        send_cart_reminder.delay(str(cart.id), '24h')
        if not cart.metadata:
            cart.metadata = {}
        cart.metadata['reminder_24h_sent'] = now.isoformat()
        cart.save(update_fields=['metadata'])

    logger.info(
        f"Checked abandoned carts: {abandoned_30min.count()} (30min), "
        f"{abandoned_2h.count()} (2h), {abandoned_24h.count()} (24h)"
    )


@shared_task(bind=True, max_retries=2)
def notify_order_status_change(self, order_id: str, new_status: str):
    """
    Notifica cliente sobre mudança de status do pedido

    Args:
        order_id: ID do pedido
        new_status: Novo status
    """
    from apps.stores.models.order import StoreOrder as Order
    from apps.automation.models import AutoMessage
    with envio_unico(f"order_notify:{order_id}:{new_status}", 3600, liberar_se_nada_saiu=True) as envio:
        if envio is None:
            logger.info("Skipping duplicate notification for order %s status %s", order_id, new_status)
            return

        try:
            order = Order.objects.select_related('store').get(id=order_id)

            if _notifications_suppressed(order):
                logger.info("Order %s has suppress_notifications — skipping status notification", order_id)
                return

            # Retirada não "sai para entrega": o KDS e o Kanban levam todo pedido
            # pronto para out_for_delivery, e quem ia buscar recebia "🛵 Saiu para
            # entrega" logo depois de "Pode vir buscar!" (3 de 44 retiradas, 05/10).
            if new_status == 'out_for_delivery' and order.delivery_method in ('pickup', 'digital'):
                logger.info("Order %s is pickup — skipping out_for_delivery notification", order_id)
                return

            # Pagar confirma o pedido: o aviso de pagamento (com itens e total)
            # já saiu no mesmo segundo. "Pedido confirmado" em seguida era o
            # mesmo fato dito duas vezes (Enna, 14/10).
            if new_status == 'confirmed' and order.paid_at and (
                timezone.now() - order.paid_at
            ).total_seconds() <= 120:
                logger.info("Order %s just paid — skipping duplicate confirmed notification", order_id)
                return

            status_to_event = {
                'received': 'order_received',
                'processing': 'order_processing',
                'confirmed': 'order_confirmed',
                'paid': 'order_paid',
                'preparing': 'order_preparing',
                'ready': 'order_ready',
                'shipped': 'order_shipped',
                'out_for_delivery': 'order_out_for_delivery',
                'delivered': 'order_delivered',
                'completed': 'order_completed',
                'cancelled': 'order_cancelled',
                'refunded': 'order_refunded',
            }

            event_type = status_to_event.get(new_status)
            if not event_type:
                logger.debug(f"No notification template mapped for status: {new_status}")
                return

            profile = _get_store_profile(order.store)
            if not profile:
                logger.warning(f"No CompanyProfile for store {order.store_id}, skipping status notification")
                return

            # Toggle geral do painel (CompanyProfileDetail): desligado → silêncio
            # para a loja inteira, template e fallback.
            if not profile.order_status_notification_enabled:
                logger.info(
                    "Store %s has order_status_notification_enabled=False — skipping status notification",
                    order.store_id,
                )
                return

            try:
                template = AutoMessage.objects.get(
                    company=profile,
                    event_type=event_type,
                    is_active=True
                )

                status_display = {
                    'received': '📬 Recebido',
                    'processing': '⏳ Em Processamento',
                    'confirmed': '✅ Confirmado',
                    'paid': '💰 Pagamento Confirmado',
                    'preparing': '👨‍🍳 Em preparo',
                    'ready': '✨ Pronto',
                    'shipped': '🚚 Enviado',
                    'out_for_delivery': '🛵 Saiu para entrega',
                    'delivered': '📦 Entregue',
                    'completed': '✨ Finalizado',
                    'cancelled': '❌ Cancelado',
                    'refunded': '💳 Reembolsado',
                }.get(new_status, new_status)

                # Retirada e entrega não podem receber a mesma frase. O texto padrão
                # de "pedido pronto" dizia "aguarde a chegada do entregador OU venha
                # buscar" — contradição que, numa entrega, chegou dois segundos
                # antes de "está a caminho" (CE-2608129257, 12/ago). As variáveis
                # (nome, tempo, endereço, retirada/entrega) moram em
                # `textos_de_aviso`; linha sem dado some em vez de sair com buraco.
                from apps.automation.textos_de_aviso import (
                    com_link_para_acompanhar, renderizar_aviso, variaveis_do_pedido,
                )
                from apps.automation.variaveis import variaveis_da_loja
                variaveis = {**variaveis_da_loja(profile), **variaveis_do_pedido(order)}
                variaveis['order_status'] = status_display
                message = renderizar_aviso(template.message_text, variaveis)
                # Saiu para entrega: link da página onde o cliente vê o entregador.
                message = com_link_para_acompanhar(message, order, new_status)

                account = _get_account_for_profile(profile)

                # O telefone vem do banco como "63999451408", SEM o código do país,
                # e era assim que ia para a API — que precisa do 55. Resultado: nunca
                # chegou uma notificação de status a ninguém (nem confirmado, nem em
                # preparo, nem entregue, nem cancelado), enquanto o log dizia
                # "sent". `send_text_message` NÃO normaliza; quem chama é que
                # precisa. O outro caminho de notificação já fazia isso.
                from apps.core.utils import telefone_para_envio_e164
                destino = telefone_para_envio_e164(order.customer_phone or '')

                if account and destino:
                    # Pelo CANAL, como o caminho de reserva: dentro da janela de
                    # 24 h sai este texto da loja; fora dela não sai nada (sem
                    # template — dono, 05/10). Modo humano NÃO cala status.
                    from apps.automation.mensageiro import enviar_texto
                    enviada = enviar_texto(
                        account,
                        destino,
                        message,
                        evento=event_type,
                        extra={
                            'source': 'order_status_notification',
                            'order_id': str(order_id),
                            'order_number': order.order_number,
                            'status': new_status,
                            'customer_name': order.customer_name or '',
                        },
                    )
                    if enviada is None:
                        logger.info(
                            "Status notification for order %s (%s) não saiu: fora da janela de 24 h",
                            order_id, new_status,
                        )
                        return
                    envio.saiu()
                    # O log só afirma o que aconteceu. Antes ele vinha solto depois
                    # da chamada e dizia "sent" mesmo quando nada saía — mandou
                    # procurar o problema no lugar errado por semanas.
                    logger.info(f"Status notification sent for order {order_id}: {new_status}")
                elif not destino:
                    logger.warning(
                        f"Status notification NOT sent for order {order_id}: "
                        f"telefone inválido ({order.customer_phone!r})"
                    )
                else:
                    logger.warning(
                        f"Status notification NOT sent for order {order_id}: "
                        f"loja sem conta de WhatsApp"
                    )

            except AutoMessage.DoesNotExist:
                # No AutoMessage template configured — fall back to the model's built-in
                # notification (hardcoded defaults + optional store.metadata overrides).
                # This preserves backward compatibility for stores that haven't set up templates.
                logger.debug(f"No active template for event '{event_type}' on store {order.store_id}, using direct fallback")
                order._trigger_status_whatsapp_notification(new_status)
                envio.saiu()

        except Order.DoesNotExist:
            logger.error(f"Order {order_id} not found")
        except Exception as e:
            logger.error(f"Error notifying status change: {str(e)}")
            raise self.retry(exc=e)


@shared_task
def request_feedback(order_id: str):
    """
    Solicita avaliação após entrega
    Executado 30 minutos após pedido ser marcado como entregue
    """
    from apps.core.utils import telefone_para_envio_e164
    from apps.stores.models.order import StoreOrder as Order
    from apps.whatsapp.services import MessageService
    from apps.automation.models import AutoMessage

    try:
        order = Order.objects.select_related('store').get(id=order_id)

        if order.status != 'delivered':
            logger.info(f"Order {order_id} not delivered, skipping feedback request")
            return

        # "Silenciar notificações" cala os STATUS do pedido, não o convite de
        # avaliação (decisão do dono, 21/09): um é aviso de andamento, o outro
        # é o pedido de opinião depois que acabou.

        profile = _get_store_profile(order.store)
        if not profile:
            logger.warning(f"No CompanyProfile for store {order.store_id}, skipping feedback request")
            return

        try:
            template = AutoMessage.objects.get(
                company=profile,
                event_type='feedback_request',
                is_active=True
            )

            message = template.render_message({
                'customer_name': order.customer_name,
                'order_number': order.order_number,
            })

            account = _get_account_for_profile(profile)
            if not account:
                logger.warning("No WhatsApp account for store %s, skipping feedback request", order.store_id)
                return

            # MessageService e não WhatsAppAPIService: a camada de API só fala
            # HTTP com a Meta. Quem cria o registro Message, vincula à conversa
            # e marca falha é o MessageService. Enviando pela camada crua, o
            # convite sumia do inbox — o dono via a mensagem de "entregue" às
            # 12:42 e nada depois, concluindo (com razão) que não foi enviado.
            #
            # telefone_para_envio_e164: o pedido grava o telefone como o cliente
            # digitou ('63992618115'). Todo o resto do envio normaliza para
            # E.164 antes de chamar a Meta; só este caminho mandava cru.
            phone = telefone_para_envio_e164(order.customer_phone or '')
            if not phone:
                logger.warning("Order %s has no usable phone for feedback request", order_id)
                return

            # Pelo canal, como toda automática: é ele que aplica o modo
            # humano (atendente na conversa cala o envio) e grava do mesmo
            # jeito que as outras.
            from apps.automation.mensageiro import enviar_botoes

            enviar_botoes(
                account,
                phone,
                message,
                [
                    {'id': f'rating_5_{order.id}', 'title': '⭐⭐⭐⭐⭐'},
                    {'id': f'rating_3_{order.id}', 'title': '⭐⭐⭐'},
                    {'id': f'rating_1_{order.id}', 'title': '⭐'},
                ],
                evento='feedback_request',
                extra={
                    'source': 'feedback_request',
                    'order_id': str(order.id),
                    'order_number': order.order_number,
                },
            )
            logger.info(f"Feedback request sent for order {order_id}")

        except AutoMessage.DoesNotExist:
            logger.debug(f"No feedback_request template for store {order.store_id}")

    except Order.DoesNotExist:
        logger.error(f"Order {order_id} not found")
    except Exception as e:
        logger.error(f"Error requesting feedback: {str(e)}")


@shared_task
def schedule_feedback_request(order_id: str):
    """Agenda o convite de avaliação para 30 min depois.

    `apply_async` da própria task, e não `current_app.send_task`: send_task NÃO
    respeita `task_always_eager` e fala com o broker de verdade. Isto nasce de um
    signal em post_save de StoreOrder, dentro de `transaction.on_commit` — um
    soluço do Redis levantava no meio do commit e derrubava a atualização de
    status do pedido.

    Agendar avaliação é acessório; a venda é o principal. Falhou, registra e
    segue — mesma regra do `acquire_lock`.
    """
    try:
        request_feedback.apply_async(args=[order_id], countdown=30 * 60)
    except Exception as exc:
        logger.warning(
            "Não consegui agendar o convite de avaliação do pedido %s: %s",
            order_id, exc,
        )
        return

    logger.info(f"Scheduled feedback request for order {order_id} in 30 minutes")


@shared_task(bind=True, max_retries=2)
def send_session_cart_reminder(self, session_id: str, reminder_type: str):
    """
    Envia lembrete de carrinho abandonado para CustomerSessions criadas pelo bot WhatsApp.
    Diferente de send_cart_reminder que usa StoreCart do site.
    """
    from apps.automation.models import CustomerSession
    from apps.automation.mensageiro import enviar_botoes

    with envio_unico(f"session_reminder:{session_id}:{reminder_type}", 3600) as envio:
        if envio is None:
            logger.info("Duplicate session_reminder for session %s type %s — skipped", session_id, reminder_type)
            return

        try:
            session = CustomerSession.objects.select_related('company').get(id=session_id)

            if session.status not in ('active', 'cart_created', 'checkout'):
                logger.info("Session %s status=%s — skipping reminder", session_id, session.status)
                return

            notification_key = f'session_cart_reminder_{reminder_type}'
            if session.was_notification_sent(notification_key):
                return

            phone_number = session.phone_number
            if not phone_number:
                return

            account = _get_account_for_profile(session.company)
            if not account:
                logger.warning("No WhatsApp account for company %s", session.company_id)
                return

            from apps.core.utils import primeiro_nome
            first_name = primeiro_nome(session.customer_name, 'você')

            body = TEXTOS_DO_LEMBRETE_DE_SESSAO.get(
                reminder_type, TEXTOS_DO_LEMBRETE_DE_SESSAO['2h'],
            ).format(nome=first_name)
            # O lembrete das 2 h cita a promoção de hoje (recuperador, 28/09).
            # Falha aqui não pode derrubar o lembrete.
            if reminder_type == '2h':
                try:
                    from apps.automation.mensageiro.recuperador import config as _cfg_rec, linha_da_oferta
                    loja = getattr(session.company, 'store', None)
                    if loja is not None and _cfg_rec(loja)['carrinho'].get('incluir_oferta', True):
                        body += linha_da_oferta(loja)
                except Exception:
                    logger.exception('lembrete 2h: não consegui montar a linha da oferta')

            enviar_botoes(
                account, phone_number, body,
                [
                    {'id': 'continue_checkout', 'title': '✅ Continuar Pedido'},
                    {'id': 'view_menu', 'title': '📋 Ver Cardápio'},
                ],
                evento='session_cart_reminder',
            )
            envio.saiu()
            session.add_notification(notification_key)
            logger.info("Session cart reminder (%s) sent to %s", reminder_type, mask_phone(phone_number))

        except CustomerSession.DoesNotExist:
            logger.error("CustomerSession %s not found", session_id)
        except Exception as exc:
            logger.error("Error sending session cart reminder: %s", exc)
            raise self.retry(exc=exc)


@shared_task(name='apps.whatsapp.tasks.check_abandoned_whatsapp_sessions')
def check_abandoned_whatsapp_sessions():
    """
    Verifica CustomerSessions WhatsApp com carrinho/checkout abandonado.
    Executado a cada 5 minutos via Celery Beat.

    Buckets:
    - checkout 5min  → exit intent urgente (estava na hora de pagar)
    - cart   20min  → primeiro lembrete de carrinho
    - any     2h    → segundo lembrete
    """
    from apps.automation.models import CustomerSession

    now = timezone.now()

    # 5 minutos idle em checkout → exit intent (maior urgência)
    exit_intent = CustomerSession.objects.filter(
        status='checkout',
        last_activity_at__lte=now - timedelta(minutes=5),
        last_activity_at__gt=now - timedelta(minutes=10),
        cart_items_count__gt=0,
    ).exclude(
        notifications_sent__contains=[{'type': 'session_cart_reminder_5min'}]
    )

    count_5 = 0
    for session in exit_intent:
        send_session_cart_reminder.delay(str(session.id), '5min')
        count_5 += 1

    # 20 minutos idle → primeiro lembrete de carrinho
    idle_20min = CustomerSession.objects.filter(
        status__in=['active', 'cart_created', 'checkout'],
        last_activity_at__lte=now - timedelta(minutes=20),
        last_activity_at__gt=now - timedelta(minutes=25),
        cart_items_count__gt=0,
    ).exclude(
        notifications_sent__contains=[{'type': 'session_cart_reminder_20min'}]
    )

    count_20 = 0
    for session in idle_20min:
        send_session_cart_reminder.delay(str(session.id), '20min')
        count_20 += 1

    # 2 horas idle → segundo lembrete
    idle_2h = CustomerSession.objects.filter(
        status__in=['active', 'cart_created', 'checkout'],
        last_activity_at__lte=now - timedelta(hours=2),
        last_activity_at__gt=now - timedelta(hours=2, minutes=5),
        cart_items_count__gt=0,
    ).exclude(
        notifications_sent__contains=[{'type': 'session_cart_reminder_2h'}]
    )

    count_2h = 0
    for session in idle_2h:
        send_session_cart_reminder.delay(str(session.id), '2h')
        count_2h += 1

    logger.info(
        "Checked abandoned WhatsApp sessions: %d (5min checkout), %d (20min), %d (2h)",
        count_5, count_20, count_2h,
    )


def _reengagement_content(store, profile):
    """Corpo e botões do re-engajamento por loja.

    O texto cita um produto real da loja (destaque primeiro) em vez do
    antigo "que tal uma salada" fixo; o segundo botão vem de
    settings['bot_cta'] (mesmo CTA custom usado nos handlers do bot).
    """
    from django.db.models import Sum
    from django.db.models.functions import Coalesce

    from apps.stores.models import StoreProduct

    product_name = (
        StoreProduct.objects
        .filter(store=store, is_active=True, status='active')
        .annotate(sales=Coalesce(Sum('storeorderitem__quantity'), 0))
        .order_by('-featured', '-sales', 'sort_order', '-created_at')
        .values_list('name', flat=True)
        .first()
    )
    if product_name:
        body = (
            f"Sentimos sua falta aqui na {store.name}! 😊\n\n"
            f"Que tal pedir {product_name} hoje? "
            f"Temos novidades no cardápio esperando por você."
        )
    else:
        body = (
            f"Sentimos sua falta aqui na {store.name}! 😊\n\n"
            f"Temos novidades no cardápio esperando por você."
        )

    buttons = [{'id': 'view_menu', 'title': '📋 Ver Cardápio'}]
    settings_data = getattr(profile, 'settings', None) or {}
    cta = settings_data.get('bot_cta') or {}
    if cta.get('id') and cta.get('title'):
        buttons.append({'id': str(cta['id']), 'title': str(cta['title'])[:20]})
    return body, buttons


@shared_task(bind=True, max_retries=2)
def send_reengagement_message(self, phone_number: str, store_id: str):
    """
    Envia mensagem de re-engajamento para clientes inativos (10-30 dias sem pedido).
    """
    from apps.stores.models import Store
    from apps.automation import mensageiro
    from apps.automation.mensageiro import enviar_botoes

    with envio_unico(f"reengagement:{store_id}:{phone_number}", 86400) as envio:
        if envio is None:
            logger.info("Duplicate reengagement for %s — skipped", mask_phone(phone_number))
            return

        try:
            store = Store.objects.get(id=store_id)
            profile = _get_store_profile(store)
            if not profile:
                return
            account = _get_account_for_profile(profile)
            if not account:
                return

            # Reengajamento é promoção: quem apertou "Parar promoções" não recebe.
            # Só as campanhas consultavam a lista de saída (regra do dono, 19/09:
            # nenhuma mensagem de marketing para quem marcou que não quer).
            from apps.campaigns.services.contatos import chave_do_telefone
            from apps.campaigns.services.optout import chaves_bloqueadas
            if chave_do_telefone(phone_number) in chaves_bloqueadas(account):
                logger.info("Re-engagement skipped (opt-out) for %s", mask_phone(phone_number))
                return

            # Texto livre só entra na janela de 24 h. O público do reengajamento
            # — inativo há 10 a 30 dias — está quase sempre fora dela: em 21/09,
            # 72 de 74 envios falharam com 131047, e cada falha ainda pedia retry.
            # Gastar envio com quem não pode receber suja o painel e a taxa de
            # erro. Alcançar essas pessoas exige modelo aprovado (decisão do dono).
            if not mensageiro.janela.aberta(account, phone_number):
                logger.info(
                    "Re-engagement skipped (fora da janela de 24h) for %s",
                    mask_phone(phone_number),
                )
                return

            body_text, buttons = _reengagement_content(store, profile)
            enviar_botoes(account, phone_number, body_text, buttons, evento='reengagement')
            envio.saiu()
            logger.info("Re-engagement sent to %s for store %s", mask_phone(phone_number), store_id)

        except Store.DoesNotExist:
            logger.error("Store %s not found for re-engagement", store_id)
        except Exception as exc:
            # 131047 não é falha passageira: repetir dá exatamente o mesmo erro.
            if mensageiro.janela.e_janela_fechada(exc):
                logger.info(
                    "Re-engagement recusado pela janela de 24h para %s", mask_phone(phone_number),
                )
                return
            logger.error("Error sending re-engagement: %s", exc)
            raise self.retry(exc=exc)


@shared_task(name='apps.whatsapp.tasks.check_inactive_customers')
def check_inactive_customers():
    """
    Identifica clientes com pedido entre 10 e 30 dias atrás (sem pedido nos últimos 10 dias)
    e dispara re-engajamento. Executado diariamente às 11h.
    """
    from apps.stores.models import StoreOrder

    now = timezone.now()
    window_start = now - timedelta(days=30)
    window_end = now - timedelta(days=10)

    # Clientes que tiveram pedido confirmado há 10-30 dias
    recent_orders = (
        StoreOrder.objects
        .filter(
            created_at__gte=window_start,
            created_at__lte=window_end,
            status__in=['delivered', 'completed', 'paid', 'confirmed'],
        )
        .values('customer_phone', 'store_id')
        .distinct()
    )

    # Filtra quem voltou a pedir nos últimos 10 dias (não precisa de re-engajamento)
    active_phones = set(
        StoreOrder.objects
        .filter(created_at__gte=window_end)
        .values_list('customer_phone', flat=True)
        .distinct()
    )

    count = 0
    seen = set()
    for row in recent_orders:
        phone = row['customer_phone']
        store_id = str(row['store_id'])
        key = (phone, store_id)
        if not phone or key in seen or phone in active_phones:
            continue
        seen.add(key)
        send_reengagement_message.delay(phone, store_id)
        count += 1

    logger.info("Re-engagement: %d customers targeted", count)
