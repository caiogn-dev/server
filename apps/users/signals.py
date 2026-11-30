"""
Signals para sincronização automática de UnifiedUser.

NÃO ALTERA modelos existentes - apenas cria/atualiza UnifiedUser.
"""
import logging
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.db.models import Sum, Count
from apps.core.utils import normalize_phone_number

from .models import UnifiedUser, UnifiedUserActivity

logger = logging.getLogger(__name__)


def _phone_candidates(phone: str) -> list[str]:
    digits = ''.join(ch for ch in str(phone or '') if ch.isdigit())
    if not digits:
        return []

    # Uma fonte só: as mesmas variantes do model, que incluem o nono dígito.
    from apps.users.models import UnifiedUser
    return UnifiedUser._phone_candidates(phone)


@receiver(post_save, sender='conversations.Conversation')
def sync_conversation_to_unified_user(sender, instance, created, **kwargs):
    """
    Quando uma conversa é criada/atualizada, sincroniza com UnifiedUser.
    Usa UnifiedUser.resolve() para nunca criar duplicatas.
    """
    if not instance.phone_number:
        return

    try:
        from apps.core.services.customer_identity import CustomerIdentityService as CIS
        nome_wa = CIS.clean_name(instance.contact_name or "")
        user, user_created = UnifiedUser.resolve(
            phone=instance.phone_number,
            name=nome_wa,
        )

        # Trava de segurança: se o UnifiedUser ainda está placeholder e o WhatsApp
        # trouxe um nome real, adota — e espelha no auth.User (o CRM lê first/last).
        if nome_wa and CIS.is_placeholder_name(user.name or ''):
            user.name = nome_wa
            user.save(update_fields=['name'])
        if nome_wa and user.django_user_id:
            du = user.django_user
            # Placeholder mora no first_name ("Desconhecido"); a string cheia
            # "Desconhecido Nasche" não casa is_placeholder_name exato.
            if not du.first_name or CIS.is_placeholder_name(du.first_name):
                du.first_name, du.last_name = CIS.split_name(nome_wa)
                du.save(update_fields=['first_name', 'last_name'])

        if created and user_created:
            UnifiedUserActivity.objects.create(
                user=user,
                activity_type=UnifiedUserActivity.ActivityType.WHATSAPP_MESSAGE,
                description=f'Conversa iniciada: {instance.id}',
                metadata={'conversation_id': str(instance.id)}
            )

        logger.info("[UnifiedUser] Synced conversation %s → user %s (created=%s)", instance.id, user.id, user_created)

    except Exception as e:
        logger.error("[UnifiedUser] Error syncing conversation %s: %s", instance.id, e)


@receiver(post_save, sender='whatsapp.Message')
def sync_whatsapp_message_to_activity(sender, instance, created, **kwargs):
    """Registra atividade quando mensagem é recebida."""
    if not created or not instance.conversation:
        return

    try:
        phone = instance.conversation.phone_number
        user = UnifiedUser.objects.filter(phone_number__in=_phone_candidates(phone)).first()

        if user:
            UnifiedUserActivity.objects.create(
                user=user,
                activity_type=UnifiedUserActivity.ActivityType.WHATSAPP_MESSAGE,
                description=f'Mensagem {instance.direction}',
                metadata={
                    'message_id': str(instance.id),
                    'direction': instance.direction,
                    'message_type': instance.message_type,
                }
            )
            user.save(update_fields=['last_seen_at'])

    except Exception as e:
        logger.error(f"[UnifiedUser] Error logging message activity: {e}")


def _adotar_nome_do_site(user, order):
    """Nome digitado no SITE prevalece sobre o do perfil do WhatsApp.

    30/11 (Cê): o nome do perfil do WhatsApp virou o cadastro; no site a cliente
    digita o nome completo. Dono: o do WhatsApp é o que o cliente pôs lá
    (às vezes nem é o nome), o do site é o verdadeiro. Só `source='web'`: bot,
    painel, iFood e 99 trazem nome de outra origem. Nunca levanta — nome é
    acessório do pedido.
    """
    try:
        if (order.source or '') != 'web':
            return
        from apps.core.services.customer_identity import CustomerIdentityService as CIS
        nome = CIS.clean_name(order.customer_name or '')
        if not nome or CIS.is_placeholder_name(nome):
            return
        if user.name != nome:
            user.name = nome
            user.save(update_fields=['name'])
        du = user.django_user
        if du and not du.is_staff and not du.is_superuser:
            primeiro, resto = CIS.split_name(nome)
            if (du.first_name, du.last_name) != (primeiro, resto):
                du.first_name, du.last_name = primeiro, resto
                du.save(update_fields=['first_name', 'last_name'])
    except Exception as exc:  # pragma: no cover - rede de segurança
        logger.warning('Nome do site não adotado no pedido %s: %s', getattr(order, 'id', '?'), exc)


@receiver(post_save, sender='stores.StoreOrder')
def sync_store_order_to_unified_user(sender, instance, created, **kwargs):
    """
    Quando um pedido é criado ou atualizado, sincroniza estatísticas no UnifiedUser.
    Atualiza: total_orders, total_spent, last_order_at.
    Usa o phone do pedido para encontrar o UnifiedUser correspondente.
    """
    phone = (instance.customer_phone or '').strip()
    if not phone:
        return

    try:
        normalized = normalize_phone_number(phone)
        if not normalized:
            return

        phone_candidates = _phone_candidates(phone)

        # Tenta encontrar UnifiedUser por telefone normalizado/variações
        user = (
            UnifiedUser.objects.filter(phone_number__in=phone_candidates).first()
        )

        if not user:
            return

        # O endereço do pedido alimenta o caderno do cliente. Fica aqui, e não
        # no checkout, porque existem TRÊS implementações de criação de pedido
        # neste repo — corrigir numa só deixaria o bug vivo nas outras duas.
        # Sem isto, o PDV mostrava cliente conhecido sem endereço enquanto o
        # bot achava o mesmo endereço sem dificuldade: o bot lê o último
        # pedido, o PDV lê `UserAddress`.
        from apps.users.caderno_de_enderecos import (
            guardar_endereco_do_pedido,
        )
        guardar_endereco_do_pedido(instance)

        if created:
            _adotar_nome_do_site(user, instance)

        # Recalcula os totais a partir de todos os pedidos deste telefone
        from apps.stores.models import StoreOrder
        # `total_spent` é quanto o cliente REALMENTE gastou: somar tudo
        # incluía pedido cancelado e não pago, e o painel mostrava um valor
        # que o cliente nunca desembolsou.
        from apps.stores.metrics import apenas_receita, soma_de_venda

        _pedidos = StoreOrder.objects.filter(customer_phone__in=phone_candidates)
        stats = _pedidos.aggregate(total_orders=Count('id'))
        # Sem frete: o frete foi para o entregador, não para a loja.
        stats['total_spent'] = apenas_receita(_pedidos).aggregate(
            t=soma_de_venda(),
        )['t']

        last_order = StoreOrder.objects.filter(
            customer_phone__in=phone_candidates,
        ).order_by('-created_at').values_list('created_at', flat=True).first()

        update_fields = []

        new_total_orders = stats['total_orders'] or 0
        if user.total_orders != new_total_orders:
            user.total_orders = new_total_orders
            update_fields.append('total_orders')

        new_total_spent = stats['total_spent'] or 0
        if user.total_spent != new_total_spent:
            user.total_spent = new_total_spent
            update_fields.append('total_spent')

        if last_order and user.last_order_at != last_order:
            user.last_order_at = last_order
            update_fields.append('last_order_at')

        if update_fields:
            update_fields.append('last_seen_at')
            user.save(update_fields=update_fields)
            logger.info(f"[UnifiedUser] Updated order stats for {phone}: orders={new_total_orders}, spent={new_total_spent}")

        if created:
            UnifiedUserActivity.objects.create(
                user=user,
                activity_type=UnifiedUserActivity.ActivityType.SITE_ORDER,
                description=f'Pedido #{instance.id}',
                metadata={
                    'order_id': str(instance.id),
                    'store': str(instance.store_id),
                    'total': str(instance.total),
                }
            )

    except Exception as e:
        logger.error(f"[UnifiedUser] Error syncing StoreOrder {instance.id}: {e}")
