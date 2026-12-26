"""
Unified Payment Webhooks for all stores.
Handles Mercado Pago webhooks and routes to correct store.
"""
import hmac
import logging
import json
from decimal import Decimal
from django.conf import settings
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.utils.decorators import method_decorator
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.throttling import AnonRateThrottle

from apps.stores.models import Store, StoreOrder, StoreIntegration
from apps.stores.services import checkout_service, mp_orders, pedido_publico
from apps.stores.services.realtime_service import broadcast_order_event

logger = logging.getLogger(__name__)


class _OrderTokenThrottle(AnonRateThrottle):
    """30/min por IP — defesa em profundidade para endpoints públicos de pedido por token.

    Esses endpoints não exigem autenticação; o access_token é a única barreira.
    Um limite explícito impede DoS por varredura de tokens e deixa a intenção auditável.
    """
    scope = 'order_token'


@method_decorator(csrf_exempt, name='dispatch')
class MercadoPagoWebhookView(APIView):
    """
    Unified Mercado Pago webhook handler.
    Routes payment notifications to the correct store.
    Validates webhook signature for security.
    """
    
    authentication_classes = []
    permission_classes = []

    def get(self, request, store_slug=None):
        """Sinal de vida para o validador de URL do Mercado Pago.

        O painel do MP faz um GET na URL antes de aceitá-la no campo de
        notificações; sem isto o DRF devolvia 405 e o formulário recusava a
        URL correta com "O endereço deve ser válido".

        Não processa nada de propósito: notificação só entra pelo POST, que
        é onde mora a validação de assinatura.
        """
        return Response({'status': 'ok'}, status=status.HTTP_200_OK)

    def post(self, request, store_slug=None):
        """Handle Mercado Pago webhook notification."""
        try:
            # Log incoming webhook
            logger.info(f"MP Webhook received for store: {store_slug}")
            logger.debug(f"Webhook data: {request.data}")
            logger.debug(f"Webhook headers: {dict(request.headers)}")
            
            # Validate webhook signature if secret is configured
            sig_result = self._validate_signature(request, store_slug)
            if sig_result is False:
                # Secret IS configured but signature didn't match — reject
                logger.warning("Webhook signature validation failed for store: %s", store_slug)
                return Response({'status': 'invalid_signature'}, status=status.HTTP_401_UNAUTHORIZED)
            
            # Get notification type. O MP manda `type` na QUERY (?type=payment,
            # ?type=subscription_preapproval) além do corpo; `topic` é o nome
            # legado. Cobrimos os três pra roteamento não silenciar em 'ignored'.
            topic = (request.data.get('type')
                     or request.query_params.get('type')
                     or request.query_params.get('topic'))

            if topic == 'payment':
                return self._handle_payment(request, store_slug)
            elif topic == 'order':
                # Orders API (/v1/orders): o MP notifica com type='order'.
                return self._handle_order(request, store_slug)
            elif topic == 'merchant_order':
                return self._handle_merchant_order(request, store_slug)
            elif topic in ('subscription_preapproval', 'subscription_authorized_payment') \
                    or (topic and 'preapproval' in topic):
                # Assinatura SaaS: o notification_url do preapproval aponta pra cá.
                return self._handle_preapproval(request)
            else:
                # Descarte silencioso escondia a virada para a Orders API:
                # o MP passou a notificar com topic='order' e o aviso sumia
                # sem deixar rastro. Se for ignorar, ao menos diga o que.
                logger.info(
                    "Ignoring webhook topic: %s | payload=%s | query=%s",
                    topic, dict(request.data or {}), dict(request.query_params or {}),
                )
                return Response({'status': 'ignored'}, status=status.HTTP_200_OK)
        
        except Exception as e:
            logger.error('Webhook error: %s', e, exc_info=True)
            # 5xx DE PROPÓSITO: o Mercado Pago só reenvia em erro do servidor.
            # Devolver 200 aqui fazia o MP considerar entregue e nunca mais tentar —
            # um blip de banco no meio do processamento apagava o pagamento do
            # sistema em silêncio, e o check_pending_payments ainda cancelava o
            # pedido pago em 24h. Nada é exposto ao remetente além do status.
            return Response({'status': 'error'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    
    def _handle_preapproval(self, request):
        """
        Webhook de assinatura SaaS (preapproval recorrente da plataforma).
        Diferente dos pagamentos de pedido (que são por-loja), o preapproval usa
        o secret GLOBAL da plataforma (MERCADO_PAGO_WEBHOOK_SECRET) e busca o
        status atual no MP antes de aplicar na StoreSubscription.
        """
        from apps.webhooks.handlers.mercadopago_handler import (
            _verify_mercadopago_signature,
            MercadoPagoHandler,
        )
        if not _verify_mercadopago_signature(request, request.data):
            logger.warning("Preapproval webhook signature inválida — rejeitando")
            return Response({'status': 'invalid_signature'}, status=status.HTTP_401_UNAUTHORIZED)

        # data.id do preapproval vem na QUERY (?data.id=...); corpo pode ser vazio.
        data_id = (request.query_params.get('data.id')
                   or (request.data.get('data') or {}).get('id'))
        result = MercadoPagoHandler()._handle_preapproval_webhook(data_id)
        return Response(result, status=status.HTTP_200_OK)

    def _validate_signature(self, request, store_slug):
        """
        Validate Mercado Pago webhook signature.

        O MP assina o manifesto `id:<data.id>;request-id:<x-request-id>;ts:<ts>`,
        NÃO o corpo cru. A implementação anterior aqui fazia HMAC do corpo e
        comparava com o header inteiro (`ts=...,v1=...`), então toda loja que
        preenchesse `webhook_secret` — o que o comando oficial de onboarding
        manda fazer — passava a ter 100% dos webhooks rejeitados com 401, sem
        fallback (o poller não reconcilia link de pagamento). Pior: `request.body`
        já não é legível depois que o DRF consome `request.data`, então a
        comparação nem acontecia; estourava e caía no fail-closed.

        Agora delega para a mesma função que a rota da plataforma usa, só
        trocando a chave.

        Returns:
            True  — no secret configured (validation skipped, allow)
            True  — secret configured and signature matches
            False — secret configured but signature is missing or wrong
        """
        from apps.webhooks.handlers.mercadopago_handler import (
            verify_mercadopago_signature_with_secret,
        )

        if not store_slug:
            return True

        try:
            from apps.stores.models import StorePaymentGateway
            gw = StorePaymentGateway.objects.filter(
                store__slug=store_slug,
                gateway_type=StorePaymentGateway.GatewayType.MERCADOPAGO,
                is_enabled=True,
            ).first()
            webhook_secret = gw.webhook_secret if gw else None
            if not webhook_secret:
                # Legacy fallback
                integration = StoreIntegration.objects.filter(
                    store__slug=store_slug,
                    integration_type=StoreIntegration.IntegrationType.MERCADOPAGO,
                    status=StoreIntegration.IntegrationStatus.ACTIVE,
                ).only('webhook_secret').first()
                webhook_secret = integration.webhook_secret if integration else None
        except Exception as e:
            logger.error("Error fetching payment gateway for signature check: %s", e)
            return False  # Fail closed — reject when secret cannot be verified

        if not webhook_secret:
            # No secret configured — skip validation (True = allow)
            return True

        # Secret configurado — valida com o esquema real do MP (ts/v1 sobre o
        # manifesto), usando a chave DA LOJA.
        try:
            if verify_mercadopago_signature_with_secret(request, request.data, webhook_secret):
                return True
            logger.warning("MP webhook signature mismatch for store %s", store_slug)
            return False
        except Exception as e:
            logger.error("MP webhook signature computation error: %s", e)
            return False  # Fail closed when secret is configured
    
    def _handle_order(self, request, store_slug):
        """Notificação da Orders API (topic='order').

        O payload traz o ULID do pagamento (PAY01...), que NÃO é consultável:
        GET /v1/payments/PAY01... responde 404. O id numérico está na cobrança
        que gravamos no checkout, alcançável pelo external_reference (= id do
        pedido). Resolvido o id, segue exatamente o mesmo caminho do topic
        'payment' — idempotência, fidelidade e broadcast inclusive.
        """
        from apps.stores.models import StorePayment

        dados = request.data.get('data', {}) or {}
        referencia = (
            dados.get('external_reference')
            or request.query_params.get('data.external_reference')
        )
        if not referencia:
            logger.warning("Webhook 'order' sem external_reference: %s", dados)
            return Response({'status': 'no_external_reference'}, status=status.HTTP_200_OK)

        cobranca = StorePayment.objects.filter(
            external_reference=str(referencia)
        ).exclude(external_id='').order_by('-created_at').first()

        if not cobranca:
            logger.warning("Webhook 'order': cobrança não encontrada para %s", referencia)
            return Response({'status': 'charge_not_found'}, status=status.HTTP_200_OK)

        return self._handle_payment(
            request, store_slug or cobranca.store.slug,
            payment_id=cobranca.external_id,
        )

    def _handle_payment(self, request, store_slug, payment_id=None):
        """Handle payment notification."""
        import mercadopago
        
        # Get payment ID
        if not payment_id:
            payment_id = request.data.get('data', {}).get('id')
        if not payment_id:
            payment_id = request.query_params.get('data.id')
        
        if not payment_id:
            logger.warning("No payment ID in webhook")
            return Response({'status': 'no_payment_id'}, status=status.HTTP_200_OK)
        
        # Find order by payment_id
        order = StoreOrder.objects.filter(payment_id=str(payment_id)).first()

        # Fase 3: casa a cobrança (StorePayment) por external_id — cobre
        # multi-charge E cobrança avulsa (order=None, escopada por loja).
        store_payment = None
        if not order:
            from apps.stores.models import StorePayment
            store_payment = StorePayment.objects.filter(
                external_id=str(payment_id)
            ).select_related('order', 'store').order_by('-created_at').first()
            if store_payment and store_payment.order_id:
                order = store_payment.order

        if not order and not store_payment:
            # Try to find by external_reference (order ID)
            external_ref = request.data.get('data', {}).get('external_reference')
            if external_ref:
                order = StoreOrder.objects.filter(id=external_ref).first()

        # Loja para resolver credenciais: do pedido, da cobrança avulsa, ou — para
        # link de pagamento (a cobrança não casa por external_id antes do pagto) —
        # da própria URL (notification_url com slug).
        resolved_store = None
        if order:
            resolved_store = order.store
        elif store_payment:
            resolved_store = store_payment.store
        elif store_slug:
            resolved_store = Store.objects.filter(slug=store_slug).first()

        if resolved_store is None:
            logger.warning(f"Order/charge not found for payment {payment_id}")
            return Response({'status': 'order_not_found'}, status=status.HTTP_200_OK)

        # Get store credentials
        credentials = checkout_service.get_payment_credentials(resolved_store)
        if not credentials:
            logger.error(f"No payment credentials for store {resolved_store.slug}")
            return Response({'status': 'no_credentials'}, status=status.HTTP_200_OK)
        
        # Fetch payment details from Mercado Pago
        sdk = mercadopago.SDK(credentials['access_token'])
        payment_response = sdk.payment().get(payment_id)
        
        if payment_response['status'] != 200:
            logger.error(f"Failed to fetch payment {payment_id}: {payment_response}")
            return Response({'status': 'fetch_failed'}, status=status.HTTP_200_OK)
        
        payment = payment_response['response']
        payment_status = payment.get('status')
        # external_reference vem do payment buscado na MP — reconcilia link de pagamento.
        payment_external_reference = payment.get('external_reference')
        
        # Idempotency: prevent double processing if MP resends the webhook
        from django.core.cache import cache
        idempotency_key = f"mp_webhook:{payment_id}:{payment_status}"
        if not cache.add(idempotency_key, 1, timeout=3600):
            logger.info("Duplicate MP webhook for payment %s status %s — skipped", payment_id, payment_status)
            return Response({'status': 'duplicate'}, status=status.HTTP_200_OK)

        # Process payment status.
        # A chave de idempotência acima é reivindicada ANTES de processar. Se o
        # processamento falhar (deadlock, conexão do pgbouncer derrubada num
        # deploy, timeout), a chave precisa ser devolvida — senão o reenvio do MP
        # cai no ramo 'duplicate' e o pagamento aprovado some para sempre.
        try:
            order = checkout_service.process_payment_webhook(
                str(payment_id), payment_status,
                external_reference=payment_external_reference,
                # Como o cliente pagou de fato. O link e o Checkout Pro só
                # descobrem isso agora; sem esta linha o pedido ficava com o
                # placeholder 'other' na tela do dono.
                payment_method=mp_orders.metodo_do_pagamento(payment),
                pagador=mp_orders.quem_pagou(payment),
            )
        except Exception:
            cache.delete(idempotency_key)
            logger.exception(
                "Falha ao processar webhook MP do payment %s (status %s) — chave de "
                "idempotência liberada para permitir reenvio", payment_id, payment_status,
            )
            raise

        if order:
            logger.info(f"Order {order.order_number} updated to status: {order.status}")

            # Send real-time notification via WebSocket
            self._notify_order_update(order)

            # Send WhatsApp notification if payment is approved
            if payment_status == 'approved':
                self._send_payment_confirmation_whatsapp(order)

        return Response({'status': 'processed'}, status=status.HTTP_200_OK)
    
    def _handle_merchant_order(self, request, store_slug):
        """Handle merchant order notification."""
        # Merchant orders are typically used for marketplace scenarios
        # For now, we just acknowledge them
        logger.info(f"Merchant order webhook received for {store_slug}")
        return Response({'status': 'acknowledged'}, status=status.HTTP_200_OK)
    
    def _notify_order_update(self, order):
        """Send WebSocket notification for order update.

        Disparado via on_commit p/ rodar após o commit e fora do caminho do
        response. Fora de um bloco atomic o callback executa imediatamente,
        mantendo o comportamento idêntico (uma vez por evento de pedido).
        """
        transaction.on_commit(lambda: broadcast_order_event(order))
    
    def _send_payment_confirmation_whatsapp(self, order):
        """
        Send WhatsApp payment confirmation message (texto normal, só com a
        janela de 24 h aberta — sem template).
        """
        try:
            # Check if customer has phone number
            if not order.customer_phone:
                logger.info(f"No phone number for order {order.order_number}, skipping WhatsApp")
                return

            # Uma confirmação por pedido (11/nov, CE-2611118547: a Cristiane
            # recebeu 5). Webhook do MP reenviado depois que a chave de 1h
            # vence e o poller chegam aqui de novo; quem decide é a conversa.
            from django.core.cache import cache
            if _confirmacao_ja_enviada(order) or not cache.add(
                f'confirmacao_pagamento:{order.id}', 1, timeout=24 * 3600,
            ):
                logger.info('Confirmação de %s já enviada — não repete', order.order_number)
                return
            
            # Pelo canal das automáticas (dono, 05/10): sai como mensagem
            # normal só com a janela de 24 h aberta, respeita o modo humano e
            # fica gravada na conversa. Antes ia direto ao MessageService, às
            # cegas, com o id da integração no lugar do id da conta.
            account = order.store.get_whatsapp_account() if order.store else None
            if not account:
                logger.info(f"No WhatsApp account for store {getattr(order.store, 'slug', None)}")
                return

            # DDI pela fonte única: grudar '55' na mão manda a notificação do
            # pedido para um número brasileiro inexistente quando o cliente é
            # estrangeiro.
            from apps.core.utils import telefone_para_envio_e164
            phone = telefone_para_envio_e164(order.customer_phone)
            
            # No jeito do dono (11/12): curto, sem título em negrito, sem
            # "📦 Entrega: Entrega", valor com vírgula e negrito só no total.
            from apps.automation.textos_de_aviso import _reais, oi
            items_text = [f"{item.quantity}x {item.product_name}" for item in order.items.all()]
            
            # A promessa em horário de relógio, a partir do pagamento. "~3 min"
            # na vitrine e nenhuma previsão aqui geravam reclamação de demora
            # em pedido dentro do prazo (14/10).
            previsao = ''
            if order.delivery_method == StoreOrder.DeliveryMethod.DELIVERY:
                from apps.stores.services.prazo_de_entrega import janela
                quando = janela(order.store, order.paid_at or timezone.now())
                if quando:
                    previsao = f"Chega entre {quando}"

            message = '\n'.join(linha for linha in [
                f"{oi(order.customer_name)}! Pagamento confirmado, muito obrigado 🫶",
                *items_text,
                f"Total: *R$ {_reais(order.total)}*",
                previsao or 'Já foi pra produção!',
            ] if linha)
            
            from apps.automation.mensageiro import enviar_texto
            enviada = enviar_texto(
                account, phone, message, evento='order_paid',
                extra={
                    'source': 'payment_confirmation',
                    'order_id': str(order.id),
                    'order_number': order.order_number,
                    'customer_name': order.customer_name or '',
                },
            )
            if enviada is None:
                # Não saiu: libera para uma próxima tentativa legítima.
                cache.delete(f'confirmacao_pagamento:{order.id}')
                logger.info(f"WhatsApp confirmation for {order.order_number} não saiu: modo humano ou fora da janela")
                return
            logger.info(f"WhatsApp confirmation sent for order {order.order_number}")
            
        except Exception:
            logger.exception("Falha ao enviar confirmação WhatsApp — pedido %s",
                             getattr(order, 'order_number', '?'))
            # Don't raise - webhook should not fail if message fails


def _confirmacao_ja_enviada(order) -> bool:
    """A conversa já tem o "Pagamento Confirmado!" deste pedido."""
    from apps.whatsapp.models import Message
    return Message.objects.filter(
        direction='outbound',
        metadata__source='payment_confirmation',
        metadata__order_id=str(order.id),
    ).exists()


@method_decorator(csrf_exempt, name='dispatch')
class PaymentStatusView(APIView):
    """
    SECURE payment status endpoint.
    Requires access_token for public access.

    Usage:
    - GET /orders/{order_number}/payment-status/?token={access_token}
    - GET /orders/by-token/{access_token}/

    The access_token is a secure random string generated when the order is created.
    This prevents unauthorized access to order details.
    """

    authentication_classes = []
    permission_classes = []
    throttle_classes = [_OrderTokenThrottle]
    
    def get(self, request, order_id):
        """Get payment status for an order (requires token)."""
        try:
            # Get token from query params
            token = request.query_params.get('token', '')
            
            # Try to find order
            order = None
            
            # Try by UUID first
            try:
                from uuid import UUID
                UUID(str(order_id))
                order = StoreOrder.objects.select_related('store').prefetch_related('items').get(id=order_id)
            except (ValueError, StoreOrder.DoesNotExist):
                # Try by order_number
                try:
                    order = StoreOrder.objects.select_related('store').prefetch_related('items').get(order_number=str(order_id))
                except StoreOrder.DoesNotExist:
                    pass
            
            if not order:
                return Response(
                    {'error': 'Pedido não encontrado'},
                    status=status.HTTP_404_NOT_FOUND
                )
            
            # SECURITY: Validate access token
            # Allow access if:
            # 1. Valid token provided
            # 2. User is authenticated and owns the order
            # 3. Request is from authenticated admin/staff
            user = request.user
            from apps.core.permissions import user_can_access_store
            is_authenticated_owner = user.is_authenticated and (
                order.customer == user
                or user_can_access_store(user, order.store)
            )

            has_valid_token = bool(
                token and order.access_token
                and hmac.compare_digest(str(token).encode(), str(order.access_token).encode())
            )

            if not has_valid_token and not is_authenticated_owner:
                logger.warning(f"Unauthorized access attempt to order {order.order_number}")
                return Response(
                    {'error': 'Token de acesso inválido ou expirado'},
                    status=status.HTTP_403_FORBIDDEN
                )
            
            # Build items list
            items = []
            for item in order.items.all():
                items.append({
                    'id': str(item.id),
                    'product': str(item.product_id) if item.product_id else '',
                    'product_name': item.product_name,
                    'variant_name': item.variant_name,
                    'quantity': item.quantity,
                    'unit_price': float(item.unit_price),
                    'subtotal': float(item.subtotal),
                    'notes': item.notes,
                    'customizations': item.options,
                    'is_custom_salad': bool(
                        isinstance(item.options, dict)
                        and (
                            item.options.get('is_salad_builder')
                            or item.options.get('type') == 'custom_salad'
                        )
                    ),
                })
            
            # Build response with all payment info
            response_data = {
                'order_id': str(order.id),
                'order_number': order.order_number,
                'status': order.status,
                'payment_status': order.payment_status,
                'payment_method': order.payment_method,
                'payment_id': order.payment_id,
                'subtotal': float(order.subtotal),
                'delivery_fee': float(order.delivery_fee),
                'discount': float(order.discount),
                'tax': float(order.tax) if order.tax else 0,
                'total': float(order.total),
                'total_amount': float(order.total),
                'delivery_method': order.delivery_method,
                'delivery_address': pedido_publico.endereco_publico(order.delivery_address),
                'items': items,
                'created_at': order.created_at.isoformat(),
                'paid_at': order.paid_at.isoformat() if order.paid_at else None,
            }
            
            # PIX só enquanto falta pagar: o link circula (T12, 22/12).
            if pedido_publico.mostra_pix(order):
                response_data['pix_code'] = order.pix_code or ''
                response_data['pix_qr_code'] = order.pix_qr_code or ''
                response_data['payment'] = {
                    'payment_method_id': 'pix',
                    'payment_type_id': 'bank_transfer',
                    'status': order.payment_status,
                    'transaction_amount': float(order.total),
                    'qr_code': order.pix_code or '',
                    'qr_code_base64': order.pix_qr_code or '',
                }
            
            return Response(response_data)
        
        except Exception as e:
            logger.error(f"Error in PaymentStatusView: {e}", exc_info=True)
            return Response(
                {'error': 'Erro ao buscar pedido'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


@method_decorator(csrf_exempt, name='dispatch')
class OrderByTokenView(APIView):
    """
    Get order details by access token.
    This is the SECURE way to access order details publicly.

    Usage: GET /orders/by-token/{access_token}/
    """

    authentication_classes = []
    permission_classes = []
    throttle_classes = [_OrderTokenThrottle]
    
    def get(self, request, access_token):
        """Get order by access token."""
        try:
            order = StoreOrder.objects.select_related('store').prefetch_related(
                'items__product', 'items__variant__product', 'items__combo_selections').get(
                access_token=access_token
            )
            
            # Build items list
            items = []
            for item in order.items.all():
                items.append({
                    'id': str(item.id),
                    # A avaliação por prato precisa saber QUAL produto é: sem
                    # isto o cartão da página não tinha o que avaliar e nenhuma
                    # nota por prato chegou ao banco (21/12).
                    'product': str(item.product_id) if item.product_id else None,
                    'product_name': item.product_name,
                    # "Pedir de novo" pelo link repete o tamanho (22/12).
                    'variant': str(item.variant_id) if item.variant_id else None,
                    'variant_name': item.variant_name,
                    'quantity': item.quantity,
                    'unit_price': float(item.unit_price),
                    'subtotal': float(item.subtotal),
                    # O app abre o detalhe por aqui: sem foto, item virava "-".
                    'image_url': foto_do_item(item),
                })
                # Combo: os pratos escolhidos (a página do pedido é o único
                # detalhe desde que o modal de "Minha conta" saiu, 22/12).
                escolhas = pedido_publico.escolhas_do_combo(item)
                if escolhas:
                    items[-1]['selected_variants_data'] = escolhas
            
            # O link circula: endereço em texto, o pino da casa só na vez do
            # cliente na rota, PIX só enquanto falta pagar e, encerrado há mais
            # de 7 dias, só o resumo e a avaliação (T12/T13, 22/12).
            encerrado = pedido_publico.encerrado_ha_tempo(order)
            entrega = None
            if not encerrado:
                # Módulo de entregas (09/12): o mapa do entregador só aparece
                # quando é a vez deste cliente.
                from apps.entregas.services import cliente as entregas_cliente
                try:
                    entrega = entregas_cliente.entrega_para_cliente(order)
                except Exception:
                    logger.exception('entregas: entrega do pedido %s', order.pk)

            # Build response
            response_data = {
                'order_id': str(order.id),
                'order_number': order.order_number,
                'store': {
                    'name': order.store.name,
                    'slug': order.store.slug,
                    'phone': order.store.phone,
                    'whatsapp_number': order.store.whatsapp_number,
                    # Quem gostou recebe "Avaliar no Google" na página do
                    # pedido. Vazio = a loja não tem link, e o botão não aparece.
                    'google_review_url': ((order.store.metadata or {}).get('google_review_url') or '').strip(),
                },
                'status': order.status,
                'payment_status': order.payment_status,
                'payment_method': order.payment_method,
                'subtotal': float(order.subtotal),
                'delivery_fee': float(order.delivery_fee),
                'voucher_fee': float(getattr(order, 'voucher_fee', 0) or 0),
                'discount': float(order.discount),
                'tax': float(order.tax) if order.tax else 0,
                'total': float(order.total),
                'delivery_method': order.delivery_method,
                'delivery_address': None if encerrado else pedido_publico.endereco_publico(order.delivery_address),
                'delivery_notes': '' if encerrado else order.delivery_notes,
                'customer_notes': '' if encerrado else order.customer_notes,
                'tracking_code': '' if encerrado else order.tracking_code,
                'tracking_url': None if encerrado else (order.tracking_url or order.external_delivery_url),
                'carrier': order.carrier or order.external_delivery_provider,
                'delivery_quote': {} if encerrado else pedido_publico.cotacao_publica(
                    (order.metadata or {}).get('delivery_quote')),
                'loyalty_reward': (order.metadata or {}).get('loyalty_reward', {}),
                'items': items,
                'created_at': order.created_at.isoformat(),
                'updated_at': order.updated_at.isoformat(),
                'paid_at': order.paid_at.isoformat() if order.paid_at else None,
                'confirmed_at': order.confirmed_at.isoformat() if order.confirmed_at else None,
                'preparing_at': order.preparing_at.isoformat() if order.preparing_at else None,
                'ready_at': order.ready_at.isoformat() if order.ready_at else None,
                'out_for_delivery_at': order.out_for_delivery_at.isoformat() if order.out_for_delivery_at else None,
                'shipped_at': order.shipped_at.isoformat() if order.shipped_at else None,
                'delivered_at': order.delivered_at.isoformat() if order.delivered_at else None,
                'picked_up_at': order.picked_up_at.isoformat() if order.picked_up_at else None,
                'cancelled_at': order.cancelled_at.isoformat() if order.cancelled_at else None,
                'scheduled_date': order.scheduled_date.isoformat() if order.scheduled_date else None,
                'scheduled_time': order.scheduled_time or None,
            }

            if pedido_publico.mostra_pix(order):
                response_data['pix_code'] = order.pix_code or ''
                response_data['pix_qr_code'] = order.pix_qr_code or ''
                response_data['pix_expires_at'] = order.pix_expires_at.isoformat() if order.pix_expires_at else None
                # Titular da conta coletora — o banco do pagador exibe esse nome
                # (DICT), não o nome da loja; o storefront avisa o cliente.
                # Só quando o PIX cai na conta da plataforma; loja com gateway
                # próprio não mostra o nome do dono da plataforma.
                from apps.stores.services.checkout_service import CheckoutService
                response_data['pix_recipient_name'] = CheckoutService.nome_do_recebedor_pix(
                    CheckoutService.get_payment_credentials(order.store)
                )

            response_data['entrega'] = entrega
            return Response(response_data)
        
        except StoreOrder.DoesNotExist:
            return Response(
                {'error': 'Token inválido ou pedido não encontrado'},
                status=status.HTTP_404_NOT_FOUND
            )


def foto_do_item(item) -> str:
    """Foto da linha do pedido: a da VARIANTE (cai na do produto), arquivo ou
    link. 24/11: só lia o arquivo do produto — variante e foto por link
    (main_image_url) apareciam sem foto em "Meus pedidos"."""
    try:
        variante = getattr(item, 'variant', None)
        if variante is not None:
            return variante.get_image_url() or ''
        produto = getattr(item, 'product', None)
        return produto.get_main_image_url() or '' if produto is not None else ''
    except Exception:
        return ''


def _serialize_customer_orders(request, orders):
    """Shape compartilhada do histórico do cliente (auth e guest).

    Itens COMPLETOS (sem corte) e com o id da variante — o "Pedir novamente"
    do storefront repete a variante original e precisa de todas as linhas.
    """
    results = []
    for order in orders:
        items = []
        for item in order.items.all():
            items.append({
                'id': str(item.id),
                'product': str(item.product_id) if item.product_id else '',
                'product_name': item.product_name,
                'variant': str(item.variant_id) if item.variant_id else '',
                'variant_name': item.variant_name,
                'quantity': item.quantity,
                'unit_price': float(item.unit_price),
                'subtotal': float(item.subtotal),
                'image_url': foto_do_item(item),
            })
        # Combos já aparecem aqui: a linha vendável do combo vive em order.items
        results.append({
            'id': str(order.id),
            'order_number': order.order_number,
            'access_token': order.access_token,
            'store_name': order.store.name,
            'store_slug': order.store.slug,
            'status': order.status,
            'payment_status': order.payment_status,
            'total': float(order.total),
            'delivery_method': order.delivery_method,
            'items_count': len(items),
            'items': items,
            'created_at': order.created_at.isoformat(),
        })
    return results


class GuestOrdersView(APIView):
    """POST — histórico de pedidos por telefone, SÓ para o número comprovado.

    Mesma decisão de produto da fidelidade guest-status: o storefront não tem
    login obrigatório; a identidade é o telefone salvo no aparelho (90d).
    Casa as mesmas variantes de telefone (com/sem 55, formatado) e devolve a
    mesma shape do endpoint autenticado, limitado à loja da URL.
    """
    permission_classes = []
    # SEM `authentication_classes = []`: o histórico agora exige o número
    # comprovado, e a prova é o usuário autenticado pelo código do WhatsApp.
    # O padrão do projeto é `TokenOuVisitante`, que trata token vencido como
    # visitante em vez de 401 — a tela de pedidos não quebra por token velho.

    def get_throttles(self):
        from apps.stores.api.views.storefront_views import PublicWriteThrottle
        return [PublicWriteThrottle()]

    def post(self, request, store_slug):
        from apps.stores.api.views.storefront_views import get_active_store
        from apps.stores.api.views.loyalty_views import LoyaltyGuestStatusView

        from apps.stores.services.carteira_service import telefone_comprovado

        store = get_active_store(store_slug)
        phone = request.data.get('phone') or ''
        variants = LoyaltyGuestStatusView._build_phone_variants(phone)
        if not variants:
            return Response({'results': []})

        # 🚨 Só com o número comprovado. Em 12/set, com um telefone e nada
        # mais, esta rota devolveu 9 pedidos com o `access_token` de cada um
        # — e o token abre o pedido com o endereço de casa. Sem prova, a tela
        # recebe só o convite para confirmar; os pedidos feitos NESTE aparelho
        # continuam aparecendo pelo token guardado localmente.
        if not telefone_comprovado(request, phone):
            return Response({'results': [], 'precisa_confirmar': True})

        orders = (
            StoreOrder.objects
            .filter(store=store, customer_phone__in=variants)
            .select_related('store')
            .prefetch_related('items__product', 'items__variant__product')
            .order_by('-created_at')[:50]
        )
        return Response({'results': _serialize_customer_orders(request, orders)})


class CustomerOrdersView(APIView):
    """
    Get orders for authenticated customer.
    Used by frontend to show order history.
    """
    permission_classes = [IsAuthenticated]
    
    def get(self, request):
        """Get orders for the authenticated user."""
        user = request.user
        
        if not user.is_authenticated:
            return Response(
                {'error': 'Autenticação necessária', 'results': []},
                status=status.HTTP_401_UNAUTHORIZED
            )
        
        # Get store filter
        store_slug = request.query_params.get('store')
        
        # Get orders where customer email or phone matches user
        orders = StoreOrder.objects.filter(
            customer=user
        ).select_related('store').prefetch_related('items__product', 'items__variant__product')
        
        if store_slug:
            orders = orders.filter(store__slug=store_slug)
        
        from django.db.models import Count
        orders = (
            orders
            .annotate(items_count=Count('items'))
            .order_by('-created_at')[:50]
        )

        return Response({'results': _serialize_customer_orders(request, orders)})


class CustomerOrderDetailView(APIView):
    """
    Get single order details for customer.
    Access requires one of:
    - Authenticated user who owns the order, or is staff/superuser
    - Valid ?token=<access_token> query param (customer self-service post-checkout)
    """
    from rest_framework.authentication import TokenAuthentication, SessionAuthentication
    authentication_classes = [TokenAuthentication, SessionAuthentication]
    permission_classes = []

    def get(self, request, order_id):
        """Get order details."""
        try:
            order = StoreOrder.objects.select_related('store').prefetch_related(
                'items__product', 'combo_items'
            ).get(id=order_id)

            token = request.query_params.get('token', '')
            user = request.user
            from apps.core.permissions import user_can_access_store
            from apps.core.services.customer_identity import CustomerIdentityService
            is_owner = (
                user.is_authenticated
                and (order.customer_id == user.id or user_can_access_store(user, order.store))
            )
            has_valid_token = bool(
                token and order.access_token
                and hmac.compare_digest(str(token).encode(), str(order.access_token).encode())
            )

            if not is_owner and not has_valid_token:
                return Response(
                    {'error': 'Acesso negado. Token inválido ou autenticação necessária.'},
                    status=status.HTTP_403_FORBIDDEN
                )
            
            # Escolhas de combo (salada/suco) ficam em StoreOrderComboItem,
            # ligadas à linha vendável — sem isso o cliente vê o combo sem sabores.
            combo_by_order_item = {
                combo.order_item_id: combo
                for combo in order.combo_items.all()
                if combo.order_item_id
            }

            def combo_selections(item):
                combo = combo_by_order_item.get(item.id)
                if combo is None:
                    return None
                display = combo.display_data if isinstance(combo.display_data, dict) else {}
                groups = []
                for group in (display.get('groups') or []):
                    if not isinstance(group, dict):
                        continue
                    selections = []
                    for sel in (group.get('items') or []):
                        if not isinstance(sel, dict):
                            continue
                        name = str(sel.get('product_name') or sel.get('variant_name') or '').strip()
                        if name:
                            selections.append({'name': name, 'quantity': sel.get('quantity') or 1})
                    if selections:
                        groups.append({
                            'group_name': str(group.get('group_name') or '').strip().rstrip(':'),
                            'items': selections,
                        })
                return groups or None

            items = []
            for item in order.items.all():
                items.append({
                    'id': str(item.id),
                    'product': str(item.product_id) if item.product_id else '',
                    'product_name': item.product_name,
                    'variant_name': item.variant_name,
                    'quantity': item.quantity,
                    'unit_price': float(item.unit_price),
                    'subtotal': float(item.subtotal),
                    'notes': item.notes,
                    'customizations': item.options,
                    'combo_selections': combo_selections(item),
                    'is_custom_salad': bool(
                        isinstance(item.options, dict)
                        and (
                            item.options.get('is_salad_builder')
                            or item.options.get('type') == 'custom_salad'
                        )
                    ),
                    'image_url': foto_do_item(item),
                })
            
            def _ts(dt):
                return dt.isoformat() if dt else None

            response_data = {
                'id': str(order.id),
                'order_number': order.order_number,
                'access_token': order.access_token,
                'store': {
                    'name': order.store.name,
                    'slug': order.store.slug,
                    'phone': order.store.phone,
                    'whatsapp_number': order.store.whatsapp_number,
                },
                # Não expor identidade-placeholder interna ({phone}@pastita.local,
                # cliente_...) como dado real do cliente (LGPD / CLAUDE.md).
                'customer_name': CustomerIdentityService.public_name(order.customer_name),
                'customer_email': CustomerIdentityService.public_email(order.customer_email),
                'customer_phone': order.customer_phone,
                'status': order.status,
                'payment_status': order.payment_status,
                'payment_method': order.payment_method,
                'subtotal': float(order.subtotal),
                'discount': float(order.discount),
                'tax': float(order.tax) if order.tax else 0,
                'delivery_fee': float(order.delivery_fee),
                'total': float(order.total),
                'delivery_method': order.delivery_method,
                'delivery_address': order.delivery_address,
                'delivery_notes': order.delivery_notes,
                'customer_notes': order.customer_notes,
                'scheduled_date': _ts(order.scheduled_date),
                'scheduled_time': order.scheduled_time or None,
                'tracking_code': order.tracking_code,
                'tracking_url': order.tracking_url or order.external_delivery_url,
                'carrier': order.carrier or order.external_delivery_provider,
                'delivery_quote': (order.metadata or {}).get('delivery_quote', {}),
                'loyalty_reward': (order.metadata or {}).get('loyalty_reward', {}),
                'items': items,
                'created_at': _ts(order.created_at),
                'updated_at': _ts(order.updated_at),
                'paid_at': _ts(order.paid_at),
                'confirmed_at': _ts(order.confirmed_at),
                'preparing_at': _ts(order.preparing_at),
                'ready_at': _ts(order.ready_at),
                'out_for_delivery_at': _ts(order.out_for_delivery_at),
                'shipped_at': _ts(order.shipped_at),
                'delivered_at': _ts(order.delivered_at),
                'picked_up_at': _ts(order.picked_up_at),
                'cancelled_at': _ts(order.cancelled_at),
            }

            if order.payment_method == 'pix':
                response_data['pix_code'] = order.pix_code or ''
                response_data['pix_qr_code'] = order.pix_qr_code or ''
                response_data['pix_expires_at'] = _ts(order.pix_expires_at)

            return Response(response_data)
        
        except StoreOrder.DoesNotExist:
            return Response(
                {'error': 'Pedido não encontrado'},
                status=status.HTTP_404_NOT_FOUND
            )


class OrderWhatsAppView(APIView):
    """
    Generate WhatsApp confirmation link for an order.
    """
    
    authentication_classes = []
    permission_classes = []
    
    def get(self, request, order_id):
        """Get WhatsApp link for order confirmation."""
        try:
            order = StoreOrder.objects.select_related('store').prefetch_related('items').get(id=order_id)

            # Get store WhatsApp number
            whatsapp_number = order.store.whatsapp_number or order.store.phone
            if not whatsapp_number:
                return Response(
                    {'error': 'Loja não possui WhatsApp configurado'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # DDI pela fonte única — ver comentário acima.
            from apps.core.utils import telefone_para_envio_e164
            clean_number = telefone_para_envio_e164(whatsapp_number)
            
            # Build message
            items_text = []
            for item in order.items.all():
                items_text.append(f"• {item.quantity}x {item.product_name}")
            
            message = f"""🛒 *Pedido #{order.order_number}*

{chr(10).join(items_text)}

💰 *Total:* R$ {order.total:.2f}
📦 *Entrega:* {order.get_delivery_method_display()}

Olá! Gostaria de confirmar meu pedido #{order.order_number}."""
            
            # URL encode message
            from urllib.parse import quote
            encoded_message = quote(message)
            
            whatsapp_url = f"https://wa.me/{clean_number}?text={encoded_message}"
            
            return Response({
                'whatsapp_url': whatsapp_url,
                'phone_number': clean_number,
                'message': message,
            })

        except StoreOrder.DoesNotExist:
            return Response(
                {'error': 'Pedido não encontrado'},
                status=status.HTTP_404_NOT_FOUND
            )


class OrderReceiptView(APIView):
    """
    Generate and return a PDF receipt for an order.

    Access control (any of):
    - Authenticated store owner / staff
    - Valid ?token=<access_token> query param (for customer self-service)

    GET /api/v1/stores/orders/<uuid>/receipt/
    GET /api/v1/stores/orders/<uuid>/receipt/?token=<access_token>
    """

    authentication_classes = []
    permission_classes = []

    def get(self, request, order_id):
        token = request.query_params.get("token")

        try:
            order = (
                StoreOrder.objects
                .select_related("store")
                .prefetch_related("items__product")
                .get(id=order_id)
            )
        except StoreOrder.DoesNotExist:
            return Response({"error": "Pedido não encontrado"}, status=status.HTTP_404_NOT_FOUND)

        # Authorization: token OR authenticated owner/staff
        user = request.user if request.user and request.user.is_authenticated else None
        if token:
            if not order.access_token or not hmac.compare_digest(
                str(order.access_token).encode(), str(token).encode()
            ):
                return Response({"error": "Token inválido"}, status=status.HTTP_403_FORBIDDEN)
        elif user:
            # is_staff NÃO concede acesso cross-tenant (só superuser).
            from apps.core.permissions import user_can_access_store
            if not user_can_access_store(user, order.store):
                return Response({"error": "Sem permissão"}, status=status.HTTP_403_FORBIDDEN)
        else:
            return Response(
                {"error": "Autenticação necessária ou token de pedido obrigatório"},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        try:
            from apps.stores.services.receipt_service import generate_order_receipt_pdf
            pdf_bytes = generate_order_receipt_pdf(order)
        except ImportError:
            return Response(
                {"error": "reportlab não instalado — execute pip install reportlab"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except Exception as exc:
            logger.exception("Failed to generate receipt for order %s: %s", order_id, exc)
            return Response({"error": "Erro ao gerar PDF"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        filename = f"recibo-{order.order_number}.pdf"
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="{filename}"'
        return response
