"""
Celery tasks for the stores app.
"""
import logging
from decimal import Decimal

import requests
from celery import shared_task
from django.core.cache import cache
from django.conf import settings
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)


@shared_task(name='stores.ajustar_mensalidades_do_cartao')
def ajustar_mensalidades_do_cartao():
    """Diária: cartão com a adesão diluída volta à mensalidade cheia depois da
    10ª parcela (subscription_service.ajustar_mensalidade_do_cartao)."""
    from apps.stores import billing
    from apps.stores.models import StoreSubscription
    from apps.stores.services import subscription_service

    vivas = (StoreSubscription.objects
             .filter(status__in=['active', 'trialing', 'past_due'],
                     adesao_parcelas_pagas__lt=billing.PARCELAS_DA_ADESAO)
             .exclude(mp_preapproval_id='')
             .select_related('store')
             .order_by('created_at'))
    ajustadas = 0
    for sub in vivas:
        try:
            if subscription_service.ajustar_mensalidade_do_cartao(sub).get('ajustado'):
                ajustadas += 1
        except Exception:  # uma loja com erro não pode parar as outras
            logger.exception('Falha ao ajustar a mensalidade do cartão (assinatura %s)', sub.pk)
    return {'ajustadas': ajustadas}


@shared_task(name='stores.enforce_subscription_lifecycle')
def enforce_subscription_lifecycle():
    """
    Varredura diária: aplica trial→carência→rebaixamento p/ Grátis e
    past_due→dunning→rebaixamento p/ Grátis (não suspende mais por
    inadimplência; a loja continua vendendo, perde recursos pagos).
    Loja isenta é ignorada (decide_transition retorna 'none').

    Gate: BILLING_ENFORCEMENT_ENABLED (default OFF) — mantém o deploy no-op até go-live.
    """
    if not getattr(settings, 'BILLING_ENFORCEMENT_ENABLED', False):
        return {'scanned': 0, 'suspended': 0, 'grace_started': 0, 'downgraded_free': 0, 'skipped': 'enforcement_disabled'}

    from apps.stores.models import StoreSubscription
    from apps.stores.services.subscription_lifecycle import decide_transition

    now = timezone.now()
    grace_days = getattr(settings, 'BILLING_GRACE_DAYS', 3)
    dunning_days = getattr(settings, 'BILLING_DUNNING_DAYS', 3)
    counts = {'scanned': 0, 'suspended': 0, 'grace_started': 0, 'downgraded_free': 0}

    with transaction.atomic():
        qs = (StoreSubscription.objects
              .exclude(status__in=['suspended', 'canceled'])
              .select_related('store')
              .select_for_update(skip_locked=True))
        for sub in qs:
            counts['scanned'] += 1
            store = sub.store
            t = decide_transition(
                status=sub.status,
                trial_ends_at=store.trial_ends_at,
                grace_until=sub.grace_until,
                dunning_since=sub.dunning_since,
                now=now,
                grace_days=grace_days,
                dunning_days=dunning_days,
                billing_exempt=store.billing_exempt,
            )
            if t.action == 'start_grace':
                if sub.status == 'past_due':
                    sub.dunning_since = now
                    sub.save(update_fields=['dunning_since'])
                else:
                    sub.grace_until = t.set_grace_until
                    sub.save(update_fields=['grace_until'])
                counts['grace_started'] += 1
            elif t.action == 'downgrade_free':
                sub.status = StoreSubscription.Status.CANCELED
                was_paid_plan = store.plan != 'free'
                sub.downgraded_for_nonpayment = was_paid_plan  # veio de plano pago não pago
                sub.save(update_fields=['status', 'downgraded_for_nonpayment'])
                if was_paid_plan:
                    store.plan = 'free'
                    store.save(update_fields=['plan'])
                counts['downgraded_free'] += 1
            elif t.action == 'suspend':
                sub.status = StoreSubscription.Status.SUSPENDED
                sub.save(update_fields=['status'])
                counts['suspended'] += 1

            if getattr(settings, 'BILLING_PIX_ENABLED', False) and not store.billing_exempt:
                from apps.stores.services import pix_billing_service
                due = sub.current_period_end or store.trial_ends_at
                if due and (due - now).days <= 3 and sub.status in (
                    StoreSubscription.Status.TRIALING, StoreSubscription.Status.ACTIVE,
                    StoreSubscription.Status.PAST_DUE,
                ):
                    try:
                        fatura = pix_billing_service.generate_invoice(sub, now=now)
                    except Exception:
                        fatura = None
                        logger.exception('Falha ao gerar fatura PIX p/ %s', store.slug)
                    # A fatura só existia na tela de Plano: o dono agora recebe
                    # por e-mail 3 dias antes, na véspera e no dia (03/10).
                    try:
                        from apps.stores.services import aviso_de_fatura
                        aviso_de_fatura.avisar(fatura, vencimento=due, agora=now)
                    except Exception:
                        logger.exception('Falha ao avisar fatura p/ %s', store.slug)
    return counts


def texto_do_aviso_de_pedido(order) -> tuple[str, str, str]:
    """(título, mensagem, url) do push de pedido novo.

    Venda de saldo da carteira nasce como StoreOrder (source='carteira') para
    entrar no faturamento, mas não é comida: não aparece no quadro nem imprime.
    Em 26/09 o push dizia "Novo pedido #CE-… — R$ 139,00", o dono abriu o
    quadro, não achou nada e concluiu que o pedido tinha sumido.
    """
    nome = order.customer_name or 'Cliente'
    if getattr(order, 'source', '') == 'plano':
        item = order.items.first()
        descricao = item.product_name if item else 'Plano de saladas'
        meta = order.metadata or {}
        if meta.get('maquininha') and order.payment_status != 'paid':
            bandeira = 'cartão' if meta.get('bandeira') == 'cartao' else meta.get('bandeira', '')
            return (
                f"🥗 Plano na maquininha — {nome}",
                f"{nome} quer assinar: {descricao} (R$ {order.total:.2f}). "
                f"Levar a maquininha · {bandeira}. Confirme o pagamento em Assinantes.",
                '/assinantes',
            )
        return (
            f"🥗 Plano vendido — {nome}",
            f"{nome} assinou: {descricao} (R$ {order.total:.2f}). "
            "Não é pedido: nada para preparar agora.",
            '/loyalty',
        )
    if getattr(order, 'source', '') == 'carteira':
        credito = (order.metadata or {}).get('credito_concedido') or order.total
        return (
            f"💳 Crédito comprado — {nome}",
            f"{nome} comprou R$ {float(credito):.2f} de saldo na carteira (pagou R$ {order.total:.2f}). "
            "Não é pedido: nada para preparar.",
            '/loyalty',
        )
    return (f"Novo pedido #{order.order_number}", f"{nome} — R$ {order.total:.2f}", f'/orders/{order.id}')


@shared_task(bind=True, max_retries=3, default_retry_delay=30)
def notify_new_order_push(self, order_id: str):
    """
    Send a Web Push notification to all active push subscriptions
    of the store owner and staff when a new order is placed.
    """
    try:
        from apps.stores.models import StoreOrder
        from apps.notifications.models import Notification, PushSubscription
        from apps.notifications.services import NotificationService

        try:
            order = StoreOrder.objects.select_related('store__owner').get(id=order_id)
        except StoreOrder.DoesNotExist:
            logger.warning(f"notify_new_order_push: order {order_id} not found")
            return

        store = order.store

        # Plano no cartão/vale online: a venda nasce pendente e pode ser recusada.
        # O aviso sai quando o plano ativa (PlanoDeSaladas.ativar_pela_venda).
        meta = order.metadata or {}
        if meta.get('pago_pela_venda') and not meta.get('maquininha') and not meta.get('aviso_liberado'):
            return

        # Collect all users that should receive the notification
        recipients = set()
        if store.owner:
            recipients.add(store.owner)
        for staff_user in store.staff.all():
            recipients.add(staff_user)

        if not recipients:
            return

        service = NotificationService()
        title, message, url = texto_do_aviso_de_pedido(order)
        data = {
            'order_id': str(order.id),
            'order_number': order.order_number,
            'store_id': str(store.id),
            'url': url,
        }

        for user in recipients:
            notification = service.create_notification(
                title=title,
                message=message,
                notification_type=Notification.NotificationType.ORDER,
                priority=Notification.Priority.HIGH,
                user=user,
                data=data,
                related_object_type='order',
                related_object_id=str(order.id),
                send_push=True,
                send_realtime=True,
            )

        logger.info(f"New-order push sent for order {order.order_number} to {len(recipients)} user(s)")

    except Exception as exc:
        logger.error(f"notify_new_order_push failed: {exc}")
        raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def dispatch_order_to_toca_delivery(self, order_id: str):
    """
    Create a corrida in Toca Delivery for a confirmed delivery order.

    Called automatically when StoreOrder.status becomes 'confirmed'
    and the store has Toca Delivery configured.
    """
    from apps.stores.models import StoreOrder
    from apps.stores.services.delivery_provider import get_delivery_provider, TocaDeliveryProvider
    from apps.stores.services.delivery_provider.base import DeliveryProviderError

    try:
        order = StoreOrder.objects.select_related('store').get(id=order_id)
    except StoreOrder.DoesNotExist:
        logger.warning('dispatch_order_to_toca_delivery: order %s not found', order_id)
        return

    if order.delivery_method != 'delivery':
        logger.info('dispatch_order_to_toca_delivery: order %s is pickup, skipping', order_id)
        return

    if order.external_delivery_id:
        logger.info('dispatch_order_to_toca_delivery: order %s already dispatched (%s)', order_id, order.external_delivery_id)
        return

    store = order.store
    provider = get_delivery_provider(store)

    if not isinstance(provider, TocaDeliveryProvider):
        return

    # Uma corrida por pedido. `acks_late` + retry + duas confirmações seguidas
    # podem rodar esta tarefa em paralelo, e a checagem de
    # `external_delivery_id` acima não enxerga a corrida que outra execução
    # ainda está criando — o entregador era chamado (e cobrado) duas vezes.
    from django.core.cache import cache
    trava = f'toca_dispatch:{order_id}'
    if not cache.add(trava, 1, timeout=600):
        logger.info('dispatch_order_to_toca_delivery: order %s already being dispatched, skipping', order_id)
        return

    try:
        result = provider.create(store, order)
        StoreOrder.objects.filter(id=order_id).update(
            external_delivery_provider='toca',
            external_delivery_id=result.external_id,
            external_delivery_code=result.external_code,
            external_delivery_status=result.external_status,
            external_delivery_url=result.tracking_url or '',
        )
        logger.info(
            'dispatch_order_to_toca_delivery: order %s dispatched as corrida %s (%s)',
            order.order_number, result.external_code, result.external_id,
        )
    except DeliveryProviderError as exc:
        logger.error('dispatch_order_to_toca_delivery: failed for order %s: %s', order_id, exc)
        # A corrida não foi criada: libera para o retry tentar de novo.
        cache.delete(trava)
        raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=2, default_retry_delay=30)
def update_customer_stats_on_payment(self, order_id: str):
    """Update StoreCustomer stats after an order is confirmed as paid."""
    try:
        from apps.stores.models import StoreOrder, StoreCustomer
        from apps.core.services.customer_identity import CustomerIdentityService
        from django.db.models import Q

        try:
            order = StoreOrder.objects.values(
                'id', 'store_id', 'customer_phone', 'customer_id'
            ).get(id=order_id)
        except StoreOrder.DoesNotExist:
            return

        phones = set(CustomerIdentityService.phone_candidates(order['customer_phone']))
        qs = StoreCustomer.objects.filter(store_id=order['store_id'])
        if order['customer_id']:
            qs = qs.filter(
                Q(user_id=order['customer_id']) | Q(phone__in=phones) | Q(whatsapp__in=phones)
            )
        elif phones:
            qs = qs.filter(Q(phone__in=phones) | Q(whatsapp__in=phones))
        else:
            return

        for customer in qs.distinct().only('id'):
            try:
                StoreCustomer.objects.get(id=customer.id).update_stats()
            except Exception:
                logger.warning('update_customer_stats_on_payment: update_stats failed for customer %s', customer.id)
    except Exception as exc:
        logger.error('update_customer_stats_on_payment: %s', exc)
        raise self.retry(exc=exc)


@shared_task
def sync_toca_delivery_statuses():
    """
    Periodic task (Celery Beat, every 60s) that polls Toca Delivery for status
    updates on all active external deliveries and applies order status transitions.

    Only runs when TOCA_DELIVERY_ENABLED=True.
    """
    from django.conf import settings
    from apps.stores.models import StoreOrder
    from apps.stores.services.delivery_provider import TocaDeliveryProvider

    if not getattr(settings, 'TOCA_DELIVERY_ENABLED', False):
        return

    active = StoreOrder.objects.filter(
        external_delivery_provider='toca',
        external_delivery_id__gt='',
    ).exclude(
        external_delivery_status__in=['entregue', 'cancelada'],
    ).exclude(
        status__in=['delivered', 'cancelled', 'completed'],
    ).values('id', 'external_delivery_id', 'external_delivery_status', 'status')

    if not active:
        return

    provider = TocaDeliveryProvider()
    updated = 0

    for row in active:
        external_id = row['external_delivery_id']
        try:
            new_ext_status = provider.get_status(external_id)
            if not new_ext_status or new_ext_status == row['external_delivery_status']:
                continue

            order_status = provider.map_status_to_order(new_ext_status)
            update_fields = {'external_delivery_status': new_ext_status}

            if order_status and order_status != row['status']:
                update_fields['status'] = order_status

                if order_status == 'out_for_delivery':
                    from django.utils import timezone
                    update_fields['out_for_delivery_at'] = timezone.now()
                elif order_status == 'delivered':
                    from django.utils import timezone
                    update_fields['delivered_at'] = timezone.now()

            StoreOrder.objects.filter(id=row['id']).update(**update_fields)
            updated += 1
        except Exception as exc:
            logger.warning('sync_toca_delivery_statuses: error for corrida %s: %s', external_id, exc)

    if updated:
        logger.info('sync_toca_delivery_statuses: updated %d orders', updated)


@shared_task(name='apps.stores.tasks.cleanup_abandoned_carts')
def cleanup_abandoned_carts():
    from django.core.management import call_command
    from io import StringIO
    out = StringIO()
    call_command('cleanup_carts', stdout=out)
    result = out.getvalue()
    logger.info('cleanup_abandoned_carts: %s', result.strip())
    return result


@shared_task(name='apps.stores.tasks.daily_database_backup')
def daily_database_backup():
    """
    Daily backup task (Celery Beat, every 24h at 02:00 AM).

    Creates a compressed PostgreSQL dump and validates database integrity.
    Keeps backups for the last 30 days.
    """
    import subprocess
    from pathlib import Path
    from django.conf import settings
    from django.core.management import call_command
    from io import StringIO

    try:
        # Run healthcheck with backup flag
        out = StringIO()
        call_command('db_healthcheck', '--backup', stdout=out)
        result = out.getvalue()
        logger.info('daily_database_backup: completed successfully\n%s', result)
        return 'success'
    except Exception as exc:
        logger.error('daily_database_backup: failed: %s', exc)
        raise


@shared_task(name='apps.stores.tasks.database_integrity_check')
def database_integrity_check():
    """
    Periodic task (Celery Beat, every 6h) that validates database integrity.

    Checks if all required stores exist and have minimum required data.
    Auto-seeds if any store is missing.
    """
    from django.core.management import call_command
    from io import StringIO

    try:
        out = StringIO()
        call_command('db_healthcheck', '--auto-seed', stdout=out)
        result = out.getvalue()
        logger.info('database_integrity_check: %s', result)
        return 'ok'
    except Exception as exc:
        logger.error('database_integrity_check: failed: %s', exc)
        # Don't retry on failure, just log it
        return f'failed: {exc}'


@shared_task(bind=True, max_retries=3, default_retry_delay=30)
def send_meta_purchase_event(self, order_id: str, tracking_data: dict = None):
    """Envia o evento Meta CAPI Purchase fora do request (não bloqueia o checkout).

    Os dados derivados do request (client_ip, user_agent, event_source_url, fbc/fbp)
    são pré-extraídos em tracking_data pelo caller, já que request não é serializável.
    """
    try:
        from apps.stores.models import StoreOrder
        from apps.stores.services.meta_pixel_service import send_purchase_event

        try:
            order = StoreOrder.objects.select_related('store').get(id=order_id)
        except StoreOrder.DoesNotExist:
            logger.warning('send_meta_purchase_event: order %s not found', order_id)
            return

        send_purchase_event(order, request=None, tracking_data=tracking_data or {})
    except Exception as exc:
        logger.warning('send_meta_purchase_event failed for %s: %s', order_id, exc)
        raise self.retry(exc=exc)


def _pagamento_no_mp(sdk, cobranca):
    """O pagamento real desta cobrança no Mercado Pago. {} quando não há.

    O PIX guarda o id NUMÉRICO do pagamento e resolve num GET direto. Link de
    pagamento e redirect de cartão guardam o id da PREFERENCE
    (`235180147-23105bd9-…`), porque o pagamento só nasce quando o cliente paga
    — e `GET /v1/payments/235180147-…` responde 404. Aí o caminho é procurar
    pelo `external_reference`, que é único por cobrança.

    Sem isto o poller desistia justamente das cobranças que mais precisam dele:
    as que o webhook não conseguiu casar.
    """
    identificador = str(cobranca.external_id or '')

    if identificador.isdigit():
        resposta = sdk.payment().get(identificador)
        if (resposta or {}).get('status') != 200:
            return {}
        return (resposta or {}).get('response') or {}

    referencia = str(cobranca.external_reference or '')
    if not referencia:
        return {}
    resposta = sdk.payment().search({'external_reference': referencia})
    if (resposta or {}).get('status') != 200:
        return {}
    encontrados = ((resposta or {}).get('response') or {}).get('results') or []
    if not encontrados:
        return {}
    # Aprovado ganha: a mesma referência pode ter tentativa recusada antes da
    # que deu certo, e marcar o pedido pela primeira derrubaria uma venda boa.
    for pagamento in encontrados:
        if (pagamento or {}).get('status') == 'approved':
            return pagamento
    return encontrados[0] or {}


@shared_task(name='apps.stores.tasks.reconcile_pending_pix_payments')
def reconcile_pending_pix_payments():
    """Reconciliação ativa de pagamentos pendentes com o Mercado Pago.

    O webhook é o caminho rápido, mas pode se perder (502 durante restart,
    queda de rede). Este poller consulta o MP para StorePayments pendentes
    da última hora e dispara o MESMO fluxo do webhook, com a MESMA chave de
    idempotência (mp_webhook:{id}:{status}) — nunca processa em dobro.
    """
    import mercadopago
    from datetime import timedelta
    from django.core.cache import cache

    from apps.stores.api.webhooks import MercadoPagoWebhookView
    from apps.stores.models import StoreOrder, StorePayment
    from apps.stores.services import checkout_service, mp_orders
    from apps.stores.services.realtime_service import broadcast_order_event

    # A janela NÃO pode ser igual ao TTL da chave de idempotência (3600s), senão
    # este poller nunca alcança um pagamento que o webhook perdeu: quando a chave
    # expira, o StorePayment — criado ANTES do webhook chegar — já saiu da janela.
    # Não sobrava nem um ciclo de folga. O PIX do MP expira em 24h, então é esse
    # o horizonte em que ainda faz sentido reconciliar.
    window_start = timezone.now() - timedelta(hours=24)
    pending = (
        StorePayment.objects
        .filter(status=StorePayment.PaymentStatus.PENDING, created_at__gte=window_start)
        .exclude(external_id='')
        .select_related('order', 'store')
    )

    checked = reconciled = 0
    for sp in pending:
        store = sp.store or (sp.order.store if sp.order_id else None)
        if not store:
            continue
        credentials = checkout_service.get_payment_credentials(store)
        if not credentials or not credentials.get('access_token'):
            continue
        try:
            payment = _pagamento_no_mp(
                mercadopago.SDK(credentials['access_token']), sp,
            )
        except Exception as exc:
            logger.warning('Reconcile PIX: erro consultando MP p/ %s: %s', sp.external_id, exc)
            continue
        if not payment:
            continue
        mp_status = payment.get('status')
        checked += 1
        if mp_status in (None, 'pending', 'in_process'):
            continue

        # A cobrança de link/redirect guarda o id da PREFERENCE; achado o
        # pagamento de verdade, troca — assim o próximo ciclo (e o webhook do
        # MP, que casa por external_id) acertam de primeira.
        id_no_mp = str(payment.get('id') or sp.external_id)

        # 11/nov (CE-2611118547, Cristiane): link de cartão aberto e pago no
        # PIX. Esta cobrança achou o pagamento que OUTRA cobrança já registrou;
        # ficava `pending` para sempre e, a cada hora (fim da chave de
        # idempotência), o poller mandava outro "Pagamento Confirmado!".
        if (
            StorePayment.objects
            .filter(external_id=id_no_mp, status=StorePayment.PaymentStatus.COMPLETED)
            .exclude(pk=sp.pk)
            .exists()
        ):
            sp.status = StorePayment.PaymentStatus.CANCELLED
            sp.save(update_fields=['status', 'updated_at'])
            logger.info(
                'Reconcile PIX: cobrança %s duplicada de %s (já registrado) — cancelada',
                sp.pk, id_no_mp,
            )
            continue

        if id_no_mp != sp.external_id:
            sp.external_id = id_no_mp
            sp.save(update_fields=['external_id', 'updated_at'])

        idempotency_key = f"mp_webhook:{id_no_mp}:{mp_status}"
        if not cache.add(idempotency_key, 1, timeout=3600):
            continue

        # Sem este try/except, uma exceção em QUALQUER pagamento abortava o loop
        # inteiro e os demais pendentes do ciclo nem chegavam a ser consultados.
        # A chave também precisa ser devolvida, senão a próxima rodada pula este
        # pagamento achando que já foi processado.
        ja_estava_pago = bool(
            sp.order_id and sp.order.payment_status == StoreOrder.PaymentStatus.PAID
        )
        try:
            order = checkout_service.process_payment_webhook(
                id_no_mp, mp_status,
                external_reference=payment.get('external_reference'),
                # O poller vê o mesmo payload do webhook: se ele sabe como o
                # cliente pagou, o pedido também precisa saber.
                payment_method=mp_orders.metodo_do_pagamento(payment),
                pagador=mp_orders.quem_pagou(payment),
            )
        except Exception:
            cache.delete(idempotency_key)
            logger.exception(
                'Reconcile PIX: falha processando %s — chave liberada, segue para o próximo',
                sp.external_id,
            )
            continue
        reconciled += 1
        logger.info(
            'Reconcile PIX: pagamento %s -> %s (pedido %s) via poller',
            sp.external_id, mp_status, getattr(order, 'order_number', None),
        )
        if order:
            broadcast_order_event(order)
            # Confirmação só quando ESTA rodada fez o pedido virar pago.
            if mp_status == 'approved' and not ja_estava_pago:
                MercadoPagoWebhookView()._send_payment_confirmation_whatsapp(order)

    if checked:
        logger.info('Reconcile PIX: %d consultados, %d reconciliados', checked, reconciled)


@shared_task(name='stores.conferir_endereco_do_pedido')
def conferir_endereco_do_pedido(order_id: str):
    """Compara o pin do pedido com o endereço que o cliente escreveu.

    Assíncrona de propósito: é chamada de rede (reverse geocode) e não pode
    entrar no caminho do checkout. O cliente não deve esperar o Google para
    fechar pedido.

    Nasceu do CE-2608140823: texto dizia "110 sul", pin caiu na 706 Sul, 5,15 km
    de distância. O Maps segue a coordenada e o frete também — ela pagou R$ 11
    onde antes pagou R$ 7, e a entrega foi para o lugar errado.

    Grava em AlertaDeEndereco (tabela própria) — em `metadata` o checkout
    apagava o aviso ao salvar o pedido de novo. O serializer devolve em
    `metadata.endereco_divergente`, onde o painel já lê.
    """
    from apps.stores.models import StoreOrder
    from apps.stores.services.conferencia_de_endereco import conferir

    order = StoreOrder.objects.filter(id=order_id).first()
    if order is None:
        return None

    divergencia = conferir(order.delivery_address)
    if not divergencia:
        return None

    # Tabela própria: gravar em `metadata` era apagado pelo próximo save do
    # pedido (o checkout salva de novo logo depois de criar) — 0 avisos em 30
    # dias. O serializer devolve o aviso em `metadata.endereco_divergente`.
    from apps.stores.models import AlertaDeEndereco
    AlertaDeEndereco.objects.update_or_create(order_id=order.id, defaults={'dados': divergencia})

    logger.warning(
        '[endereco] pedido %s: cliente escreveu %r, pin cai em %r',
        order.order_number, divergencia['digitado'], divergencia['pin'],
    )
    return divergencia


@shared_task(name='apps.stores.tasks.renovar_tokens_oauth_do_mercadopago')
def renovar_tokens_oauth_do_mercadopago():
    """Renova o access_token das lojas conectadas por OAuth antes de vencer.

    POR QUE 7 DIAS DE ANTECEDÊNCIA

    O token do Mercado Pago dura ~6 meses. Renovar no vencimento significa uma
    única chance: se o MP estiver fora do ar naquela hora, ou o Celery parado,
    ou o deploy travado, a loja simplesmente para de aceitar pagamento — meio
    ano depois de conectar, sem nada no código ter mudado. Sete dias dão à task
    uma semana de tentativas diárias antes de qualquer cliente sentir.

    POR QUE UM try/except POR LOJA

    Uma loja que revogou a autorização devolve `invalid_grant`. Sem isolar, essa
    exceção abortaria o laço e as lojas seguintes ficariam sem renovar — uma
    loja quebrada derrubando as saudáveis.
    """
    from datetime import timedelta

    from django.utils import timezone

    from apps.stores.models import StorePaymentGateway
    from apps.stores.services import mercadopago_oauth

    limite = timezone.now() + timedelta(days=7)
    candidatos = StorePaymentGateway.objects.filter(
        gateway_type=StorePaymentGateway.GatewayType.MERCADOPAGO,
        connection_type=StorePaymentGateway.ConnectionType.OAUTH,
        is_enabled=True,
        token_expires_at__lte=limite,
    ).exclude(refresh_token='').select_related('store')

    renovados = 0
    falhas = 0
    for gateway in candidatos:
        try:
            mercadopago_oauth.renovar(gateway)
            renovados += 1
            logger.info('[MP OAuth] token renovado para %s', gateway.store.slug)
        except Exception as e:
            falhas += 1
            logger.error(
                '[MP OAuth] falha ao renovar token de %s: %s', gateway.store.slug, e,
            )

    return {'renovados': renovados, 'falhas': falhas}


@shared_task(name='apps.stores.tasks.rodar_vigias', ignore_result=True)
def rodar_vigias():
    """Vigias: resumo da manhã e alertas ao dono. Ver `apps/stores/vigias/runner.py`."""
    from apps.stores.vigias.runner import tick

    return tick()


@shared_task(name='apps.stores.tasks.avisar_nota_baixa', ignore_result=True)
def avisar_nota_baixa(avaliacao_id: str):
    """Vigia "Avaliação de 1 a 3". Ver `apps/stores/vigias/nota_baixa.py`."""
    from apps.stores.vigias.nota_baixa import avisar

    aviso = avisar(avaliacao_id)
    return str(aviso.id) if aviso else None


@shared_task(bind=True, name='stores.revalidar_cardapio', max_retries=2, default_retry_delay=5)
def revalidar_cardapio(self, slug: str):
    """Pede ao cardapidex-web que refaça a página da loja agora.

    Ver services/aviso_ao_cardapio.py. Falha aqui não é grave: a página ainda
    se refaz sozinha pelo prazo (60 s); o aviso é só o atalho.
    """
    segredo = getattr(settings, 'STOREFRONT_REVALIDATE_SECRET', '')
    if not segredo:
        return 'sem_segredo'

    # Uma leitura que começou antes do commit pode ter regravado o catálogo
    # velho depois do delete do signal; refazer a página em cima disso
    # traria o preço antigo de volta por 5 min.
    cache.delete(f'catalog:{slug}')

    url = f"{settings.STOREFRONT_INTERNAL_URL.rstrip('/')}/api/revalidar"
    try:
        resposta = requests.post(
            url, json={'slug': slug}, headers={'x-revalidar-segredo': segredo}, timeout=5,
        )
    except requests.RequestException as exc:
        logger.warning('revalidar_cardapio %s: cardápio inacessível (%s)', slug, exc)
        raise self.retry(exc=exc)
    if resposta.status_code >= 500:
        raise self.retry(exc=RuntimeError(f'cardápio respondeu {resposta.status_code}'))
    return resposta.status_code


# ── 99Food ────────────────────────────────────────────────────────────────
# A 99 cancela sozinha o pedido não confirmado em 5 minutos: as tentativas
# ficam todas dentro dessa janela (20 s, 40 s, 80 s, 160 s).

@shared_task(bind=True, max_retries=4)
def confirmar_pedido_da_99(self, order_id: str):
    from apps.stores.models import StoreOrder
    from apps.stores.services import pedidos_da_99

    pedido = StoreOrder.objects.select_related('store').filter(pk=order_id).first()
    if pedido is None or pedido.status == StoreOrder.OrderStatus.CANCELLED:
        return
    try:
        pedidos_da_99.confirmar(pedido)
    except pedidos_da_99.ErroDa99 as exc:
        raise self.retry(exc=exc, countdown=20 * (2 ** self.request.retries))


@shared_task(bind=True, max_retries=3, default_retry_delay=30)
def avisar_status_a_99(self, order_id: str, novo_status: str, motivo: str = ''):
    from apps.stores.models import StoreOrder
    from apps.stores.services import pedidos_da_99

    pedido = StoreOrder.objects.select_related('store').filter(pk=order_id).first()
    if pedido is None:
        return
    try:
        pedidos_da_99.avisar_status(pedido, novo_status, motivo)
    except pedidos_da_99.ErroDa99 as exc:
        raise self.retry(exc=exc)


# ── iFood ─────────────────────────────────────────────────────────────────
# Polling de 30 s: é o que traz o pedido E o que mantém a loja aberta no app.

@shared_task(name='apps.stores.tasks.buscar_pedidos_do_ifood', ignore_result=True)
def buscar_pedidos_do_ifood():
    from apps.stores.models import StoreIfoodIntegration
    from apps.stores.services import ifood_oauth, pedidos_do_ifood

    from django.core.cache import cache

    if not ifood_oauth.esta_configurado():
        return
    # Beat a cada 30 s; se uma rodada atrasar, a próxima não corre junto
    # (dois pollings ao mesmo tempo pegariam os mesmos eventos).
    if not cache.add('ifood:polling-pedidos', 1, timeout=25):
        return
    try:
        lojas = [v.store for v in StoreIfoodIntegration.objects.filter(conectado=True)
                 .select_related('store').order_by('pk')]
        lote = pedidos_do_ifood.LOJAS_POR_POLLING
        for inicio in range(0, len(lojas), lote):
            try:
                pedidos_do_ifood.processar_eventos(lojas[inicio:inicio + lote])
            except Exception:
                logger.exception('ifood: polling do lote %s quebrou', inicio // lote)
    finally:
        cache.delete('ifood:polling-pedidos')


@shared_task(bind=True, max_retries=4)
def confirmar_pedido_do_ifood(self, order_id: str):
    from apps.stores.models import StoreOrder
    from apps.stores.services import pedidos_do_ifood

    pedido = StoreOrder.objects.select_related('store').filter(pk=order_id).first()
    if pedido is None or pedido.status == StoreOrder.OrderStatus.CANCELLED:
        return
    try:
        pedidos_do_ifood.confirmar(pedido)
    except pedidos_do_ifood.ErroDoIfood as exc:
        raise self.retry(exc=exc, countdown=20 * (2 ** self.request.retries))


@shared_task(bind=True, max_retries=3, default_retry_delay=30)
def avisar_status_ao_ifood(self, order_id: str, novo_status: str, motivo: str = ''):
    from apps.stores.models import StoreOrder
    from apps.stores.services import pedidos_do_ifood

    pedido = StoreOrder.objects.select_related('store').filter(pk=order_id).first()
    if pedido is None:
        return
    try:
        pedidos_do_ifood.avisar_status(pedido, novo_status, motivo)
    except pedidos_do_ifood.ErroDoIfood as exc:
        raise self.retry(exc=exc)


@shared_task(name='apps.stores.tasks.conciliar_repasse_da_99', ignore_result=True)
def conciliar_repasse_da_99(dia: str | None = None):
    """Diária (beat, 06:00): busca na API financeira da 99 o repasse dos 7 dias
    até ontem e grava o recebido de cada pedido. Só loja com pedido da 99 na
    janela; erro numa loja não trava as outras. Devolve {slug: conciliados | {'erro'}}."""
    from datetime import date, timedelta

    from django.utils import timezone

    from apps.stores.models import Store, StoreOrder
    from apps.stores.services import pedidos_da_99, repasse_99_api

    try:
        pedidos_da_99._credenciais()
    except pedidos_da_99.ErroDa99:
        return {}
    alvo = date.fromisoformat(dia) if dia else timezone.localdate() - timedelta(days=1)
    inicio = alvo - timedelta(days=repasse_99_api.JANELA_DIAS - 1)
    lojas = Store.objects.filter(id__in=StoreOrder.objects.filter(
        source=pedidos_da_99.PROVEDOR, created_at__date__gte=inicio, created_at__date__lte=alvo,
    ).values('store_id'))

    resumo = {}
    for loja in lojas:
        try:
            resultado = repasse_99_api.conciliar_pela_api(loja, alvo)
        except (pedidos_da_99.ErroDa99, requests.RequestException) as exc:
            logger.warning('99food: repasse de %s até %s não veio: %s', loja.slug, alvo, exc)
            resumo[loja.slug] = {'erro': str(exc)[:300]}
            if isinstance(exc, pedidos_da_99.ErroDa99):
                repasse_99_api.marcar_bloqueio(loja, str(exc))
            continue
        repasse_99_api.limpar_bloqueio(loja)
        resumo[loja.slug] = len(resultado['conciliados'])
        if resultado['sem_pedido'] or resultado['divergentes']:
            logger.info('99food: repasse de %s: %s sem pedido, %s com venda divergente', loja.slug,
                        len(resultado['sem_pedido']), len(resultado['divergentes']))
    return resumo


@shared_task(bind=True, max_retries=2, default_retry_delay=60, ignore_result=True)
def chamar_entregador_ifood(self, order_id: str):
    """iFood Entrega: chama o entregador (disparo automático da loja).

    Com "ao confirmar", o iFood segura a alocação pelo tempo de preparo da
    loja (`preparationTime`) para o entregador chegar com o pedido pronto.
    Recusa do iFood (fora do horário, sem frota...) fica no pedido e aparece
    no painel; só falha de rede tenta de novo.
    """
    from apps.stores.models import StoreOrder
    from apps.stores.services import entrega_ifood

    order = StoreOrder.objects.select_related('store').filter(id=order_id).first()
    if order is None or order.status in ('cancelled', 'refunded', 'failed', 'delivered', 'completed'):
        return
    integracao = entrega_ifood.integracao_ativa(order.store)
    if integracao is None:
        return
    preparo_s = 0
    if integracao.chamar_entregador == 'confirmado' and order.status in ('confirmed', 'paid', 'preparing'):
        preparo_s = integracao.tempo_preparo_min * 60
    try:
        entrega_ifood.chamar(order, preparo_s=preparo_s)
    except entrega_ifood.EntregaIfoodRecusada as exc:
        logger.warning('chamar_entregador_ifood: %s recusado: %s', order.order_number, exc)
        if 'fora do ar' in str(exc):
            raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=3, default_retry_delay=30, ignore_result=True)
def cancelar_entregador_ifood(self, order_id: str):
    """Pedido cancelado → cancela a entrega iFood ativa."""
    from apps.stores.models import StoreOrder
    from apps.stores.services import entrega_ifood

    order = StoreOrder.objects.select_related('store').filter(id=order_id).first()
    if order is None or order.external_delivery_status not in entrega_ifood.ATIVOS:
        return
    try:
        entrega_ifood.cancelar(order, 'Pedido cancelado pela loja')
    except entrega_ifood.EntregaIfoodRecusada as exc:
        logger.warning('cancelar_entregador_ifood: %s: %s', order.order_number, exc)
        if 'fora do ar' in str(exc):
            raise self.retry(exc=exc)


@shared_task(name='apps.stores.tasks.buscar_eventos_entrega_ifood', ignore_result=True)
def buscar_eventos_entrega_ifood():
    """Polling (30 s) dos eventos de entrega + reconfere lojas aguardando aprovação (5 min)."""
    from django.core.cache import cache
    from apps.stores.models import StoreIfoodIntegration
    from apps.stores.services import entrega_ifood, ifood_oauth

    if cache.add('ifood:reconferir-lojas', 1, timeout=300):
        pendentes = StoreIfoodIntegration.objects.filter(conectado=False).exclude(merchant_id='') \
            .select_related('store')[:50]
        for integracao in pendentes:
            try:
                ifood_oauth.verificar(integracao.store)
            except Exception:
                logger.exception('ifood: reconferir %s quebrou', integracao.store.slug)
    return entrega_ifood.processar_eventos()


@shared_task(name='apps.stores.tasks.evento_do_webhook_ifood', bind=True, ignore_result=True,
             max_retries=5, default_retry_delay=20)
def evento_do_webhook_ifood(self, app, evento):
    """Evento que chegou pelo webhook do iFood (o view responde 202 e enfileira)."""
    from apps.stores.services import webhook_ifood

    try:
        webhook_ifood.processar(app, evento)
    except Exception as exc:
        logger.warning('ifood webhook: evento %s falhou (%s/%s): %s',
                       evento.get('id'), self.request.retries + 1, self.max_retries, exc)
        raise self.retry(exc=exc)


#: Folga da conferência da casa: bem além do timeout do gunicorn (120 s), para
#: nunca estornar uma cobrança cujo checkout ainda está em andamento.
CONFERENCIA_DA_CASA_EM = 600


@shared_task(bind=True, max_retries=6, default_retry_delay=300,
             name='apps.stores.tasks.conferir_cobranca_da_casa')
def conferir_cobranca_da_casa(self, recebe_id, casa_id):
    """Cartão da casa cobrado sem pedido salvo → estorna (05/12).

    A cobrança da sacola da casa roda dentro da transação dos pedidos (cartão
    recusado não deixa comanda). Se o Mercado Pago aprovou e a transação caiu
    depois — rede na resposta, erro ao gravar, commit —, o dinheiro saiu e
    nenhum pedido existe. Agendada ANTES de cobrar, esta conferência devolve.
    """
    import mercadopago

    from apps.stores.models import Store, StoreOrder
    from apps.stores.services.checkout_service import CheckoutService

    if StoreOrder.objects.filter(metadata__casa__id=casa_id).exists():
        return 'ok'
    loja = Store.objects.filter(id=recebe_id).first()
    credenciais = CheckoutService.get_payment_credentials(loja) if loja else None
    if not credenciais or not credenciais.get('access_token'):
        logger.error('casa %s: sem pedido e sem credencial para conferir a cobrança', casa_id)
        return 'sem_credencial'
    sdk = mercadopago.SDK(credenciais['access_token'])
    referencia = f'casa:{casa_id}'
    try:
        busca = sdk.payment().search({'external_reference': referencia})
        if (busca or {}).get('status') != 200:
            raise RuntimeError(f'busca respondeu {(busca or {}).get("status")}')
        devolvidos = 0
        estornados = []
        for pagamento in ((busca.get('response') or {}).get('results') or []):
            estado, pid = pagamento.get('status'), pagamento.get('id')
            if estado == 'approved':
                resposta = sdk.refund().create(pid)
            elif estado in ('pending', 'in_process', 'authorized'):
                resposta = sdk.payment().update(pid, {'status': 'cancelled'})
            else:
                continue
            if (resposta or {}).get('status') not in (200, 201):
                raise RuntimeError(f'pagamento {pid}: {resposta}')
            devolvidos += 1
            if estado == 'approved':
                estornados.append(pagamento)
            logger.error('casa %s: cartão %s (%s) sem pedido salvo — devolvido', casa_id, pid, estado)
    except Exception as exc:
        logger.error('casa %s: conferência da cobrança falhou: %s', casa_id, exc)
        raise self.retry(exc=exc)
    # Fora do try: um aviso que falha não pode virar retry (o estorno já saiu).
    if estornados:
        _avisar_estorno_da_casa(loja, casa_id, estornados)
    return 'estornado' if devolvidos else 'ok'


def _avisar_estorno_da_casa(loja, casa_id, estornados):
    """Avisa no painel (dono + equipe) que um cartão da sacola da casa foi devolvido.

    Só o estorno de aprovado avisa: pendente cancelado não tirou dinheiro de ninguém.
    O aviso leva valor e contato do pagador, para a loja chamar a cliente, que pagou,
    não recebeu pedido e pode estar esperando a comida.
    """
    try:
        from apps.notifications.models import Notification
        from apps.notifications.services import NotificationService

        total = sum(Decimal(str(p.get('transaction_amount') or 0)) for p in estornados)
        valor = f'R$ {total:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')
        contatos = sorted({(p.get('payer') or {}).get('email') or '' for p in estornados} - {''})
        mensagem = f'{valor} da sacola da casa voltou para a cliente: o cartão passou e o pedido não foi salvo.'
        if contatos:
            mensagem += f' Contato: {", ".join(contatos)}.'
        destinatarios = {loja.owner} if loja.owner_id else set()
        destinatarios.update(loja.staff.all())
        servico = NotificationService()
        for usuario in destinatarios:
            servico.create_notification(
                title='Cartão devolvido',
                message=mensagem,
                notification_type=Notification.NotificationType.PAYMENT,
                priority=Notification.Priority.HIGH,
                user=usuario,
                data={'casa_id': casa_id, 'store_id': str(loja.id),
                      'pagamentos': [str(p.get('id')) for p in estornados]},
                related_object_type='casa',
                related_object_id=str(casa_id),
            )
    except Exception:
        logger.exception('casa %s: estorno feito, mas o aviso no painel falhou', casa_id)
