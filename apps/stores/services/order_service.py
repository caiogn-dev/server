"""
Order Service - Unified order management for all stores.
Handles order operations including creation, updates, status management, and notifications.
"""
import logging
from decimal import Decimal
from typing import Dict, Any, Optional, List
from django.db import transaction
from django.db.models import F, Q, Sum, Count, Avg
from django.utils import timezone
from datetime import timedelta

logger = logging.getLogger(__name__)


class OrderService:
    """Service for managing store orders."""

    def get_order_by_id(self, order_id: str):
        """Get an order by its ID."""
        from apps.stores.models import StoreOrder
        try:
            return StoreOrder.objects.select_related(
                'store', 'customer'
            ).prefetch_related(
                'items__product', 'combo_items__combo'
            ).get(id=order_id)
        except StoreOrder.DoesNotExist:
            return None

    def get_order_by_number(self, store, order_number: str):
        """Get an order by its order number within a store."""
        from apps.stores.models import StoreOrder
        try:
            return StoreOrder.objects.select_related(
                'store', 'customer'
            ).prefetch_related(
                'items__product', 'combo_items__combo'
            ).get(store=store, order_number=order_number)
        except StoreOrder.DoesNotExist:
            return None

    def get_order_by_access_token(self, access_token: str):
        """Get an order by its public access token."""
        from apps.stores.models import StoreOrder
        try:
            return StoreOrder.objects.select_related(
                'store', 'customer'
            ).prefetch_related(
                'items__product', 'combo_items__combo'
            ).get(access_token=access_token)
        except StoreOrder.DoesNotExist:
            return None

    def get_store_orders(
        self,
        store,
        status_filter: str = None,
        payment_status: str = None,
        date_from=None,
        date_to=None,
        limit: int = 50
    ):
        """Get orders for a store with optional filters."""
        from apps.stores.models import StoreOrder
        
        queryset = StoreOrder.objects.filter(store=store)
        
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        if payment_status:
            queryset = queryset.filter(payment_status=payment_status)
        if date_from:
            queryset = queryset.filter(created_at__gte=date_from)
        if date_to:
            queryset = queryset.filter(created_at__lte=date_to)
        
        return queryset.select_related(
            'customer'
        ).prefetch_related(
            'items__product'
        ).order_by('-created_at')[:limit]

    def get_customer_orders(self, store, customer_phone: str, limit: int = 20):
        """Get orders for a customer by phone number."""
        from apps.stores.models import StoreOrder
        
        return StoreOrder.objects.filter(
            store=store,
            customer_phone=customer_phone
        ).select_related(
            'customer'
        ).prefetch_related(
            'items__product'
        ).order_by('-created_at')[:limit]

    @transaction.atomic
    def update_status(
        self,
        order,
        new_status: str,
        notify_customer: bool = True,
        notes: str = None,
        motivo: str = '',
    ) -> Dict[str, Any]:
        """
        Update order status with validation and optional notification.

        `motivo` só vale para cancelamento: é o que o dono escolheu ao cancelar
        e vira `cancel_reason` (0 de 37 cancelados tinham motivo em 19/09).
        """
        from apps.stores.models import StoreOrder
        
        # Operational flow for restaurant delivery:
        # pending -> confirmed -> preparing -> out_for_delivery -> delivered
        # Legacy statuses remain readable for backwards compatibility.
        #
        # Avançar pulando etapa é permitido: o Kanban deixa arrastar de "Novos"
        # direto para "Em preparo", e o serviço recusava 14% das mudanças do
        # painel (medido 28/09–05/10). A trava do PIX não pago fica na view.
        # Voltar continua proibido — o cliente já recebeu o aviso da etapa.
        _avancos = ['confirmed', 'preparing', 'ready', 'out_for_delivery', 'delivered', 'cancelled']
        valid_transitions = {
            'pending':          _avancos,
            'processing':       _avancos,
            'paid':             _avancos,
            'confirmed':        ['preparing', 'ready', 'out_for_delivery', 'delivered', 'cancelled'],
            'preparing':        ['ready', 'out_for_delivery', 'delivered', 'cancelled'],
            'ready':            ['out_for_delivery', 'delivered', 'cancelled'],
            'out_for_delivery': ['delivered', 'cancelled'],
            'shipped':          ['out_for_delivery', 'delivered', 'cancelled'],
            # Entregue pode ser cancelado (dono, 06/10): cliente devolveu,
            # pedido lançado errado. O cashback ganho sai em `_encerrar_cancelado`.
            'delivered':        ['completed', 'cancelled'],
            'completed':        ['cancelled'],
            'cancelled':        ['refunded'],
            'refunded':         [],
            'failed':           ['cancelled'],
        }
        
        current_status = order.status
        allowed = valid_transitions.get(current_status, [])
        
        if new_status not in allowed and new_status != current_status:
            rotulos = dict(StoreOrder.OrderStatus.choices)
            return {
                'success': False,
                'error': (
                    f'O pedido está "{rotulos.get(current_status, current_status)}" '
                    f'e não pode ir para "{rotulos.get(new_status, new_status)}".'
                ),
                'allowed_transitions': allowed
            }
        
        old_status = order.status

        # Pulou a confirmação: carimba, senão o SLA de aceite fica sem início.
        if (
            old_status in ('pending', 'processing', 'paid')
            and new_status not in ('confirmed', 'cancelled')
            and not order.confirmed_at
        ):
            order.confirmed_at = timezone.now()

        if notes:
            order.notes = (
                f"{getattr(order, 'notes', '') or ''}\n\n[{timezone.now().isoformat()}] "
                f"Status: {new_status} - {notes}"
            ).strip()

        # Delega ao model em vez de reescrever. É lá que mora a regra que faz
        # a venda em dinheiro virar receita ao ser entregue — e reescrever os
        # timestamps aqui era o que deixava R$ 306,00 entregues em mãos fora
        # do faturamento (CE-2607316642 e KER2608076764, medidos em 14/08).
        #
        # `notify=False`: a notificação do cliente é decidida abaixo por este
        # serviço, e deixar os dois notificarem manda mensagem repetida.
        order.update_status(new_status, notify=False)

        # O painel cancela pelo dropdown de status, não só pelo botão de cancelar
        # — os dois caminhos precisam liquidar o pagamento.
        if new_status == 'cancelled':
            if motivo:
                order.cancel_reason = str(motivo).strip()[:140]
                order.save(update_fields=['cancel_reason', 'updated_at'])
            # O botão "Cancelar" da tela de detalhe do painel vem por aqui, não
            # pelo `/cancel/`. Estoque só na primeira transição: repetir o status
            # ou estornar depois não devolve de novo.
            if old_status not in ('cancelled', 'refunded', *self._JA_SAIU):
                from .checkout_service import CheckoutService
                CheckoutService._restore_stock(order)
            self._encerrar_cancelado(order)

        # Trigger webhook
        from .webhook_service import webhook_service
        webhook_service.trigger_webhooks(order.store, 'order.status_changed', {
            'order_id': str(order.id),
            'order_number': order.order_number,
            'old_status': old_status,
            'new_status': new_status,
            'customer_phone': order.customer_phone,
        })
        
        # NOTE: WhatsApp notification is handled by the post_save signal in
        # apps.automation.signals (notify_order_status_change Celery task).
        # Do NOT call automation_service here — that would send the message twice.
        logger.info(f"Order {order.order_number} status updated: {old_status} -> {new_status}")

        # Pedido da 99Food: o que o painel fez volta para a 99 (pronto,
        # entregue, cancelado). Fora da transação e na fila: a 99 lenta não
        # pode travar o quadro.
        if order.source == '99food' and new_status != old_status:
            from apps.stores.services.pedidos_da_99 import avisar_status_depois
            pk, motivo_99 = order.pk, motivo or ''
            transaction.on_commit(lambda: avisar_status_depois(pk, new_status, motivo_99))
        if order.source == 'ifood' and new_status != old_status:
            from apps.stores.services.pedidos_do_ifood import avisar_status_depois as avisar_ifood
            pk_if, motivo_if = order.pk, motivo or ''
            transaction.on_commit(lambda: avisar_ifood(pk_if, new_status, motivo_if))

        # Fidelidade: credita itens qualificados quando o pedido se torna elegível
        # (idempotente por pedido — unique(order, kind) na transação)
        if new_status in ('paid', 'delivered', 'completed'):
            try:
                from apps.stores.services.loyalty_service import LoyaltyService
                LoyaltyService.credit_order(order)
            except Exception:
                logger.warning('Falha ao creditar fidelidade do pedido %s', order.id, exc_info=True)

            # Cashback: crédito da compra + crédito de indicação (dono do cupom).
            # Chaveado por TELEFONE, então funciona no pedido de convidado —
            # que a fidelidade acima, presa a `user`, nunca creditou.
            from apps.stores.services.cashback_service import CashbackService
            CashbackService.credit_order(order)
        
        return {
            'success': True,
            'order_id': str(order.id),
            'old_status': old_status,
            'new_status': new_status
        }


    def cancel_order(
        self,
        order,
        reason: str = None,
        refund: bool = False,
        restore_stock: bool = True,
        notify_customer: bool = False,
    ) -> Dict[str, Any]:
        """Cancel an order with optional refund and stock restoration."""
        from apps.stores.models import StoreOrder
        
        if order.status == 'cancelled':
            return {
                'success': False,
                'error': 'O pedido já está cancelado.'
            }
        
        # Entregue também se cancela (dono, 06/10) — mas a comida já saiu:
        # o estoque não volta.
        if order.status in self._JA_SAIU:
            restore_stock = False


        # Update status
        order.status = 'cancelled'
        order.cancelled_at = timezone.now()
        
        if reason:
            order.internal_notes = f"{order.internal_notes}\n\nMotivo do cancelamento: {reason}".strip()
            order.cancel_reason = str(reason)[:140]

        order.save()

        if order.source == '99food':
            from apps.stores.services.pedidos_da_99 import avisar_status_depois
            pk, motivo_99 = order.pk, reason or ''
            transaction.on_commit(lambda: avisar_status_depois(pk, 'cancelled', motivo_99))
        if order.source == 'ifood':
            from apps.stores.services.pedidos_do_ifood import avisar_status_depois as avisar_ifood
            pk_if, motivo_if = order.pk, reason or ''
            transaction.on_commit(lambda: avisar_ifood(pk_if, 'cancelled', motivo_if))

        # Mesma devolução do webhook (`CheckoutService._restore_stock`). A trava
        # de "só uma vez" é o retorno antecipado de pedido já cancelado, acima.
        if restore_stock:
            from .checkout_service import CheckoutService
            CheckoutService._restore_stock(order)
        
        # Handle refund if requested
        refund_result = None
        if refund and order.payment_status == 'paid':
            refund_result = self._process_refund(order)

        # Depois do estorno: se ele deu certo o pagamento já é 'refunded' e fica
        # como está; senão o pedido cancelado não pode continuar 'paid'.
        self._encerrar_cancelado(order)

        # Trigger webhook
        from .webhook_service import webhook_service
        webhook_service.trigger_webhooks(order.store, 'order.cancelled', {
            'order_id': str(order.id),
            'order_number': order.order_number,
            'reason': reason,
            'refunded': refund_result.get('success') if refund_result else False,
        })
        
        # Aviso ao cliente: NÃO mandar daqui. O `order.save()` acima já dispara o
        # post_save → `notify_order_status_change`, que tem trava por
        # pedido+status e respeita `suppress_notifications`. Mandar também por
        # `_send_status_notification` fazia "Pedido Cancelado" chegar duas vezes
        # no mesmo segundo (9 casos em 14 dias, medido em 14/set). Mesma lição
        # do `update_status` acima. `notify_customer` fica na assinatura por
        # compatibilidade com quem chama.

        logger.info(f"Order {order.order_number} cancelled. Reason: {reason}")

        return {
            'success': True,
            'order_id': str(order.id),
            'order_number': order.order_number,
            'stock_restored': restore_stock,
            'refund': refund_result
        }

    # Pagamentos que já são um desfecho final e não podem ser sobrescritos ao
    # cancelar: quem estornou de verdade precisa continuar aparecendo como
    # estorno na conciliação com o gateway.
    _PAGAMENTO_FINAL = ('refunded', 'partially_refunded', 'cancelled')

    # Pedido que já saiu da loja: cancelar não devolve estoque.
    _JA_SAIU = ('delivered', 'picked_up', 'completed')

    def _encerrar_cancelado(self, order) -> None:
        """O que todo cancelamento precisa fazer, venha do botão ou do dropdown.

        Pagamento liquidado, vaga do cupom e saldo gasto devolvidos. Antes só o webhook do MP
        devolvia o cupom: 4 vendas em dinheiro canceladas pelo painel ficaram
        com a vaga presa (medido em 15/set). `_release_coupon` é idempotente
        por `metadata['coupon_released']`.
        """
        from .cashback_service import CashbackService
        from .checkout_service import CheckoutService
        self._liquidar_pagamento_do_cancelado(order)
        CheckoutService._release_coupon(order)
        # O saldo que o cliente gastou no pedido volta para ele. Sem isto a
        # carteira pré-paga perdia dinheiro a cada cancelamento feito pela loja.
        CashbackService.devolver_resgate(order)
        # E o cashback que o pedido GEROU sai: compra que não existiu não dá
        # bônus (dono, 06/10).
        CashbackService.estornar_credito_do_pedido(order)
        # Idem para o brinde de fidelidade trocado neste pedido.
        from .loyalty_service import LoyaltyService
        LoyaltyService.devolver_resgate(order)
        # E as saladas do plano gastas neste pedido voltam para o plano.
        from .plano_de_saladas import PlanoDeSaladas
        PlanoDeSaladas.devolver(order)

    def _liquidar_pagamento_do_cancelado(self, order) -> None:
        """Ao cancelar, o pagamento deixa de estar 'paid' ou 'pending'.

        Sem isto a venda de balcão cancelada continuava `payment_status='paid'`
        e entrava no faturamento de toda tela que soma por pagamento — e a
        pendente continuava contando em 'a receber'.
        """
        if order.payment_status in self._PAGAMENTO_FINAL:
            return
        order.payment_status = 'cancelled'
        order.save(update_fields=['payment_status'])

    def _process_refund(self, order) -> Dict[str, Any]:
        """Process refund for a cancelled order."""
        try:
            from .payment_service import get_payment_service
            
            payment_service = get_payment_service()
            if payment_service and order.payment_id:
                result = payment_service.refund_payment(order.payment_id)
                if result.get('success'):
                    order.payment_status = 'refunded'
                    order.refunded_at = timezone.now()
                    order.save(update_fields=['payment_status', 'refunded_at'])
                return result
            return {'success': False, 'error': 'No payment service configured'}
        except Exception as e:
            logger.error(f"Refund error for order {order.order_number}: {e}")
            return {'success': False, 'error': str(e)}

    def get_order_statistics(self, store, period_days: int = 30) -> Dict[str, Any]:
        """Get order statistics for a store."""
        from apps.stores.models import StoreOrder
        from django.db.models.functions import TruncDate
        
        now = timezone.now()
        period_start = now - timedelta(days=period_days)
        
        orders = StoreOrder.objects.filter(
            store=store,
            created_at__gte=period_start
        )
        
        from apps.stores.metrics import apenas_receita, media_de_venda, soma_de_venda

        total_orders = orders.count()
        # `payment_status='paid'` sozinho contava venda cancelada depois do
        # pagamento e pedido de teste do dono como faturamento.
        de_receita = apenas_receita(orders)
        # Sem frete: frete é repasse ao entregador, não venda.
        total_revenue = de_receita.aggregate(total=soma_de_venda())['total'] or Decimal('0.00')
        avg_order_value = de_receita.aggregate(avg=media_de_venda())['avg'] or Decimal('0.00')
        
        # Orders by status
        by_status = orders.values('status').annotate(count=Count('id'))
        
        # Orders by payment status
        by_payment = orders.values('payment_status').annotate(count=Count('id'))
        
        # Daily orders — contagem operacional (tudo) + receita pelo núcleo.
        daily = orders.annotate(
            date=TruncDate('created_at')
        ).values('date').annotate(
            count=Count('id'),
            revenue=soma_de_venda(filter=Q(id__in=de_receita.values('id'))),
        ).order_by('date')
        
        return {
            'period_days': period_days,
            'total_orders': total_orders,
            'total_revenue': float(total_revenue),
            'average_order_value': float(avg_order_value),
            'by_status': {item['status']: item['count'] for item in by_status},
            'by_payment_status': {item['payment_status']: item['count'] for item in by_payment},
            'daily': [
                {
                    'date': item['date'].isoformat() if item['date'] else None,
                    'count': item['count'],
                    'revenue': float(item['revenue'] or 0)
                }
                for item in daily
            ]
        }

    def search_orders(
        self,
        store,
        query: str,
        limit: int = 20
    ):
        """Search orders by number, customer name, email, or phone."""
        from apps.stores.models import StoreOrder
        
        return StoreOrder.objects.filter(
            store=store
        ).filter(
            Q(order_number__icontains=query) |
            Q(customer_name__icontains=query) |
            Q(customer_email__icontains=query) |
            Q(customer_phone__icontains=query)
        ).select_related(
            'customer'
        ).order_by('-created_at')[:limit]

    def get_pending_orders(self, store, include_preparing: bool = True):
        """Get orders that need attention (pending, confirmed, preparing)."""
        from apps.stores.models import StoreOrder
        
        statuses = ['pending', 'confirmed']
        if include_preparing:
            statuses.append('preparing')
        
        return StoreOrder.objects.filter(
            store=store,
            status__in=statuses
        ).select_related(
            'customer'
        ).prefetch_related(
            'items__product'
        ).order_by('created_at')

    @transaction.atomic
    def bulk_update_status(
        self,
        orders,
        new_status: str,
        notify_customers: bool = False
    ) -> Dict[str, Any]:
        """Update status for multiple orders at once."""
        results = []
        for order in orders:
            result = self.update_status(order, new_status, notify_customers)
            results.append({
                'order_id': str(order.id),
                'order_number': order.order_number,
                **result
            })
        
        success_count = sum(1 for r in results if r.get('success'))
        
        return {
            'total': len(results),
            'success': success_count,
            'failed': len(results) - success_count,
            'results': results
        }

    def generate_order_summary(self, order) -> str:
        """Generate a text summary of an order for notifications."""
        lines = [
            f"📦 Pedido #{order.order_number}",
            f"👤 Cliente: {order.customer_name}",
            f"📱 Telefone: {order.customer_phone}",
            "",
            "📝 Itens:",
        ]
        
        for item in order.items.all():
            lines.append(f"  • {item.quantity}x {item.product_name} - R$ {item.subtotal:.2f}")
        
        for combo_item in order.combo_items.all():
            if getattr(combo_item, 'order_item_id', None):
                continue
            combo_name = combo_item.combo.name if combo_item.combo else combo_item.display_data.get('combo_name', 'Combo')
            lines.append(f"  • {combo_item.quantity}x {combo_name} - R$ {combo_item.subtotal:.2f}")
        
        lines.extend([
            "",
            f"💰 Subtotal: R$ {order.subtotal:.2f}",
        ])
        
        if order.discount > 0:
            lines.append(f"🏷️ Desconto: -R$ {order.discount:.2f}")
        
        if order.delivery_fee > 0:
            lines.append(f"🚗 Entrega: R$ {order.delivery_fee:.2f}")
        
        lines.append(f"💵 Total: R$ {order.total:.2f}")
        
        if order.delivery_method == 'delivery':
            lines.extend([
                "",
                "📍 Endereço de entrega:",
                f"  {order.delivery_address.get('street', '')}",
                f"  {order.delivery_address.get('neighborhood', '')}",
            ])
        
        return "\n".join(lines)


# Singleton instance
order_service = OrderService()
