"""
WhatsApp Celery tasks.
"""
import logging
import time
import datetime as _dt
from celery import shared_task
from django.utils import timezone
from django.conf import settings
import redis

logger = logging.getLogger(__name__)

# Redis client for distributed locking
def get_redis_client():
    """Get Redis client for locking."""
    try:
        return redis.from_url(settings.CELERY_BROKER_URL)
    except Exception:
        return None

def acquire_lock(lock_name, timeout=60):
    """Acquire a distributed lock using Redis.

    Sem Redis o lock LIBERA em vez de explodir. `redis.from_url()` é preguiçoso
    — não conecta, só monta o cliente —, então o try/except do get_redis_client
    nunca via erro nenhum e a falha real estourava aqui, subia pela pilha e
    derrubava process_webhook_event. Um soluço do Redis não deixava o lock
    aberto: deixava TODA mensagem recebida sem processamento.

    O trade-off é explícito: liberando, duas execuções simultâneas do mesmo
    evento passam a ser possíveis. Processar duas vezes é ruim; não processar é
    pior, e a idempotência do WebhookEvent ainda protege.
    """
    client = get_redis_client()
    if not client:
        return True  # No Redis, no lock

    try:
        # Try to acquire lock with NX (only if not exists)
        return client.set(lock_name, "1", nx=True, ex=timeout)
    except Exception as exc:
        logger.warning(
            "Redis indisponível ao pegar o lock %s — seguindo sem lock: %s",
            lock_name, exc,
        )
        return True

def release_lock(lock_name):
    """Release a distributed lock.

    Roda em finally: se levantar, mascara o erro original do bloco try.
    """
    client = get_redis_client()
    if not client:
        return
    try:
        client.delete(lock_name)
    except Exception as exc:
        logger.warning(
            "Redis indisponível ao soltar o lock %s (ele expira sozinho): %s",
            lock_name, exc,
        )


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def process_webhook_event(self, event_id: str):
    """Process a webhook event asynchronously."""
    from ..models import WebhookEvent
    from ..services import WebhookService
    from ..repositories import WebhookEventRepository
    
    webhook_repo = WebhookEventRepository()
    lock_name = f"process_webhook_event:{event_id}"

    if not acquire_lock(lock_name, timeout=180):
        logger.info(f"Webhook event {event_id} is already being processed by another worker")
        return
    
    event = None

    try:
        event = webhook_repo.get_by_id(event_id)
        if not event:
            logger.error(f"Webhook event not found: {event_id}")
            return
        
        if event.processing_status in [
            WebhookEvent.ProcessingStatus.COMPLETED,
            WebhookEvent.ProcessingStatus.DUPLICATE
        ]:
            logger.info(f"Event already processed: {event_id}")
            return
        
        if event.processing_status == WebhookEvent.ProcessingStatus.PROCESSING:
            logger.info(f"Event is already processing: {event_id}")
            return
        
        service = WebhookService()
        service.process_event(event, post_process_inbound=True)
        
        logger.info(f"Webhook event processed: {event_id}")
        
    except Exception as e:
        logger.error(f"Error processing webhook event {event_id}: {str(e)}")
        if event is not None:
            try:
                webhook_repo.mark_as_failed(event, str(e))
            except Exception:
                logger.error("Failed to mark webhook event as failed", exc_info=True)
        raise self.retry(exc=e)
    finally:
        release_lock(lock_name)


def resposta_e_falha_da_ia(texto) -> bool:
    """O que voltou do agente é o aviso de erro, e não uma resposta?

    O grafo captura o erro do modelo por dentro e devolve
    `MENSAGEM_DE_ERRO_DO_LLM` como se fosse resposta normal — então o
    `except` de `send_agent_response` nunca era alcançado e o cliente recebia
    a desculpa. Reconhecer o texto é o que liga a falha ao caminho que o dono
    decidiu em 17/set: passa para o atendente.
    """
    from apps.agents.avisos import e_aviso_de_falha

    return e_aviso_de_falha(texto)


def _passar_para_atendente_por_falha_da_ia(message, erro):
    """A IA não respondeu: cala o bot, passa para humano e avisa o painel.

    Best-effort em cada passo — a falha da IA já aconteceu, e um erro aqui só
    esconderia do atendente que tem cliente esperando.
    """
    from apps.conversations.services.atendimento_humano import assumir_atendimento

    try:
        from apps.whatsapp.repositories import MessageRepository
        MessageRepository().mark_as_processed_by_agent(message)
    except Exception:
        logger.warning("Failed to mark message after agent failure", exc_info=True)

    conversa = message.conversation
    if conversa is None:
        return
    assumir_atendimento(conversa, origem='falha_da_ia')

    try:
        from apps.handover.models import (
            HandoverRequest, HandoverRequestStatus, notify_handover_request,
        )
        pedido = HandoverRequest.objects.create(
            conversation=conversa,
            reason=(
                'A IA não conseguiu responder esta mensagem '
                f'({type(erro).__name__}). O cliente está esperando — responda por aqui.'
            ),
            priority='high',
            status=HandoverRequestStatus.PENDING,
        )
        notify_handover_request(pedido)
    except Exception:
        logger.error("Failed to notify panel after agent failure", exc_info=True)


@shared_task(bind=True, max_retries=3, default_retry_delay=30)
def process_message_with_agent(self, message_id: str):
    """Process a message with AI Agent (Langchain)."""
    from ..models import Message
    from ..repositories import MessageRepository
    from apps.agents.services import AgentService
    from apps.automation.services.context_service import AutomationContextService
    
    message_repo = MessageRepository()
    
    # Acquire distributed lock to prevent duplicate processing
    lock_name = f"process_message_with_agent:{message_id}"
    if not acquire_lock(lock_name, timeout=120):
        logger.info(f"Message {message_id} is already being processed by another worker")
        return
    
    try:
        message = message_repo.get_by_id(message_id)
        if not message:
            logger.error(f"Message not found: {message_id}")
            return
        
        if message.processed_by_agent:
            logger.info(f"Message already processed by AI Agent: {message_id}")
            return
        
        account = message.account
        context = AutomationContextService.resolve(
            account=account,
            conversation=message.conversation,
            create_profile=False,
        )
        agent = AutomationContextService.get_default_agent(context=context)

        if not agent:
            logger.info(f"No canonical AI Agent configured for message: {message_id}")
            return

        if message.conversation and message.conversation.mode == 'human':
            logger.info(f"Conversation in human mode, skipping AI Agent: {message_id}")
            return

        if not AutomationContextService.is_ai_enabled(
            context=context,
            conversation=message.conversation,
        ):
            logger.info(f"AI Agent disabled for message: {message_id}")
            return

        response_text = None
        
        try:
            # Use AgentService static method directly with timeout protection
            logger.info(f"Calling AgentService for message: {message_id}")
            result = AgentService.get_agent_response(
                agent_id=str(agent.id),
                message=message.text_body or '',
                session_id=str(message.conversation.id) if message.conversation else None,
                phone_number=message.from_number,
                conversation_id=str(message.conversation.id) if message.conversation else None
            )
            
            response_text = result.get('response', '')
            order_created = result.get('order_created')
            whatsapp_response = result.get('whatsapp_response') or {}
            logger.info(f"Agent returned response of length {len(response_text) if response_text else 0} for message: {message_id}")
            
        except Exception as agent_error:
            logger.error(f"AgentService error for message {message_id}: {str(agent_error)}", exc_info=True)
            # A IA falhou: o cliente NÃO recebe "desculpe, pode repetir?" — isso
            # pede para repetir algo que ninguém vai responder. A conversa vai
            # para o atendente e o painel é avisado (decisão do dono, 17/set,
            # depois de o Francisco receber dois "desculpe" em 4 minutos).
            _passar_para_atendente_por_falha_da_ia(message, agent_error)
            return

        # A desculpa do LLM não é resposta: é falha com outra roupa. Sem esta
        # checagem ela seguia como resposta normal e o cliente recebia "tive um
        # probleminha" — 60 vezes em 30 dias, com a chave do modelo em 403.
        if resposta_e_falha_da_ia(response_text):
            logger.warning(
                'Agente devolveu o aviso de erro do LLM; passando para atendente: %s',
                message_id,
            )
            _passar_para_atendente_por_falha_da_ia(message, 'aviso de erro do LLM')
            return

        # Send response if we have one
        if response_text:
            try:
                message.refresh_from_db(fields=['processed_by_agent'])
                if message.processed_by_agent:
                    logger.info("Agent response suppressed; message already claimed: %s", message_id)
                    return
                # A chamada à IA pode levar minutos. Se um atendente assumiu
                # nesse meio-tempo, a resposta da IA não sai por cima dele —
                # 17/set: o atendente respondeu às 10:57 e o bot falou às 11:00.
                if message.conversation_id:
                    from apps.conversations.models import Conversation
                    modo_agora = (
                        Conversation.objects
                        .filter(pk=message.conversation_id)
                        .values_list('mode', flat=True)
                        .first()
                    )
                    if modo_agora == Conversation.ConversationMode.HUMAN:
                        logger.info(
                            "Agent response suppressed; human took over while waiting: %s",
                            message_id,
                        )
                        return
                try:
                    message_repo.mark_as_processed_by_agent(message)
                except Exception as mark_error:
                    logger.warning(f"Failed to mark message as processed: {str(mark_error)}")
                send_agent_response.delay(
                    str(account.id),
                    message.from_number,
                    response_text,
                    str(message.whatsapp_message_id),
                    'ai_agent',
                    whatsapp_response,
                )
                logger.info(f"Response queued for sending: {message_id}")
            except Exception as send_error:
                logger.error(f"Failed to queue response for message {message_id}: {str(send_error)}")
                # Try one more time with basic fallback
                try:
                    send_agent_response.delay(
                        str(account.id),
                        message.from_number,
                        "Obrigado pela mensagem! Em breve retornaremos.",
                        None,
                        'ai_agent_error_fallback',
                        {},
                    )
                except Exception:
                    logger.exception(
                        "Falha ao enviar mensagem de fallback do agente (message_id=%s)",
                        message_id,
                    )
        else:
            logger.warning(f"No response text generated for message: {message_id}")
        
        logger.info(f"Message processing completed: {message_id}")
        
    except Exception as e:
        logger.error(f"Error processing message with AI Agent {message_id}: {str(e)}")
        raise self.retry(exc=e)
    finally:
        # Always release the lock
        release_lock(lock_name)


def _atendente_assumiu_depois_da_mensagem(account_id: str, reply_to: str) -> bool:
    """True quando a conversa virou humana DEPOIS de chegar a mensagem respondida.

    19/10, Mavi: "eu já pedi" chegou às 15:51:04,2 com a conversa no bot; a
    atendente respondeu pelo celular às 15:51:04,5 (conversa vira humana); o
    LLM terminou às 15:51:44 e a resposta saiu por cima dela. O modo humano
    era olhado só na entrada.

    Conversa que JÁ era humana quando a mensagem chegou não entra aqui: se o
    bot está respondendo, foi a triagem da entrada que liberou (botão do
    próprio bot, localização com checkout esperando).
    """
    from ..models import Message

    try:
        entrada = Message.objects.filter(
            account_id=account_id, whatsapp_message_id=reply_to,
        ).select_related('conversation').first()
        conversa = entrada.conversation if entrada else None
        if conversa is None or conversa.mode != 'human':
            return False
        handover = getattr(conversa, 'handover', None)
        assumiu_em = getattr(handover, 'last_transfer_at', None)
        return bool(assumiu_em and assumiu_em > entrada.created_at)
    except Exception:
        # Na dúvida, a regra de antes: responde. Calar o bot por erro de
        # consulta seria pior que o atropelo que esta guarda evita.
        logger.warning('Falha ao checar atendente na saída (reply_to=%s)', reply_to, exc_info=True)
        return False


@shared_task(bind=True, max_retries=3, default_retry_delay=30)
def send_agent_response(
    self,
    account_id: str,
    to: str,
    response_text: str,
    reply_to: str = None,
    response_source: str = 'ai_agent',
    whatsapp_response: dict = None,
):
    """Send an automated WhatsApp response and persist its origin metadata."""
    from ..services import MessageService
    from ..models import Message

    # O aviso de erro do LLM NAO e resposta — e falha, e falha vai para o
    # atendente (decisao do dono em 17/set).
    #
    # A checagem mora AQUI, e nao em quem chama, porque existem tres caminhos
    # que produzem resposta do agente e todos desembocam nesta tarefa. De
    # manha protegi so `process_message_with_agent`, e o cliente continuou
    # recebendo a desculpa: quem enviava era o "Caminho B" de
    # `_dispatch_orchestrator_response`. Medido na conversa da Sarah Lorrany,
    # 22/09 — tres desculpas entre 14:48 e 14:51, uma delas depois de um
    # atendente ja ter respondido.
    #
    # Guardar caminho por caminho e corrida que se perde: o terceiro caminho
    # nao existia quando os dois primeiros foram escritos. No gargalo, o
    # quarto tambem nasce protegido.
    if resposta_e_falha_da_ia(response_text):
        logger.warning(
            'Aviso de erro do LLM barrado no envio (origem=%s, reply_to=%s); '
            'passando para atendente', response_source, reply_to,
        )
        try:
            mensagem = Message.objects.filter(
                whatsapp_message_id=reply_to,
            ).select_related('conversation').first() if reply_to else None
            if mensagem is not None:
                _passar_para_atendente_por_falha_da_ia(mensagem, 'aviso de erro do LLM')
        except Exception:
            # A falha da IA ja aconteceu; um erro no escalonamento nao pode
            # virar exception que reenfileira a tarefa e tenta enviar de novo.
            logger.warning('Falha ao escalar apos aviso de erro do LLM', exc_info=True)
        return

    try:
        message_service = MessageService()
        # Ensure phone number has + prefix for E.164 format
        formatted_to = to if to.startswith('+') else '+' + to

        if reply_to and _atendente_assumiu_depois_da_mensagem(account_id, reply_to):
            logger.warning(
                "Automated response suppressed for inbound %s via %s: atendente "
                "assumiu a conversa enquanto o bot pensava",
                reply_to,
                response_source,
            )
            return

        if reply_to:
            response_lock = f"whatsapp:auto_response_sent:{account_id}:{reply_to}"
            if not acquire_lock(response_lock, timeout=900):
                logger.warning(
                    "Automated response suppressed for inbound %s via %s: already claimed",
                    reply_to,
                    response_source,
                )
                return

            existing = Message.objects.filter(
                account_id=account_id,
                direction=Message.MessageDirection.OUTBOUND,
                context_message_id=reply_to,
            ).exclude(
                status=Message.MessageStatus.FAILED,
            ).first()
            if existing:
                logger.warning(
                    "Automated response suppressed for inbound %s via %s: outbound %s already exists",
                    reply_to,
                    response_source,
                    existing.id,
                )
                return

        whatsapp_response = whatsapp_response or {}
        response_type = whatsapp_response.get('type')
        if response_type in {'template', 'authentication_template'}:
            message_service.send_template_message(
                account_id=account_id,
                to=formatted_to,
                template_name=whatsapp_response.get('template_name', 'codigo_verificacao'),
                language_code=whatsapp_response.get('language_code', 'pt_BR'),
                components=whatsapp_response.get('components') or [
                    {
                        'type': 'body',
                        'parameters': [{'type': 'text', 'text': response_text}],
                    }
                ],
                metadata={'source': response_source},
            )
        elif response_type == 'interactive_buttons':
            message_service.send_interactive_buttons(
                account_id=account_id,
                to=formatted_to,
                body_text=whatsapp_response.get('body') or response_text,
                buttons=whatsapp_response.get('buttons') or [],
                reply_to=reply_to,
                metadata={'source': response_source},
            )
        else:
            # Voz do Dex (22/12): quem mandou áudio ouve a resposta, se a loja
            # ligou. Qualquer falha devolve False e a resposta sai escrita.
            from ..services import voz_do_dex
            if voz_do_dex.responder_em_voz(
                account_id, formatted_to, response_text, reply_to, {'source': response_source},
            ):
                logger.info("Automated response sent to %s via %s (voz)", to, response_source)
                return
            # Um balão por ideia, como o dono escreve (11/12). O primeiro leva
            # o reply_to (é por ele que a trava acima reconhece o envio).
            import time
            from ..services.baloes import baloes
            for n, balao in enumerate(baloes(response_text) or [response_text]):
                if n:
                    time.sleep(1.2)
                message_service.send_text_message(
                    account_id=account_id,
                    to=formatted_to,
                    text=balao,
                    reply_to=reply_to if n == 0 else None,
                    metadata={'source': response_source}
                )
        logger.info("Automated response sent to %s via %s", to, response_source)
        
    except Exception as e:
        logger.error("Error sending automated response via %s: %s", response_source, str(e))
        raise self.retry(exc=e)


def _process_status_event(event, message_service):
    """Process status event."""
    payload = event.payload
    
    message_id = payload.get('id')
    status = payload.get('status')
    timestamp_str = payload.get('timestamp')
    
    timestamp = None
    if timestamp_str:
        try:
            timestamp = _dt.datetime.fromtimestamp(
                int(timestamp_str),
                tz=_dt.timezone.utc
            )
        except (ValueError, TypeError):
            pass
    
    message = message_service.update_message_status(
        whatsapp_message_id=message_id,
        status=status,
        timestamp=timestamp
    )
    
    if message:
        event.related_message = message
        event.save(update_fields=['related_message'])
    
    errors = payload.get('errors', [])
    if errors and message:
        error = errors[0]
        message_service.update_message_error(
            whatsapp_message_id=message_id,
            error_code=str(error.get('code', '')),
            error_message=error.get('title', '')
        )


def _process_error_event(event, message_service):
    """Process error event."""
    payload = event.payload
    
    error_code = payload.get('code')
    error_title = payload.get('title')
    error_message = payload.get('message', '')
    error_details = payload.get('error_data', {})
    
    logger.error(
        f"WhatsApp API Error: {error_code} - {error_title}",
        extra={
            'error_code': error_code,
            'error_title': error_title,
            'error_message': error_message,
            'error_details': error_details,
            'account_id': str(event.account.id) if event.account else None,
        }
    )


# Import automation tasks for easy access
from .automation_tasks import (
    send_payment_reminder,
    check_pending_payments,
    send_cart_reminder,
    check_abandoned_carts,
    notify_order_status_change,
    request_feedback,
    schedule_feedback_request,
    send_session_cart_reminder,
    check_abandoned_whatsapp_sessions,
    send_reengagement_message,
    check_inactive_customers,
)


def try_create_order_from_conversation(conversation, phone_number: str) -> dict:
    """
    Try to create an order from conversation history.
    Returns order info if successful, empty dict otherwise.
    """
    from apps.agents.services import AgentService
    from apps.stores.models import StoreProduct
    from apps.automation.services.context_service import AutomationContextService
    
    try:
        # Get last messages from conversation
        messages = conversation.messages.filter(
            direction='inbound'
        ).order_by('-created_at')[:10]
        
        if not messages:
            return {}
        
        # Build conversation text
        conversation_text = "\n".join([m.text_body or "" for m in reversed(messages)])
        
        context = AutomationContextService.resolve(conversation=conversation)
        store = context.store
        if not store:
            return {}

        # Get store products for the current WhatsApp/store context
        store_products = StoreProduct.objects.filter(
            store=store,
            is_active=True
        ).values('id', 'name', 'price')
        
        # Simple extraction - look for product names in conversation
        items = []
        for product in store_products:
            product_name_lower = product['name'].lower()
            # Check if product name appears in conversation
            if product_name_lower in conversation_text.lower():
                # Try to find quantity near the product name
                import re
                # Pattern: product name followed by numbers (quantity)
                pattern = rf"{re.escape(product_name_lower)}.*?(-?\s*\d+)"
                matches = re.findall(pattern, conversation_text.lower())
                quantity = 1
                if matches:
                    try:
                        quantity = int(matches[-1])
                        if quantity < 1:
                            quantity = 1
                        if quantity > 20:  # Sanity check
                            quantity = 1
                    except (ValueError, TypeError):
                        quantity = 1
                
                items.append({
                    'product_id': str(product['id']),
                    'quantity': quantity
                })
        
        if not items:
            return {}
        
        # Try to extract customer name from conversation
        customer_name = ""
        name_patterns = [
            r"(?:meu\s+nome\s+(?:é|e)|nome[\s:]*)([A-Za-z\s]+?)(?:\n|$|\.|-)",
            r"(?:sou\s+o|sou\s+a)\s+([A-Za-z\s]+?)(?:\n|$|\.|-)",
        ]
        for pattern in name_patterns:
            match = re.search(pattern, conversation_text, re.IGNORECASE)
            if match:
                customer_name = match.group(1).strip()
                break
        
        # Try to extract address
        delivery_address = ""
        address_patterns = [
            r"(?:endereço[\s:]*|entregar[\s:]*|rua[\s:]*)(.+?)(?:\n|$|telefone|forma\s+de\s+pagamento)",
            r"(?:casa|apartamento|condomínio)[\s:]*(.+?)(?:\n|$|telefone)",
        ]
        for pattern in address_patterns:
            match = re.search(pattern, conversation_text, re.IGNORECASE)
            if match:
                delivery_address = match.group(1).strip()
                break
        
        # Create order
        result = AgentService.create_order_from_conversation(
            phone_number=phone_number,
            items=items,
            customer_name=customer_name,
            delivery_address=delivery_address,
            notes=f"Pedido via WhatsApp - Cliente: {customer_name or 'Não informado'}",
            store=store,
            conversation_id=str(conversation.id),
        )
        
        return result
        
    except Exception as e:
        logger.error(f"Error trying to create order: {e}")
        return {}


@shared_task
def cleanup_old_webhook_events():
    """Cleanup old webhook events."""
    from ..services import WebhookService
    
    service = WebhookService()
    deleted = service.cleanup_old_events(days=30)
    logger.info(f"Cleaned up {deleted} old webhook events")


@shared_task
def sync_message_statuses():
    """Sync message statuses for pending messages."""
    from ..models import Message
    from ..repositories import MessageRepository
    
    message_repo = MessageRepository()
    
    pending_messages = message_repo.get_pending_messages(limit=100)
    
    for message in pending_messages:
        if (timezone.now() - message.created_at).total_seconds() > 300:
            message.status = Message.MessageStatus.FAILED
            message.error_message = "Message delivery timeout"
            message.failed_at = timezone.now()
            message.save()
            logger.warning(f"Message marked as failed due to timeout: {message.id}")


# Legacy task-name compatibility (keeps existing Celery beat/task names working)
from .legacy_tasks import (  # noqa: E402,F401
    send_message_async,
    process_pending_webhook_events,
    retry_failed_webhook_events,
    send_campaign_message,
    schedule_campaign_messages,
)

from .checkout_tasks import finalize_whatsapp_order_task  # noqa: E402,F401
