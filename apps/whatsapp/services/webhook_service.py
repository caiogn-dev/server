"""
Webhook Service - Process incoming webhooks from Meta.
"""
import hmac
import logging
import hashlib
from contextlib import contextmanager
import mimetypes
import re
from typing import Dict, Any, Optional, List, Tuple
from datetime import datetime
from django.db import IntegrityError
from django.db.models import Q
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils import timezone
from django.db import transaction
from celery import current_app
from apps.core.pii import mask_phone
from apps.core.utils import (
    verify_webhook_signature,
    generate_idempotency_key,
    normalize_phone_number,
    build_absolute_media_url,
    mime_to_extension,
)
from apps.core.exceptions import WebhookValidationError
from ..models import WhatsAppAccount, WebhookEvent, Message
from ..repositories import WebhookEventRepository, WhatsAppAccountRepository
from . import avisos_da_meta
from .broadcast_service import get_broadcast_service
# Trava distribuída: importada aqui em cima (e não dentro da função) para que
# o teste consiga substituí-la. tasks/__init__ não importa services no topo,
# então não há ciclo.
from ..tasks import acquire_lock, release_lock
from .whatsapp_api_service import WhatsAppAPIService

from apps.whatsapp.formatacao import moeda

logger = logging.getLogger(__name__)

_UUID_RE = re.compile(
    r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
)


def resolve_catalog_products(store, retailer_ids):
    """Mapeia retailer_ids do catálogo do WhatsApp → StoreProduct.

    Três formatos convivem, e o resolvedor precisa dar conta dos três:

    1. `cs-<uuid>` — o feed autogerado do cardápio (`npm run feed:catalog`);
    2. `<sku>` — catálogo montado a partir do SKU do produto;
    3. IDs arbitrários do Commerce Manager (ex.: `kqvvc3txuf`) — quando o
       catálogo foi criado À MÃO, a Meta gera o id e ele não tem relação
       nenhuma com os nossos dados. Esses são IRRECUPERÁVEIS por código: não
       existe de onde deduzir o produto. O caminho é religar o WABA no
       catálogo autogerado. Ver `_build_catalog_order_response`, que trata a
       falha como handoff de verdade em vez de beco sem saída.

    Nunca passa string não-UUID pro filtro de id (evita ValidationError).
    """
    from apps.stores.models import StoreProduct

    rids = [r for r in (retailer_ids or []) if r]
    if not rids:
        return {}

    resolvidos = {}

    # 1) UUID embutido no retailer_id
    uuid_por_rid = {}
    for rid in rids:
        m = _UUID_RE.search(rid)
        if m:
            uuid_por_rid[rid] = m.group(0).lower()

    if uuid_por_rid:
        por_uuid = {
            str(p.id): p
            for p in StoreProduct.objects.filter(
                store=store, id__in=set(uuid_por_rid.values()), is_active=True,
            )
        }
        for rid, pid in uuid_por_rid.items():
            if pid in por_uuid:
                resolvidos[rid] = por_uuid[pid]

    # 2) SKU — case-insensitive, porque o Commerce Manager normaliza a caixa.
    faltando = [r for r in rids if r not in resolvidos]
    if faltando:
        from django.db.models import Q

        consulta = Q()
        for rid in faltando:
            consulta |= Q(sku__iexact=rid)
        por_sku = {
            (p.sku or '').lower(): p
            for p in StoreProduct.disponiveis(store).filter(consulta)
            if p.sku
        }
        for rid in faltando:
            produto = por_sku.get(rid.lower())
            if produto is not None:
                resolvidos[rid] = produto

    return resolvidos


def resolve_catalog_combos(store, retailer_ids):
    """Mapeia retailer_ids de COMBO do catálogo → StoreCombo ativo da loja.

    O feed põe o combo como `combo-<slug>` (ex.: `combo-queridinha-especial-
    file-de-frango`). Até 24/12 só produto era resolvido: o item chegava sem
    nome ("1x — R$ 59,90") e 4 pedidos de combo em 30 dias caíram no humano.
    """
    from apps.stores.models import StoreCombo

    slugs = {}
    for rid in retailer_ids or []:
        rid = str(rid or '')
        if rid.lower().startswith('combo-'):
            slugs[rid] = rid[len('combo-'):].lower()
    if not slugs:
        return {}
    por_slug = {
        c.slug.lower(): c
        for c in StoreCombo.objects.filter(store=store, is_active=True, slug__in=set(slugs.values()))
    }
    return {rid: por_slug[s] for rid, s in slugs.items() if s in por_slug}


class WebhookService:
    """Service for processing Meta webhooks."""

    def __init__(self):
        self.webhook_repo = WebhookEventRepository()
        self.account_repo = WhatsAppAccountRepository()
        self.broadcast = get_broadcast_service()

    def verify_webhook(self, mode: str, token: str, challenge: str) -> str:
        """Verify webhook subscription."""
        verify_token = getattr(settings, 'WHATSAPP_WEBHOOK_VERIFY_TOKEN', None)
        
        if (
            mode == 'subscribe'
            and verify_token
            and token
            and hmac.compare_digest(str(token).encode(), str(verify_token).encode())
        ):
            logger.info("Webhook verification successful")
            return challenge
        
        logger.warning(f"Webhook verification failed: mode={mode}")
        raise WebhookValidationError(message="Webhook verification failed")

    def validate_signature(self, payload: bytes, signature: str) -> bool:
        """Validate webhook signature."""
        app_secret = settings.WHATSAPP_APP_SECRET
        
        if not app_secret:
            # Fail-closed: sem secret não há como validar a origem do webhook.
            logger.error(
                "WHATSAPP_APP_SECRET não configurado — rejeitando webhook (fail-closed). "
                "Configure a env WHATSAPP_APP_SECRET para habilitar a validação."
            )
            return False
        
        if not signature:
            logger.warning("No signature provided in webhook request")
            return False
        
        is_valid = verify_webhook_signature(payload, signature, app_secret)
        
        if not is_valid:
            logger.warning("Invalid webhook signature")
        
        return is_valid

    def process_webhook(
        self,
        payload: Dict[str, Any],
        headers: Dict[str, str]
    ) -> List[WebhookEvent]:
        """Process incoming webhook payload."""
        events = []
        
        entries = payload.get('entry', [])
        
        for entry in entries:
            changes = entry.get('changes', [])
            waba_id = entry.get('id')
            
            for change in changes:
                # COEX: eco das mensagens que o lojista envia pelo APP
                # WhatsApp Business — sem isso elas nunca chegam ao inbox.
                if change.get('field') == 'smb_message_echoes':
                    value = change.get('value', {})
                    metadata = value.get('metadata', {})
                    account = self._resolve_account(
                        phone_number_id=metadata.get('phone_number_id'),
                        display_phone=metadata.get('display_phone_number'),
                        waba_id=waba_id,
                    )
                    if account:
                        for echo in value.get('message_echoes', []):
                            self._handle_message_echo(account, echo)
                    continue

                # A Meta avisa aqui quando a ponte de coexistência cai. Sem tratar,
                # a loja fica muda (todo envio vira #133010) e ninguém fica sabendo.
                if change.get('field') == 'account_update':
                    event = self._process_account_update_event(
                        value=change.get('value', {}),
                        waba_id=waba_id,
                        headers=headers,
                    )
                    if event:
                        events.append(event)
                    continue

                # Template aprovado/recusado e qualidade do número: a Meta avisa
                # a conta; aplicamos na hora e guardamos o aviso.
                if change.get('field') in avisos_da_meta.CAMPOS:
                    event = self._process_aviso_da_meta(
                        field=change['field'],
                        value=change.get('value', {}),
                        waba_id=waba_id,
                        headers=headers,
                    )
                    if event:
                        events.append(event)
                    continue

                if change.get('field') != 'messages':
                    continue
                
                value = change.get('value', {})
                metadata = value.get('metadata', {})
                phone_number_id = metadata.get('phone_number_id')
                display_phone = metadata.get('display_phone_number')
                
                account = self._resolve_account(
                    phone_number_id=phone_number_id,
                    display_phone=display_phone,
                    waba_id=waba_id
                )
                
                if not account:
                    logger.warning(
                        "Account not found for webhook event",
                        extra={
                            'phone_number_id': phone_number_id,
                            'display_phone': display_phone,
                            'waba_id': waba_id,
                        }
                    )
                    continue
                
                messages = value.get('messages', [])
                for message_data in messages:
                    event = self._process_message_event(
                        account=account,
                        message_data=message_data,
                        contacts=value.get('contacts', []),
                        headers=headers
                    )
                    if event:
                        events.append(event)
                
                statuses = value.get('statuses', [])
                for status_data in statuses:
                    event = self._process_status_event(
                        account=account,
                        status_data=status_data,
                        headers=headers
                    )
                    if event:
                        events.append(event)
                
                errors = value.get('errors', [])
                for error_data in errors:
                    event = self._process_error_event(
                        account=account,
                        error_data=error_data,
                        headers=headers
                    )
                    if event:
                        events.append(event)
        
        return events

    def _resolve_account(
        self,
        phone_number_id: Optional[str],
        display_phone: Optional[str],
        waba_id: Optional[str]
    ) -> Optional[WhatsAppAccount]:
        """Resolve WhatsApp account from webhook metadata with fallbacks."""
        account = None
        
        if phone_number_id:
            account = self.account_repo.get_by_phone_number_id(phone_number_id)
        
        if not account and display_phone:
            normalized = normalize_phone_number(display_phone)
            if normalized:
                account = WhatsAppAccount.objects.filter(
                    is_active=True
                ).filter(
                    Q(display_phone_number__icontains=normalized) |
                    Q(phone_number__icontains=normalized)
                ).first()
        
        if not account and waba_id:
            account = WhatsAppAccount.objects.filter(
                is_active=True,
                waba_id=waba_id
            ).first()
        
        # If we found an account but phone_number_id has changed, update it
        if account and phone_number_id and account.phone_number_id != phone_number_id:
            try:
                account.phone_number_id = phone_number_id
                if display_phone and not account.display_phone_number:
                    account.display_phone_number = display_phone
                account.save(update_fields=['phone_number_id', 'display_phone_number', 'updated_at'])
                logger.warning(
                    f"Updated account phone_number_id from webhook: account={account.id}"
                )
            except IntegrityError:
                logger.error(
                    "Failed to update phone_number_id (unique conflict)",
                    extra={'account_id': str(account.id), 'phone_number_id': phone_number_id}
                )
        
        return account

    def _handle_message_echo(self, account, echo: Dict[str, Any]) -> None:
        """Persiste o eco (mensagem enviada pelo app Business) como OUTBOUND
        na conversa do cliente e avisa o inbox via WS. Nunca vira WebhookEvent
        de MESSAGE — o bot não pode responder ao próprio lojista."""
        from django.utils import timezone as dj_tz
        from apps.conversations.models import Conversation
        from apps.whatsapp.models import Message

        try:
            wamid = echo.get('id')
            to_number = echo.get('to') or ''
            if not wamid or not to_number:
                return
            if Message.objects.filter(whatsapp_message_id=wamid).exists():
                return

            # O `to` do eco vem no formato do WhatsApp, SEM o nono dígito. O
            # get_or_create cru abria uma segunda conversa ao lado da real do
            # cliente (12 clientes em 10 dias, 14/set). Mesma regra da entrada
            # e do envio.
            from .fusao_de_conversas import obter_ou_criar_conversa
            conversation, _ = obter_ou_criar_conversa(account, to_number)
            text_body = (echo.get('text') or {}).get('body', '') if isinstance(echo.get('text'), dict) else ''
            message = Message.objects.create(
                account=account,
                conversation=conversation,
                whatsapp_message_id=wamid,
                direction='outbound',
                message_type=echo.get('type') or 'text',
                status='sent',
                from_number=echo.get('from') or '',
                to_number=to_number,
                text_body=text_body,
                content=echo,
                sent_at=dj_tz.now(),
            )
            # `last_agent_message_at` também: é resposta nossa. Sem ele a fila
            # humana via o cliente "esperando" depois de o dono já ter
            # respondido pelo celular.
            Conversation.objects.filter(pk=conversation.pk).update(
                last_message_at=message.created_at,
                last_agent_message_at=message.created_at,
            )

            # Digitar no app do Business é assumir a conversa, igual ao painel.
            # Sem isto o bot respondia por cima do dono — foi o que aconteceu
            # com o Diogo em 11/ago, duas vezes na mesma conversa.
            if not self._eco_e_do_proprio_bot(conversation, text_body, ignorar_id=message.id):
                from apps.conversations.services import assumir_atendimento

                assumir_atendimento(conversation, origem='eco_do_app_business')

            # O nome da classe é WhatsAppBroadcastService. Importar
            # `BroadcastService` levantava ImportError a CADA eco, engolido
            # pelo except lá embaixo: 85 mensagens digitadas no celular pelo
            # dono em 24h nunca chegaram ao inbox do painel, sem nenhum
            # sintoma além de um warning que ninguém lê.
            from apps.whatsapp.services.broadcast_service import WhatsAppBroadcastService

            WhatsAppBroadcastService().broadcast_message_sent(
                account_id=str(account.id),
                message={
                    'id': str(message.id),
                    'whatsapp_message_id': wamid,
                    'direction': 'outbound',
                    'message_type': message.message_type,
                    'status': 'sent',
                    'from_number': message.from_number,
                    'to_number': message.to_number,
                    'text_body': text_body,
                    'content': echo,
                    'created_at': message.created_at.isoformat(),
                },
                conversation_id=str(conversation.id),
            )
        except Exception:
            logger.warning('Falha ao processar eco de mensagem do app Business', exc_info=True)

    @staticmethod
    def _eco_e_do_proprio_bot(conversation, text_body: str, ignorar_id=None) -> bool:
        """True quando o eco é a mensagem que o próprio bot acabou de enviar.

        O dedupe por `whatsapp_message_id` já cobre o caso normal, mas há uma
        corrida real: o eco pode chegar antes de o envio gravar o wamid. Sem
        esta guarda, a primeira resposta do bot silenciaria o bot para sempre
        naquela conversa — o oposto exato do que se quer.
        """
        from datetime import timedelta

        from django.utils import timezone as dj_tz

        from apps.whatsapp.models import Message

        texto = (text_body or '').strip()
        if not texto:
            return False
        anteriores = Message.objects.filter(
            conversation=conversation,
            direction='outbound',
            text_body=texto,
            created_at__gte=dj_tz.now() - timedelta(seconds=120),
        )
        if ignorar_id is not None:
            # A própria linha do eco já está gravada — comparar com ela mesma
            # daria "é do bot" para toda mensagem do lojista.
            anteriores = anteriores.exclude(pk=ignorar_id)
        return anteriores.exists()

    def _process_message_event(
        self,
        account: WhatsAppAccount,
        message_data: Dict[str, Any],
        contacts: List[Dict],
        headers: Dict[str, str]
    ) -> Optional[WebhookEvent]:
        """Process a message event."""
        message_id = message_data.get('id')
        event_id = generate_idempotency_key('message', message_id)
        
        if self.webhook_repo.exists_by_event_id(event_id):
            logger.info(f"Duplicate message event: {event_id}")
            return None

        contact_info = {}
        if contacts:
            contact = contacts[0]
            contact_info = {
                'wa_id': contact.get('wa_id'),
                'profile': contact.get('profile', {})
            }

        try:
            event = self.webhook_repo.create(
                account=account,
                event_id=event_id,
                event_type=WebhookEvent.EventType.MESSAGE,
                payload={
                    'message': message_data,
                    'contact': contact_info
                },
                headers=headers
            )
        except IntegrityError:
            logger.info(f"Duplicate message event (race condition): {event_id}")
            return None

        logger.info(f"Message event created: {event.id}")
        return event

    def _process_status_event(
        self,
        account: WhatsAppAccount,
        status_data: Dict[str, Any],
        headers: Dict[str, str]
    ) -> Optional[WebhookEvent]:
        """Process a status update event."""
        message_id = status_data.get('id')
        status = status_data.get('status')
        timestamp = status_data.get('timestamp')
        
        event_id = generate_idempotency_key('status', message_id, status, timestamp)
        
        if self.webhook_repo.exists_by_event_id(event_id):
            logger.info(f"Duplicate status event: {event_id}")
            return None

        try:
            event = self.webhook_repo.create(
                account=account,
                event_id=event_id,
                event_type=WebhookEvent.EventType.STATUS,
                payload=status_data,
                headers=headers
            )
        except IntegrityError:
            logger.info(f"Duplicate status event (race condition): {event_id}")
            return None

        logger.info(f"Status event created: {event.id}")
        return event

    def _process_error_event(
        self,
        account: WhatsAppAccount,
        error_data: Dict[str, Any],
        headers: Dict[str, str]
    ) -> Optional[WebhookEvent]:
        """Process an error event."""
        error_code = error_data.get('code')
        error_title = error_data.get('title')
        timestamp = str(timezone.now().timestamp())
        
        event_id = generate_idempotency_key('error', error_code, timestamp)
        
        event = self.webhook_repo.create(
            account=account,
            event_id=event_id,
            event_type=WebhookEvent.EventType.ERROR,
            payload=error_data,
            headers=headers
        )
        
        logger.warning(f"Error event created: {event.id} - {error_code}: {error_title}")
        return event

    # Eventos que derrubam a ponte de coexistência: a partir daqui a conta não
    # envia nem recebe até o dono refazer o Embedded Signup (QR) no app Business.
    COEX_EVENTOS_DE_QUEDA = {'PARTNER_REMOVED', 'DISCONNECTED', 'ACCOUNT_DELETED'}
    COEX_EVENTOS_DE_VOLTA = {'PARTNER_ADDED', 'ACCOUNT_RECONNECTED', 'CONNECTED'}

    def _process_account_update_event(
        self,
        value: Dict[str, Any],
        waba_id: Optional[str],
        headers: Dict[str, str]
    ) -> Optional[WebhookEvent]:
        """Registra mudanças de vínculo da conta (COEX) e reflete no status.

        O `disconnection_info` da Meta diz o motivo (troca de aparelho, o próprio
        dono desconectando no app, enforcement...). Guardamos em metadata['coex']
        para o painel poder mostrar, e logamos em nível de erro para virar alerta.
        """
        evento = (value.get('event') or '').upper()

        account = self._resolve_account(
            phone_number_id=None,
            display_phone=value.get('phone_number'),
            waba_id=waba_id,
        )
        if not account:
            logger.warning(
                "account_update de conta desconhecida",
                extra={'waba_id': waba_id, 'event': evento}
            )
            return None

        caiu = evento in self.COEX_EVENTOS_DE_QUEDA
        voltou = evento in self.COEX_EVENTOS_DE_VOLTA

        if caiu or voltou:
            info = value.get('disconnection_info') or {}
            # A Meta REENTREGA o mesmo evento. Sem comparar com o estado atual,
            # uma queda vira uma enxurrada de avisos iguais — e alerta repetido
            # ensina a ignorar alerta.
            coex_atual = (account.metadata or {}).get('coex') or {}
            ja_registrado = coex_atual.get('connected')
            mudou_de_estado = ja_registrado is None or bool(ja_registrado) == bool(caiu)
            account.metadata = {
                **(account.metadata or {}),
                'coex': {
                    'connected': voltou,
                    'event': evento,
                    'reason': info.get('reason') if caiu else None,
                    'source': info.get('source') if caiu else None,
                    'disconnected_at': timezone.now().isoformat() if caiu else None,
                    'reconnected_at': timezone.now().isoformat() if voltou else None,
                },
            }
            account.status = (
                WhatsAppAccount.AccountStatus.INACTIVE if caiu
                else WhatsAppAccount.AccountStatus.ACTIVE
            )
            account.save(update_fields=['metadata', 'status', 'updated_at'])

            if caiu:
                # Nível error de propósito: isto precisa acordar alguém. Enquanto
                # durar, todo envio da loja falha com (#133010).
                logger.error(
                    "Ponte COEX caiu: conta desconectada da Cloud API",
                    extra={
                        'account_id': str(account.id),
                        'account_name': account.name,
                        'phone_number': account.phone_number,
                        'event': evento,
                        'reason': info.get('reason'),
                        'source': info.get('source'),
                    }
                )
            else:
                logger.warning(
                    "Ponte COEX restabelecida",
                    extra={'account_id': str(account.id), 'event': evento}
                )

            if mudou_de_estado:
                # Aviso ativo. Envolvido em try porque o webhook precisa terminar
                # de qualquer jeito: canal de alerta fora do ar não pode virar
                # mensagem de cliente perdida.
                try:
                    from . import alerta_coex

                    alerta_coex.enviar_alerta(
                        account=account,
                        caiu=caiu,
                        reason=info.get('reason'),
                        source=info.get('source'),
                    )
                except Exception as exc:
                    logger.error(
                        '[coex] Alerta falhou (o webhook segue normalmente): %s', exc,
                        extra={'account_id': str(account.id)},
                    )

        return self.webhook_repo.create(
            account=account,
            event_id=generate_idempotency_key(
                'account_update', account.id, evento, str(timezone.now().timestamp())
            ),
            event_type=WebhookEvent.EventType.ACCOUNT_UPDATE,
            payload=value,
            headers=headers,
        )

    def _process_aviso_da_meta(
        self,
        field: str,
        value: Dict[str, Any],
        waba_id: Optional[str],
        headers: Dict[str, str],
    ) -> Optional[WebhookEvent]:
        account = self._resolve_account(
            phone_number_id=None,
            display_phone=value.get('display_phone_number'),
            waba_id=waba_id,
        )
        if not account:
            logger.warning('%s de conta desconhecida', field, extra={'waba_id': waba_id})
            return None

        if field == avisos_da_meta.CAMPO_TEMPLATE:
            avisos_da_meta.aplicar_template(account, value)
        else:
            avisos_da_meta.aplicar_qualidade(account, value)

        # Tipo ACCOUNT_UPDATE: aviso sobre a conta, já aplicado aqui; o
        # processamento posterior só o fecha.
        return self.webhook_repo.create(
            account=account,
            event_id=generate_idempotency_key(
                field, account.id, value.get('event') or '', str(timezone.now().timestamp())
            ),
            event_type=WebhookEvent.EventType.ACCOUNT_UPDATE,
            payload={**value, 'field': field},
            headers=headers,
        )

    def get_pending_events(self, limit: int = 100) -> List[WebhookEvent]:
        """Get pending events for processing."""
        return list(self.webhook_repo.get_pending_events(limit))

    def get_failed_events_for_retry(
        self,
        max_retries: int = 3,
        limit: int = 100
    ) -> List[WebhookEvent]:
        """Get failed events eligible for retry."""
        return list(self.webhook_repo.get_failed_events_for_retry(max_retries, limit))

    def mark_event_processing(self, event: WebhookEvent) -> WebhookEvent:
        """Mark event as processing."""
        return self.webhook_repo.mark_as_processing(event)

    def mark_event_completed(self, event: WebhookEvent) -> WebhookEvent:
        """Mark event as completed."""
        return self.webhook_repo.mark_as_completed(event)

    def mark_event_failed(
        self,
        event: WebhookEvent,
        error_message: str
    ) -> WebhookEvent:
        """Mark event as failed."""
        return self.webhook_repo.mark_as_failed(event, error_message)

    def cleanup_old_events(self, days: int = 30) -> int:
        """Cleanup old processed events."""
        deleted = self.webhook_repo.cleanup_old_events(days)
        logger.info(f"Cleaned up {deleted} old webhook events")
        return deleted

    @transaction.atomic
    def process_event(self, event: WebhookEvent, post_process_inbound: bool = False) -> Optional[Message]:
        """
        Process a webhook event and broadcast updates.
        
        This is called by the Celery task after the event is saved.
        It handles:
        - MESSAGE events: Create/update Message record, broadcast to clients
        - STATUS events: Update message status, broadcast to clients
        - ERROR events: Log error, broadcast to clients
        
        Args:
            event: WebhookEvent to process
            
        Returns:
            Message object if a message was created/updated, None otherwise
        """
        try:
            self.mark_event_processing(event)
            
            if event.event_type == WebhookEvent.EventType.MESSAGE:
                message = self._process_inbound_message(event)
                # O pipeline roda UMA vez por mensagem, ponto. `_process_inbound_message`
                # devolve a Message existente quando é duplicata (retorno truthy), então
                # antes bastava um retry para o handler de checkout criar um segundo
                # pedido, um segundo PIX e uma segunda baixa de estoque. O UPDATE
                # condicional abaixo é a reserva: quem conseguir marcar, processa.
                # Dois workers no mesmo evento → só um dos updates afeta linha.
                if post_process_inbound and message:
                    reservou = Message.objects.filter(
                        pk=message.pk, pipeline_processed_at__isnull=True,
                    ).update(pipeline_processed_at=timezone.now())
                    if reservou:
                        # Só depois do commit: o bot roda numa thread com
                        # conexão própria, que não enxerga a conversa nem a
                        # mensagem do cliente novo enquanto a transação está
                        # aberta. Se ela for desfeita, a reserva volta junto e
                        # o bot não roda.
                        transaction.on_commit(
                            lambda: self.post_process_inbound_message(event, message)
                        )
                    else:
                        logger.info(
                            "Pipeline já rodou para a mensagem %s — pulando pós-processamento",
                            message.whatsapp_message_id,
                        )
                self.mark_event_completed(event)
                return message
            
            elif event.event_type == WebhookEvent.EventType.STATUS:
                message = self._process_status_update(event)
                self.mark_event_completed(event)
                return message
            
            elif event.event_type == WebhookEvent.EventType.ERROR:
                self._process_error(event)
                self.mark_event_completed(event)
                return None

            elif event.event_type == WebhookEvent.EventType.ACCOUNT_UPDATE:
                # Já aplicado no ingresso (status + metadata['coex']); aqui só fecha.
                self.mark_event_completed(event)
                return None

            else:
                logger.warning(f"Unknown event type: {event.event_type}")
                self.mark_event_completed(event)
                return None
                
        except Exception as e:
            logger.error(f"Error processing event {event.id}: {e}", exc_info=True)
            self.mark_event_failed(event, str(e))
            raise

    @staticmethod
    def _is_transactional_only(account: WhatsAppAccount) -> bool:
        """Conta usada só para envio transacional (OTP/notificação), sem bot."""
        metadata = getattr(account, 'metadata', None) or {}
        return bool(metadata.get('transactional_only'))

    def _tratar_pedido_de_saida(self, event: WebhookEvent, message: Message) -> bool:
        """Atende "Parar promoções" e "VOLTAR". Devolve True se consumiu a mensagem.

        Nunca deixa exceção subir: falhar aqui não pode engolir a mensagem do
        cliente. Se o registro falhar, a mensagem segue para o pipeline normal
        e o pior caso é o comportamento antigo — que é o piso, não o alvo.
        """
        from apps.campaigns.services.optout import (
            TEXTO_DE_CONFIRMACAO,
            TEXTO_DE_VOLTA,
            eh_pedido_de_saida,
            eh_pedido_de_volta,
            registrar_saida,
            revogar_saida,
        )

        # O tipo cru do webhook, não o mapeado: a régua do botão é diferente
        # da régua do texto livre, de propósito.
        tipo_cru = (event.payload.get('message', {}) or {}).get('type') or 'text'
        texto = message.text_body or ''

        try:
            if eh_pedido_de_saida(texto, tipo=tipo_cru):
                registrar_saida(event.account, message.from_number, texto, tipo_cru)
                self._responder_saida(event, message, TEXTO_DE_CONFIRMACAO)
                logger.info(
                    '[optout] Pedido de saída atendido: message_id=%s tipo=%s',
                    message.id, tipo_cru,
                )
                return True

            if eh_pedido_de_volta(texto, tipo=tipo_cru):
                revogar_saida(event.account, message.from_number)
                self._responder_saida(event, message, TEXTO_DE_VOLTA)
                logger.info('[optout] Retorno atendido: message_id=%s', message.id)
                return True
        except Exception:
            logger.exception(
                '[optout] Falha ao tratar pedido de saída; mensagem segue para o pipeline'
            )
            return False

        return False

    @staticmethod
    def _nao_pede_resposta(message) -> bool:
        tipo = getattr(message, 'message_type', '')
        if tipo == Message.MessageType.REACTION:
            return True
        if tipo == Message.MessageType.AUDIO:
            return not (getattr(message, 'text_body', '') or '').strip()
        return False

    def _responder_saida(self, event: WebhookEvent, message: Message, texto: str) -> None:
        """Confirma para a pessoa. Silêncio aqui faz ela apertar o botão de novo."""
        try:
            from .message_service import MessageService
            MessageService().send_text_message(
                account_id=str(event.account.id),
                to=message.from_number,
                text=texto,
                metadata={'source': 'optout'},
            )
        except Exception:
            # O registro do opt-out já está feito e é o que importa; não poder
            # confirmar é ruim, mas continuar mandando promoção seria pior.
            logger.exception('[optout] Não consegui confirmar a saída para o cliente')

    def post_process_inbound_message(self, event: WebhookEvent, message: Message) -> None:
        """
        Processa mensagem inbound pelo pipeline canônico de automação.

        Pipeline:
        1. Garante que a conversa existe (get_or_create)
        2. Atualiza nome do contato se disponível
        3. Resolve contexto (store / profile / account)
        4. Executa UnifiedService (intents → handlers → templates → LLM)
        5a. Se UnifiedService retornou resposta interativa → envia imediatamente
        5b. Se retornou texto → enfileira via Celery para rate-limit seguro
        6. Se UnifiedService não produziu resposta (timeout / erro / None) → fallback
           para agente LLM direto, SOMENTE se LLM habilitado e agente configurado

        Métricas registradas via logger estruturado:
        - pipeline.source: onde a resposta foi gerada (handler/template/llm/fallback/agent)
        - pipeline.duration_ms: tempo total do step do orquestrador
        - pipeline.timeout: se o orquestrador excedeu o limite de tempo
        - pipeline.dropped: se a mensagem não recebeu resposta alguma (alerta crítico)
        """
        from apps.automation.services.context_service import AutomationContextService

        # EVENTOS QUE NÃO PEDEM RESPOSTA.
        #
        # Áudio: transcrito (Whisper/NVIDIA, 23/11), vira texto e o bot
        # responde. Sem transcrição, silêncio é melhor que "não entendi" — o
        # cliente sabe que mandou um áudio, não precisa de eco.
        #
        # Reação: é META-interação. Comenta uma mensagem, não pergunta nada.
        # Em 21/09 o cliente reagiu com um emoji e o bot respondeu "Desculpa,
        # tive um probleminha aqui. Pode repetir?" — porque a reação virava
        # `text_body = '❤️'` e entrava no pipeline como se a pessoa tivesse
        # digitado aquilo. Nenhum handler entende emoji solto, então caía no
        # fallback de erro: o cliente toca num coraçãozinho e leva um pedido
        # de desculpas.
        if self._nao_pede_resposta(message):
            logger.info(
                '[pipeline] %s não pede resposta — ignorado. message_id=%s',
                message.message_type, message.id,
            )
            return

        # "Parar promoções" precisa ser atendido ANTES do pipeline.
        #
        # Até 28/ago/2026 o toque no botão caía aqui como mensagem qualquer: o
        # orquestrador tentava entender "Parar promoções" como pedido de comida
        # e respondia com o cardápio. Oito pessoas passaram por isso e cinco
        # receberam a campanha seguinte três dias depois.
        #
        # Sai por `return`: quem pediu para parar não pode receber, no mesmo
        # segundo, uma resposta comercial do bot.
        if self._tratar_pedido_de_saida(event, message):
            return

        payload = event.payload
        contact_info = payload.get('contact', {})

        self._ensure_conversation_attached(event, message, contact_info)
        self._update_contact_name(message, contact_info)

        # Conta transacional (só OTP/notificação, ex.: número global do
        # Cardapidex): a mensagem entra no inbox, mas o bot NUNCA responde.
        if self._is_transactional_only(event.account):
            logger.info(
                '[pipeline] Conta transacional — automação desligada message_id=%s account=%s',
                message.id, event.account_id,
            )
            return

        context = AutomationContextService.resolve(
            account=event.account,
            conversation=message.conversation,
            create_profile=False,
        )

        # Extrair dados estruturados do payload (reply interativo / localização).
        interactive_reply = self._extract_interactive_reply(message)
        location_data = self._extract_location_data(message)

        # Imagem-comprovante (sessão PAYMENT_PENDING) é tratada de forma determinística.
        if self._try_handle_payment_proof(event, message, context, interactive_reply):
            return

        # Pedido nativo do catálogo é tratado sem LLM.
        if self._try_handle_catalog_order(event, message, context):
            return

        # Modo humano suprime chat geral, mas NÃO eventos transacionais determinísticos.
        if self._should_suppress_for_human_mode(
            message, interactive_reply, location_data, context=context,
        ):
            return

        # A IA é decidida DEPOIS do modo humano, que pode ter acabado de vencer
        # ("novo dia, o bot voltou") nesta mesma mensagem. Antes ela era lida
        # com a conversa ainda humana: a primeira mensagem do dia saía sem IA.
        # 18/12: "Promoção hoje" → "Oii! Me conta o que você precisa" + cardápio.
        llm_enabled = AutomationContextService.is_ai_enabled(
            context=context,
            conversation=message.conversation,
        )

        # Orquestrador (UnifiedService) com timeout, em thread daemon.
        with self._conversa_serializada(message):
            # Rajada: a cliente mandou outra mensagem enquanto esta esperava a
            # vez. Uma resposta só, dada pela mais nova, que lê o texto de todas
            # (Enna, 14/10: três mensagens, três respostas da IA que se
            # contradiziam e um PIX repetido).
            if interactive_reply is None and location_data is None and self._mensagem_superada(message):
                logger.info(
                    '[pipeline] Mensagem agrupada na seguinte da rajada',
                    extra={'message_id': str(message.id)},
                )
                return
            texto = (
                self._texto_da_rajada(message)
                if interactive_reply is None and location_data is None
                else (message.text_body or '')
            )
            self._marcar_processada(message)
            orchestrator_response, orchestrator_error, orchestrator_ms, timed_out = (
                self._run_orchestrator_with_timeout(
                    event, message, llm_enabled, interactive_reply, location_data,
                    texto=texto,
                )
            )

        response_sent, orchestrator_error = self._dispatch_orchestrator_response(
            event, message,
            orchestrator_response=orchestrator_response,
            orchestrator_error=orchestrator_error,
            orchestrator_ms=orchestrator_ms,
            timed_out=timed_out,
        )

        # Fallback: agente LLM direto quando o orquestrador não respondeu.
        if not response_sent:
            response_sent = self._try_fallback_agent(event, message, context, llm_enabled)

        # Alerta crítico: mensagem sem resposta alguma.
        if not response_sent:
            logger.error(
                '[pipeline] MESSAGE DROPPED — no response path succeeded. '
                'message_id=%s account=%s timed_out=%s orchestrator_error=%s',
                message.id, event.account.id, timed_out, orchestrator_error,
                extra={'pipeline.dropped': True, 'message_id': str(message.id)},
            )
            # O log de ERROR ninguém lê em tempo real, e o cliente fica falando
            # com uma parede. Em 09/ago foram 14 minutos de silêncio em duas
            # perguntas de compra ("serve quantas pessoas?", "o que recomenda
            # para as visitas?"). Silêncio nunca é o desfecho aceitável.
            self._ultimo_recurso(event, message)

    def _ultimo_recurso(self, event, message) -> bool:
        """Resposta de último recurso quando nenhum caminho respondeu.

        Reconhece a mensagem, não inventa informação nenhuma e oferece um
        humano — que é a única coisa honesta a fazer quando o sistema não sabe
        responder. Nunca levanta: acima dela não há mais ninguém para tratar.

        Salvo quando o humano JÁ ESTÁ na conversa: aí oferecer "falar com um
        atendente" é o bot atropelando quem está atendendo. Em 11/ago a Damery
        recebeu exatamente isso 1min18 depois de o dono assumir e começar a
        resolver o endereço dela na mão — foi a mensagem que ele apagou.
        """
        from apps.automation.services import ResponseSource, UnifiedResponse

        conversa = getattr(message, 'conversation', None)
        if conversa is not None and getattr(conversa, 'mode', None) == 'human':
            logger.info(
                '[pipeline] Último recurso suprimido — atendente humano na conversa',
                extra={'message_id': str(message.id), 'pipeline.last_resort_suppressed': True},
            )
            return False

        try:
            # No jeito do dono (11/12): sem "não consegui responder 😕" e sem
            # botão de atendente. A conversa sobe no painel como não lida — quem
            # responde a seguir é o dono.
            resposta = UnifiedResponse(
                content='Oii! Só um instante que já te respondo ☺️',
                source=ResponseSource.FALLBACK,
                metadata={'intent': 'ultimo_recurso'},
            )
            self._send_unified_interactive(event, message, resposta)
            self._mark_processed_by_agent(message)
            try:
                from apps.conversations.services.atendimento_humano import marcar_conversa_como_pendente
                marcar_conversa_como_pendente(conversa)
            except Exception:
                logger.warning('[pipeline] Último recurso: não subiu a conversa no painel', exc_info=True)
            logger.warning(
                '[pipeline] Último recurso enviado — cliente não ficou sem resposta',
                extra={'pipeline.last_resort': True, 'message_id': str(message.id)},
            )
            return True
        except Exception:
            logger.exception(
                '[pipeline] Último recurso também falhou',
                extra={'message_id': str(message.id)},
            )
            return False

    def _mark_processed_by_agent(self, message) -> None:
        """Marca a mensagem como processada pelo agente (idempotente)."""
        if not message.processed_by_agent:
            message.processed_by_agent = True
            message.save(update_fields=['processed_by_agent'])

    def _ensure_conversation_attached(self, event, message, contact_info) -> None:
        """Garante que a mensagem tenha uma conversa vinculada (get_or_create)."""
        if message.conversation:
            return
        from apps.conversations.services import ConversationService
        try:
            conversation_service = ConversationService()
            conversation = conversation_service.get_or_create_conversation(
                account=event.account,
                phone_number=message.from_number,
                contact_name=contact_info.get('profile', {}).get('name', '')
            )
            message.conversation = conversation
            message.save(update_fields=['conversation'])
        except Exception as exc:
            logger.error(f'[post_process] Failed to create conversation: {exc}')

    def _update_contact_name(self, message, contact_info) -> None:
        """Atualiza o nome do contato a partir do perfil ou do texto da mensagem."""
        try:
            contact_name = contact_info.get('profile', {}).get('name', '')
            if message.conversation and contact_name and not message.conversation.contact_name:
                message.conversation.contact_name = contact_name
                message.conversation.save(update_fields=['contact_name', 'updated_at'])

            if message.conversation and message.text_body and not message.conversation.contact_name:
                extracted_name = self._extract_name_from_message(message.text_body)
                if extracted_name:
                    message.conversation.contact_name = extracted_name
                    message.conversation.save(update_fields=['contact_name', 'updated_at'])
                    logger.info(f'[post_process] Extracted name: {extracted_name}')
        except Exception as exc:
            logger.warning(f'[post_process] Error updating contact name: {exc}')

    def _extract_interactive_reply(self, message):
        """Extrai dados de reply interativo (clique em botão / item de lista)."""
        interactive_reply = None
        msg_content = message.content or {}
        interactive = msg_content.get('interactive', {})
        if not interactive:
            return None
        if 'list_reply' in interactive:
            lr = interactive['list_reply']
            interactive_reply = {
                'type': 'list_reply',
                'id': lr.get('id', ''),
                'title': lr.get('title', ''),
            }
        elif 'button_reply' in interactive:
            br = interactive['button_reply']
            interactive_reply = {
                'type': 'button_reply',
                'id': br.get('id', ''),
                'title': br.get('title', ''),
            }
        if interactive_reply:
            logger.info(
                '[pipeline] Interactive reply detected: type=%s id=%s',
                interactive_reply['type'], interactive_reply['id'],
                extra={'pipeline.interactive_reply': True, 'message_id': str(message.id)},
            )
        return interactive_reply

    def _extract_location_data(self, message):
        """Extrai localização (mensagem de localização nativa do WhatsApp)."""
        msg_content = message.content or {}
        loc = msg_content.get('location')
        if not loc:
            return None
        lat = loc.get('latitude')
        lng = loc.get('longitude')
        if lat is None or lng is None:
            return None
        location_data = {
            'lat': float(lat),
            'lng': float(lng),
            'address': loc.get('address', ''),
            'name': loc.get('name', ''),
        }
        logger.info(
            '[pipeline] Location message detected: lat=%.6f lng=%.6f',
            location_data['lat'], location_data['lng'],
            extra={'message_id': str(message.id)},
        )
        return location_data

    def _try_handle_payment_proof(self, event, message, context, interactive_reply) -> bool:
        """Imagem com sessão PAYMENT_PENDING → ACK de comprovante. Retorna True se tratou."""
        if not (
            message.message_type == 'image'
            and not message.text_body
            and not interactive_reply
        ):
            return False

        from apps.automation.models import CustomerSession
        phone = message.from_number or ''
        digits = ''.join(filter(str.isdigit, phone))
        phone_candidates = list(dict.fromkeys(v for v in [phone, digits, f'+{digits}'] if v))
        pix_session_qs = CustomerSession.objects.filter(
            phone_number__in=phone_candidates,
            status='payment_pending',
        )
        if context.profile:
            pix_session_qs = pix_session_qs.filter(company=context.profile)
        if not pix_session_qs.exists():
            return False

        try:
            from .message_service import MessageService
            MessageService().send_text_message(
                account_id=str(event.account.id),
                to=message.from_number,
                text="Recebemos o comprovante 🙏\nJá vou conferir e te confirmo",
                reply_to=str(message.whatsapp_message_id),
            )
            self._mark_processed_by_agent(message)
            logger.info(
                '[pipeline] Payment proof image acknowledged for payment_pending session',
                extra={'message_id': str(message.id)},
            )
            return True
        except Exception as exc:
            logger.warning('[pipeline] Failed to ack payment proof image: %s', exc)
            return False

    def _try_handle_catalog_order(self, event, message, context) -> bool:
        """Pedido nativo do catálogo → resposta determinística. Retorna True se tratou."""
        catalog_order_response = self._build_catalog_order_response(
            event=event,
            message=message,
            company_profile=context.profile,
            store=context.store,
        )
        if not catalog_order_response:
            return False
        try:
            self._send_unified_interactive(event, message, catalog_order_response)
            self._mark_processed_by_agent(message)
            logger.info(
                '[pipeline] Catalog order handled deterministically',
                extra={'pipeline.source': 'catalog_order', 'message_id': str(message.id)},
            )
            return True
        except Exception as exc:
            logger.error(
                '[pipeline] Failed to handle catalog order: %s',
                exc,
                exc_info=True,
                extra={'message_id': str(message.id)},
            )
            return False

    def _should_suppress_for_human_mode(
        self, message, interactive_reply, location_data, context=None,
    ) -> bool:
        """Modo humano suprime chat geral, mas libera eventos transacionais.

        Retorna True quando a automação deve ser totalmente ignorada (sem resposta).
        """
        if not (message.conversation and message.conversation.mode == 'human'):
            return False

        # "PARAR AVISOS" do dono (vigias) vale mesmo com atendente na conversa.
        try:
            from apps.stores.vigias.comandos import e_comando_do_dono
            if not interactive_reply and e_comando_do_dono(
                    getattr(context, 'store', None), message.conversation.phone_number,
                    getattr(message, 'text_body', '') or ''):
                return False
        except Exception:  # noqa: BLE001 — na dúvida, segue a regra do modo humano
            logger.exception('[pipeline] checagem de comando de vigia falhou')

        # Decisão do dono (19/09): o modo humano vale até o fim do dia. Se o
        # atendimento humano é de um dia anterior, a conversa volta ao bot e
        # esta mensagem já é respondida por ele. Antes não havia volta: uma
        # resposta pelo celular emudecia o bot com o cliente para sempre.
        from apps.conversations.services.atendimento_humano import devolver_ao_bot_se_venceu
        if devolver_ao_bot_se_venceu(message.conversation):
            return False

        # Clique em botão que o PRÓPRIO bot mandou não é "falar por cima" do
        # atendente — é a continuação de um fluxo que o bot começou. Sem isto,
        # as 3 avaliações 5★ de 06/ago (Leani, Margô, Marilene) morreram em
        # silêncio: o cliente clicou, o modo estava humano, e o link de
        # avaliação do Google nunca foi enviado.
        #
        # A lista mora em apps.automation.services.fluxos_do_bot porque o
        # orquestrador decide a MESMA coisa logo em seguida. Enquanto eram duas
        # listas elas divergiram, e liberar aqui sem liberar lá é pior que
        # calar: o cliente recebia a mensagem de último recurso.
        # Localização segue a MESMA regra do orquestrador: só é fluxo do bot
        # quando existe checkout esperando endereço. Liberar qualquer
        # localização foi o que atropelou o dono na conversa da Damery em
        # 11/ago — ele resolvia o endereço na mão, a cliente mandou o pin, o
        # orquestrador calou (não havia checkout pendente) e o último recurso
        # respondeu por cima dele.
        from apps.automation.services.fluxos_do_bot import eh_fluxo_do_bot, espera_endereco

        reply_id = (interactive_reply or {}).get('id', '')
        allow_transactional = eh_fluxo_do_bot(reply_id)
        if not allow_transactional and location_data:
            allow_transactional = espera_endereco(
                message.conversation,
                company=getattr(context, 'profile', None),
                store=getattr(context, 'store', None),
            )
        if not allow_transactional:
            logger.info(
                '[pipeline] Conversation in human mode, skipping automation',
                extra={'message_id': str(message.id)},
            )
            return True
        logger.info(
            '[pipeline] Human mode bypass for deterministic order flow',
            extra={'message_id': str(message.id), 'reply_id': reply_id},
        )
        return False

    @staticmethod
    def _chave_de_lock_da_conversa(message) -> str:
        """Chave de serialização por CLIENTE, não por mensagem.

        `acquire_lock` já existia em whatsapp/tasks, mas com message_id: impede
        processar a MESMA mensagem duas vezes, e não duas mensagens diferentes
        do mesmo cliente ao mesmo tempo.
        """
        conversa = getattr(message, 'conversation', None)
        if conversa is not None and getattr(conversa, 'id', None):
            return f'orquestrador:conversa:{conversa.id}'
        return f'orquestrador:telefone:{getattr(message, "from_number", "?")}'

    # Só texto entra na rajada. Botão e localização são decisões explícitas e
    # respondem sempre; figurinha/reação nem são processadas, então não podem
    # calar o texto que veio antes delas.
    # Áudio transcrito é conversa como texto: "quero uma salada" + 🎤"sem cebola" é um pedido só.
    # Foto lida também (14/12): 📷 Basic Lombo + "Quero esse" é um pedido só.
    TIPOS_DA_RAJADA = ('text', 'audio', 'image')
    # Rajada é conversa corrida, não histórico: nada mais velho que isto entra.
    JANELA_DA_RAJADA_S = 180

    @staticmethod
    def _chave_da_ultima_processada(message) -> str:
        conversa = getattr(message, 'conversation', None)
        return f'orquestrador:ultima_processada:{getattr(conversa, "id", None) or getattr(message, "from_number", "?")}'

    def _mensagem_superada(self, message) -> bool:
        """Já existe texto mais novo da mesma conversa esperando — ele responde por este."""
        conversa = getattr(message, 'conversation', None)
        if (
            conversa is None
            or getattr(message, 'message_type', '') not in self.TIPOS_DA_RAJADA
            or getattr(message, 'created_at', None) is None
        ):
            return False
        return Message.objects.filter(
            conversation=conversa,
            direction=Message.MessageDirection.INBOUND,
            message_type__in=self.TIPOS_DA_RAJADA,
            created_at__gt=message.created_at,
        ).exclude(pk=message.pk).exclude(
            # Áudio sem transcrição e foto sem produto ficam calados — não podem
            # "responder por" este texto.
            message_type__in=[Message.MessageType.AUDIO, Message.MessageType.IMAGE], text_body='',
        ).exists()

    def _texto_da_rajada(self, message) -> str:
        """O texto desta mensagem precedido dos textos ainda não respondidos.

        Sem a marca da última processada não se sabe o que já foi respondido —
        aí vai só o texto desta, para não repetir conversa velha.
        """
        from datetime import timedelta
        from django.core.cache import cache

        texto = message.text_body or ''
        conversa = getattr(message, 'conversation', None)
        if conversa is None or getattr(message, 'created_at', None) is None:
            return texto
        try:
            desde = cache.get(self._chave_da_ultima_processada(message))
        except Exception:
            desde = None
        if not desde:
            return texto
        limite = max(desde, message.created_at - timedelta(seconds=self.JANELA_DA_RAJADA_S))
        anteriores = Message.objects.filter(
            conversation=conversa,
            direction=Message.MessageDirection.INBOUND,
            message_type__in=self.TIPOS_DA_RAJADA,
            created_at__gt=limite,
            created_at__lt=message.created_at,
        ).order_by('created_at').values_list('text_body', flat=True)
        textos = [t.strip() for t in anteriores if t and t.strip()]
        return '\n'.join([*textos, texto]) if textos else texto

    def _marcar_processada(self, message) -> None:
        from django.core.cache import cache
        if getattr(message, 'created_at', None) is None:
            return
        try:
            cache.set(self._chave_da_ultima_processada(message), message.created_at, timeout=60 * 60)
        except Exception:
            logger.debug('[pipeline] Sem cache para marcar a última processada')

    @contextmanager
    def _conversa_serializada(self, message, espera_s: int = 45):
        """Uma mensagem por vez por cliente.

        Em 09/ago "Sim monta" e "Repetir" chegaram com 12s de diferença, rodaram
        em threads daemon paralelas, leram o mesmo carrinho do Redis e
        escreveram por cima: o cliente ficou com 2x de cada item.

        Se a trava não vier dentro do orçamento, processa mesmo assim — uma
        duplicata rara é menos grave que MESSAGE DROPPED, que é o pior desfecho
        possível do pipeline.
        """
        import time as _t

        chave = self._chave_de_lock_da_conversa(message)
        limite = _t.monotonic() + espera_s
        obteve = False
        while True:
            try:
                obteve = bool(acquire_lock(chave, timeout=120))
            except Exception as exc:
                # `acquire_lock` promete "sem Redis, sem trava", mas `from_url`
                # é preguiçoso: a ConnectionError só estoura no .set(). Sem este
                # except, uma oscilação do Redis derrubaria TODA mensagem que
                # entra. Sem trava é pior que com trava, e muito melhor que sem
                # atendimento.
                logger.warning('[pipeline] Trava da conversa indisponível (%s) — seguindo sem ela', exc)
                break
            if obteve or _t.monotonic() >= limite:
                break
            _t.sleep(0.5)

        if not obteve:
            logger.warning(
                '[pipeline] Sem trava da conversa após %ss — processando assim mesmo',
                espera_s,
                extra={'message_id': str(getattr(message, 'id', '?'))},
            )
        try:
            yield obteve
        finally:
            if obteve:
                try:
                    release_lock(chave)
                except Exception:
                    logger.exception('[pipeline] Falha ao liberar a trava da conversa')

    def _run_orchestrator_with_timeout(self, event, message, llm_enabled,
                                       interactive_reply, location_data, texto=None):
        """Executa o UnifiedService em thread daemon com timeout configurável.

        Retorna (orchestrator_response, orchestrator_error, orchestrator_ms, timed_out).
        """
        import threading
        import time as _time
        from apps.automation.services import LLMOrchestratorService

        orchestrator_response = None
        orchestrator_error = None
        _t0 = _time.monotonic()
        # A thread é daemon e continua rodando depois do join estourar. Sem este
        # evento, a resposta que chega atrasada era simplesmente descartada e o
        # fallback reprocessava a mensagem inteira — em 09/ago isso fez o cliente
        # esperar ~3min por uma resposta que já estava pronta aos 78s.
        _desistiu = threading.Event()

        def _run_orchestrator():
            nonlocal orchestrator_response, orchestrator_error
            try:
                service = LLMOrchestratorService(
                    account=event.account,
                    conversation=message.conversation,
                    use_llm=llm_enabled,
                    debug=False,
                )
                orchestrator_response = service.process_message(
                    texto if texto is not None else (message.text_body or ''),
                    interactive_reply=interactive_reply,
                    location_data=location_data,
                )
                _source = getattr(getattr(orchestrator_response, 'source', None), 'value', 'unknown')
                logger.info(
                    '[pipeline] UnifiedService responded',
                    extra={'pipeline.source': _source, 'message_id': str(message.id)},
                )
                if _desistiu.is_set():
                    self._enviar_resposta_atrasada(event, message, orchestrator_response)
            except Exception as exc:
                orchestrator_error = exc
                logger.warning(
                    '[pipeline] UnifiedService error: %s', exc,
                    extra={'pipeline.source': 'error', 'message_id': str(message.id)},
                )

        _orchestrator_timeout_s = max(30, int(getattr(settings, 'WHATSAPP_ORCHESTRATOR_TIMEOUT', 90)))

        _thread = threading.Thread(target=_run_orchestrator, daemon=True)
        _thread.start()
        _thread.join(timeout=_orchestrator_timeout_s)

        orchestrator_ms = round((_time.monotonic() - _t0) * 1000, 1)
        timed_out = _thread.is_alive()

        if timed_out:
            # Avisa a thread que o join desistiu: quando ela terminar, ela mesma
            # entrega a resposta em vez de deixá-la morrer na memória.
            _desistiu.set()
            orchestrator_error = TimeoutError(f'UnifiedService timeout after {_orchestrator_timeout_s}s')
            logger.warning(
                '[pipeline] UnifiedService timeout after %ss',
                _orchestrator_timeout_s,
                extra={'pipeline.timeout': True, 'message_id': str(message.id)},
            )

        return orchestrator_response, orchestrator_error, orchestrator_ms, timed_out

    @staticmethod
    def _conversa_ja_respondida_depois(message) -> bool:
        """Já saiu alguma mensagem para esta conversa depois desta entrada?

        Falha aberta: se a consulta quebrar, a entrega segue — melhor uma
        resposta atrasada a mais do que um cliente sem resposta.
        """
        try:
            return Message.objects.filter(
                conversation_id=message.conversation_id,
                direction=Message.MessageDirection.OUTBOUND,
                created_at__gt=message.created_at,
            ).exists()
        except Exception:
            logger.warning('[pipeline] Não deu para checar resposta mais nova', exc_info=True)
            return False

    def _enviar_resposta_atrasada(self, event, message, orchestrator_response) -> None:
        """Entrega a resposta que ficou pronta DEPOIS do timeout do join.

        Chegar tarde é ruim; jogar fora e reprocessar é pior — foi o que fez uma
        resposta pronta aos 78s virar ~3min de espera para o cliente. Só entrega
        texto: resposta interativa fora de ordem confundiria um fluxo que o
        fallback pode já ter avançado.
        """
        from apps.automation.services import UnifiedResponse

        if not isinstance(orchestrator_response, UnifiedResponse):
            return
        conteudo = (orchestrator_response.content or '').strip()
        if not conteudo:
            return

        message.refresh_from_db(fields=['processed_by_agent'])
        if message.processed_by_agent:
            # O fallback já respondeu — mandar de novo seria mensagem duplicada.
            logger.info(
                '[pipeline] Resposta atrasada descartada: fallback já respondeu',
                extra={'message_id': str(message.id)},
            )
            return

        # O genérico "Como posso te ajudar? 👇" é o que sobra quando a IA estourou
        # o tempo — não é resposta. Entregá-lo marcava a mensagem como
        # respondida e a resposta de verdade do agente reserva, já a caminho,
        # era descartada como duplicata (Kellen, 18/12: "a Especial Filé já vem
        # com 1 molho..." foi jogada fora).
        from apps.automation.services.unified_service import RESPOSTA_GENERICA
        if conteudo == RESPOSTA_GENERICA:
            logger.info(
                '[pipeline] Resposta atrasada descartada: era o genérico — o agente reserva responde',
                extra={'message_id': str(message.id)},
            )
            return

        # O aviso de erro do LLM não é resposta. Numa rajada de 3 mensagens com o
        # modelo fora do ar, cada thread chegava aqui com o mesmo aviso e o
        # cliente recebia "Desculpa, tive um probleminha" 3 vezes em 1s (14/set).
        from apps.agents.avisos import MENSAGEM_DE_ERRO_DO_LLM
        if conteudo == MENSAGEM_DE_ERRO_DO_LLM:
            logger.info(
                '[pipeline] Resposta atrasada descartada: era o aviso de erro do LLM',
                extra={'message_id': str(message.id)},
            )
            return

        # Resposta a um momento da conversa que já passou: outra resposta (de
        # outra mensagem da rajada, do fallback ou do atendente) já saiu depois.
        if self._conversa_ja_respondida_depois(message):
            logger.info(
                '[pipeline] Resposta atrasada descartada: a conversa já recebeu resposta mais nova',
                extra={'message_id': str(message.id)},
            )
            return

        try:
            from ..tasks import send_agent_response
            self._mark_processed_by_agent(message)
            send_agent_response.delay(
                str(event.account.id),
                message.from_number,
                conteudo,
                str(message.whatsapp_message_id),
                'unified_atrasada',
            )
            logger.warning(
                '[pipeline] Resposta entregue APÓS o timeout — latência alta, '
                'mas sem reprocessamento',
                extra={'pipeline.late_delivery': True, 'message_id': str(message.id)},
            )
        except Exception:
            logger.exception(
                '[pipeline] Falha ao entregar resposta atrasada',
                extra={'message_id': str(message.id)},
            )

    def _dispatch_orchestrator_response(self, event, message, orchestrator_response,
                                        orchestrator_error, orchestrator_ms, timed_out):
        """Envia a resposta do orquestrador (interativa ou texto enfileirado).

        Retorna (response_sent, orchestrator_error) — o erro pode ser atualizado
        por falhas de envio, preservando a semântica original.
        """
        from apps.automation.services import UnifiedResponse

        response_sent = False

        if not (isinstance(orchestrator_response, UnifiedResponse) and not timed_out):
            return response_sent, orchestrator_error

        # Modo restrito (allowed_intents): silêncio intencional — conta como
        # tratado para não disparar fallback de LLM nem alerta MESSAGE DROPPED.
        from apps.automation.services import ResponseSource as _RS
        if orchestrator_response.source == _RS.SUPPRESSED:
            logger.debug(
                '[pipeline] Response suppressed by restricted mode',
                extra={'pipeline.source': 'suppressed', 'message_id': str(message.id)},
            )
            return True, orchestrator_error

        # Caminho A: resposta interativa (botões / lista)
        if orchestrator_response.buttons or orchestrator_response.interactive_type:
            try:
                self._send_unified_interactive(event, message, orchestrator_response)
                self._mark_processed_by_agent(message)
                logger.info(
                    '[pipeline] Interactive response sent (%.0fms)', orchestrator_ms,
                    extra={
                        'pipeline.source': getattr(getattr(orchestrator_response, 'source', None), 'value', 'handler'),
                        'pipeline.duration_ms': orchestrator_ms,
                        'message_id': str(message.id),
                    },
                )
                response_sent = True
            except Exception as exc:
                orchestrator_error = exc
                logger.error('[pipeline] Failed to send interactive: %s', exc, extra={'message_id': str(message.id)})

        # Caminho B: resposta de texto (enfileirada)
        if not response_sent and orchestrator_response.content:
            try:
                from ..tasks import send_agent_response
                response_source = getattr(
                    getattr(orchestrator_response, 'source', None),
                    'value',
                    'handler',
                )
                self._mark_processed_by_agent(message)
                send_agent_response.delay(
                    str(event.account.id),
                    message.from_number,
                    orchestrator_response.content,
                    str(message.whatsapp_message_id),
                    f'unified_{response_source}',
                )
                logger.info(
                    '[pipeline] Text response queued (%.0fms)', orchestrator_ms,
                    extra={
                        'pipeline.source': response_source,
                        'pipeline.duration_ms': orchestrator_ms,
                        'message_id': str(message.id),
                    },
                )
                response_sent = True
            except Exception as exc:
                orchestrator_error = exc
                logger.error('[pipeline] Failed to queue text response: %s', exc, extra={'message_id': str(message.id)})

        return response_sent, orchestrator_error

    def _try_fallback_agent(self, event, message, context, llm_enabled) -> bool:
        """Fallback: enfileira agente LLM direto. Retorna True se enfileirou."""
        from apps.automation.services.context_service import AutomationContextService

        if message.processed_by_agent:
            return False
        agent = AutomationContextService.get_default_agent(context=context)
        if not (llm_enabled and agent is not None):
            return False
        try:
            current_app.send_task(
                'apps.whatsapp.tasks.process_message_with_agent',
                args=[str(message.id)],
                queue='default',
                countdown=0,
            )
            logger.info(
                '[pipeline] Fallback agent enqueued',
                extra={'pipeline.source': 'agent_fallback', 'message_id': str(message.id)},
            )
            return True
        except Exception as exc:
            logger.error('[pipeline] Failed to enqueue agent fallback: %s', exc, exc_info=True, extra={'message_id': str(message.id)})
            return False

    @staticmethod
    def _linha_de_item_do_catalogo(produto, quantidade, preco_da_meta=None):
        """Uma linha do resumo do pedido de catálogo. Devolve (linha, subtotal).

        🚨 O preço vem da LOJA (`preco_vigente()`, que já resolve a promoção
        do dia), NUNCA do payload da Meta.

        31/08, Dênia: o feed da Meta tinha a Almôndega Premium a R$ 40,90 e a
        loja cobrava R$ 35,99. O código já percebia a divergência — e usava o
        valor da Meta assim mesmo, então a mesma conversa mostrou R$ 40,90 no
        resumo do catálogo e R$ 35,99 no resumo do pedido, 15 segundos depois.

        O pedido de verdade sempre usou o preço da loja (só `product_id` e
        `quantity` seguem adiante). Quem mentia era a mensagem. E na direção
        oposta — feed mais barato que a loja — o cliente veria um preço e
        pagaria outro, maior.

        A divergência continua virando WARNING: é sintoma de feed velho, e
        alguém precisa saber para republicar o catálogo.
        """
        from decimal import Decimal

        quantidade = max(1, int(quantidade or 1))
        # `preco_vigente()` e não `price`: na quarta da Almôndega o resumo
        # tem que mostrar o mesmo R$ 30,75 que a loja cobra.
        preco = Decimal(str(produto.preco_vigente() or 0))

        if preco_da_meta is not None:
            try:
                da_meta = Decimal(str(preco_da_meta))
                if abs(da_meta - preco) >= Decimal('0.01'):
                    logger.warning(
                        '[catalog_order] Preço do catálogo da Meta diverge da loja: '
                        'produto=%s meta=%s loja=%s — o resumo usa o da LOJA; '
                        'republique o feed',
                        produto.id, da_meta, preco,
                    )
            except (TypeError, ValueError, ArithmeticError):
                pass

        subtotal = (preco * quantidade).quantize(Decimal('0.01'))
        return f"• {quantidade}x {produto.name} — {moeda(subtotal)}", subtotal

    @staticmethod
    def _resumo_do_pedido_de_catalogo(product_items) -> str:
        """O que o cliente pediu, com o que veio no payload da Meta.

        O payload traz `product_retailer_id`, `quantity` e `item_price` — não
        traz o nome. Mesmo assim isso é suficiente para o atendente reconhecer
        o pedido pelo valor e fechar na mão, que é melhor que perder a venda.
        """
        linhas = []
        total = 0.0
        for item in product_items or []:
            try:
                qtd = max(1, int(item.get('quantity') or 1))
            except (TypeError, ValueError):
                qtd = 1
            try:
                preco = float(item.get('item_price') or 0)
            except (TypeError, ValueError):
                preco = 0.0
            subtotal = preco * qtd
            total += subtotal
            linhas.append(f"• {qtd}x — {moeda(subtotal)}")
        if total:
            linhas.append(f"\n💰 *Total:* {moeda(total)}")
        return '\n'.join(linhas)

    @staticmethod
    def _forcar_atendimento_humano(message, motivo=''):
        """Passa a conversa para humano de verdade.

        `mode='human'` é o que faz o painel destacar a conversa E o que faz o
        bot parar de responder por cima do atendente. Sem isto, "vou chamar um
        atendente" era só texto: ninguém era chamado.
        """
        conversa = getattr(message, 'conversation', None)
        if conversa is None:
            return False
        try:
            from apps.conversations.services import ConversationService

            # Com motivo: sem ele a fila mostrava "Synced from conversation
            # mode switch" e o atendente não sabia que era pedido de catálogo.
            ConversationService().switch_to_human(
                str(conversa.id),
                motivo=f'O bot não conseguiu tratar o pedido do catálogo ({motivo})',
            )
            logger.info(
                '[handoff] Conversa passada para humano (%s)',
                motivo,
                extra={'conversation_id': str(conversa.id)},
            )
            return True
        except Exception as exc:
            logger.error(
                '[handoff] Falha ao passar para humano: %s', exc,
                exc_info=True,
                extra={'conversation_id': str(conversa.id)},
            )
            return False

    def _build_catalog_order_response(self, event, message, company_profile=None, store=None):
        """Handle native WhatsApp catalog order payloads without involving the LLM."""
        order = (message.content or {}).get('order') or {}
        product_items = order.get('product_items') or []
        if not product_items:
            return None

        from apps.automation.services import UnifiedResponse
        from apps.automation.services.unified_service import ResponseSource
        from apps.automation.services import get_session_manager
        from apps.stores.models import StoreProduct

        if store is None:
            store = getattr(event.account, 'store', None)

        if not store:
            # Mesmo beco sem saída do caso acima: prometia atendente e não
            # chamava. Aqui o cliente não tem culpa nenhuma — é config nossa.
            logger.error(
                '[catalog_order] Loja não identificada para a conta %s',
                getattr(event.account, 'id', '?'),
                extra={'message_id': str(message.id)},
            )
            self._forcar_atendimento_humano(message, motivo='catalogo_sem_loja')
            return UnifiedResponse(
                content="Recebi seu pedido! 🫶\nSó um instante que já confirmo os itens com você",
                source=ResponseSource.HANDLER,
                metadata={
                    'intent': 'catalog_order',
                    'error': 'store_not_found',
                    'handoff': True,
                },
            )

        retailer_ids = [
            str(item.get('product_retailer_id'))
            for item in product_items
            if item.get('product_retailer_id')
        ]
        products = resolve_catalog_products(store, retailer_ids)
        combos = resolve_catalog_combos(store, [r for r in retailer_ids if r not in products])

        pending_items = []
        item_lines = []
        missing_items = []
        total = 0.0

        for item in product_items:
            product_id = str(item.get('product_retailer_id') or '')
            try:
                quantity = max(1, int(item.get('quantity') or 1))
            except (TypeError, ValueError):
                quantity = 1

            product = products.get(product_id)
            if not product and product_id in combos:
                # Combo sem escolha entra com as partes preenchidas. Combo com
                # escolha não dá para montar pelo catálogo: segue como item
                # não reconhecido (o humano fecha) até ter montagem aqui.
                from apps.stores.services.selecao_de_combo import item_do_combo

                combo = combos[product_id]
                linha_do_combo = item_do_combo(combo, quantity)
                if linha_do_combo is not None:
                    subtotal = float(combo.price) * quantity
                    pending_items.append({
                        **linha_do_combo,
                        'unit_price': float(combo.price),
                        'price_source': 'whatsapp_catalog',
                    })
                    total += subtotal
                    item_lines.append(f"• {quantity}x {combo.name} — {moeda(subtotal)}")
                    continue
            if not product:
                missing_items.append(product_id)
                continue

            # A LOJA manda no preço — o feed da Meta envelhece e mentia na tela.
            linha, line_total = self._linha_de_item_do_catalogo(
                product, quantity, preco_da_meta=item.get('item_price'),
            )
            unit_price = float(product.preco_vigente())

            pending_items.append({
                'product_id': str(product.id),
                'quantity': quantity,
                'unit_price': unit_price,
                'price_source': 'whatsapp_catalog',
            })
            total += float(line_total)
            item_lines.append(linha)

        if not pending_items:
            # Beco sem saída: a mensagem prometia um atendente e NÃO chamava
            # ninguém — o pedido morria ali. Acontece quando o WABA está
            # ligado num catálogo feito à mão, cujos retailer_ids a Meta gera
            # e não têm relação com os nossos produtos (06/ago: `kqvvc3txuf`,
            # pedido da Margô, R$ 39,99 perdidos).
            #
            # Não dá para resolver o item por código. Dá para não perder o
            # cliente: passa para humano DE VERDADE e entrega ao atendente o
            # que veio no payload, para ele fechar na mão.
            logger.warning(
                '[catalog_order] Nenhum produto casou — handoff humano. ids=%s',
                missing_items,
                extra={'message_id': str(message.id), 'store_id': str(store.id)},
            )
            self._forcar_atendimento_humano(message, motivo='catalogo_sem_correspondencia')

            resumo = self._resumo_do_pedido_de_catalogo(product_items)
            return UnifiedResponse(
                content=(
                    "Recebi seu pedido! 🫶\n"
                    f"{resumo}\n"
                    "Só um instante que já confirmo os itens com você"
                ),
                source=ResponseSource.HANDLER,
                metadata={
                    'intent': 'catalog_order',
                    'missing_items': missing_items,
                    'handoff': True,
                },
            )

        try:
            session_manager = get_session_manager(company_profile or store or event.account, message.from_number)
            session_manager.save_pending_order_items(pending_items)
        except Exception as exc:
            logger.error(
                '[catalog_order] Failed to save pending items: %s',
                exc,
                exc_info=True,
                extra={'message_id': str(message.id)},
            )

        delivery_enabled = getattr(store, 'delivery_enabled', True)
        pickup_enabled = getattr(store, 'pickup_enabled', True)
        buttons = []
        if delivery_enabled:
            buttons.append({'id': 'order_delivery', 'title': '🛵 Entrega'})
        if pickup_enabled:
            buttons.append({'id': 'order_pickup', 'title': '🏪 Retirada'})
        if not buttons:
            buttons = [{'id': 'order_delivery', 'title': '🛵 Entrega'}]

        body = (
            "Recebi seu pedido pelo catalogo:\n\n"
            f"{chr(10).join(item_lines)}\n\n"
            f"Total dos itens: *{moeda(total)}*\n\n"
            "Como prefere receber?"
        )

        return UnifiedResponse(
            content=body,
            source=ResponseSource.HANDLER,
            buttons=buttons,
            metadata={
                'intent': 'catalog_order',
                'catalog_id': order.get('catalog_id'),
                'missing_items': missing_items,
            },
            interactive_type='buttons',
            interactive_data={'body': body, 'buttons': buttons},
        )

    def _is_llm_enabled_for_account(self, account: WhatsAppAccount, conversation=None) -> bool:
        from apps.automation.services.context_service import AutomationContextService

        context = AutomationContextService.resolve(
            account=account,
            conversation=conversation,
            create_profile=False,
        )
        return AutomationContextService.is_ai_enabled(
            context=context,
            conversation=conversation,
        )

    def _send_unified_interactive(self, event, message, unified_response) -> None:
        """Send interactive messages produced by the unified service."""
        from .message_service import MessageService

        svc = MessageService()
        account_id = str(event.account.id)
        interactive_data = unified_response.interactive_data or {}
        header = unified_response.header or interactive_data.get('header')
        footer = unified_response.footer or interactive_data.get('footer')

        if isinstance(header, str):
            header = {'type': 'text', 'text': header}

        if unified_response.interactive_type == 'location_request':
            try:
                svc.send_location_request(
                    account_id=account_id,
                    to=message.from_number,
                    body_text=interactive_data.get('body') or unified_response.content,
                    reply_to=str(message.whatsapp_message_id),
                )
            except Exception as exc:
                # Botão recusado (versão antiga do app, API): vai o texto do Anexar → Localização.
                logger.warning(
                    '[pipeline] Location request send failed, falling back to text: %s',
                    exc,
                    extra={'message_id': str(message.id)},
                )
                svc.send_text_message(
                    account_id=account_id,
                    to=message.from_number,
                    text=interactive_data.get('fallback_text') or unified_response.content,
                    reply_to=str(message.whatsapp_message_id),
                )
            return

        if unified_response.interactive_type == 'cta_url':
            corpo = interactive_data.get('body') or unified_response.content
            try:
                svc.send_cta_url(
                    account_id=account_id,
                    to=message.from_number,
                    body_text=corpo,
                    url=interactive_data.get('url'),
                    display_text=interactive_data.get('display_text') or 'Ver cardápio',
                    header_image_url=interactive_data.get('header_image_url'),
                    footer=footer,
                    reply_to=str(message.whatsapp_message_id),
                )
            except Exception as exc:
                # Foto fora do ar ou botão recusado: vai o texto com o link.
                logger.warning(
                    '[pipeline] CTA URL send failed, falling back to text with link: %s',
                    exc, extra={'message_id': str(message.id)},
                )
                svc.send_text_message(
                    account_id=account_id,
                    to=message.from_number,
                    text=unified_response.content or f"{corpo}\n{interactive_data.get('url')}",
                    reply_to=str(message.whatsapp_message_id),
                )
            return

        if unified_response.interactive_type == 'catalog_message':
            capa = interactive_data.get('thumbnail_product_retailer_id')

            def _catalogo(capa_da_vez):
                svc.send_catalog_message(
                    account_id=account_id,
                    to=message.from_number,
                    body_text=interactive_data.get('body') or unified_response.content,
                    footer=footer,
                    thumbnail_product_retailer_id=capa_da_vez,
                    reply_to=str(message.whatsapp_message_id),
                )

            try:
                try:
                    _catalogo(capa)
                except Exception as exc_capa:
                    if not capa:
                        raise
                    # SKU da capa saiu do catálogo: vai sem capa (foto do 1º
                    # item) em vez de perder o carrinho nativo por causa da foto.
                    logger.warning(
                        '[pipeline] Catalog thumbnail %s refused, sending without it: %s',
                        capa, exc_capa, extra={'message_id': str(message.id)},
                    )
                    _catalogo(None)
                return
            except Exception as exc:
                logger.warning(
                    '[pipeline] Catalog message send failed, falling back to WhatsApp list: %s',
                    exc,
                    extra={'message_id': str(message.id)},
                )
                fallback_sections = interactive_data.get('fallback_sections') or []
                if fallback_sections:
                    svc.send_interactive_list(
                        account_id=account_id,
                        to=message.from_number,
                        body_text=interactive_data.get('body') or unified_response.content,
                        button_text='Ver opcoes',
                        sections=fallback_sections,
                        footer=footer,
                        reply_to=str(message.whatsapp_message_id),
                    )
                return

        if unified_response.interactive_type == 'product_list':
            try:
                svc.send_product_list(
                    account_id=account_id,
                    to=message.from_number,
                    sections=interactive_data.get('sections', []),
                    body_text=interactive_data.get('body') or unified_response.content,
                    catalog_id=interactive_data.get('catalog_id'),
                    header_text=header.get('text') if isinstance(header, dict) else header,
                    footer=footer,
                    reply_to=str(message.whatsapp_message_id),
                )
                return
            except Exception as exc:
                logger.warning(
                    '[pipeline] Product list send failed, falling back to WhatsApp list: %s',
                    exc,
                    extra={'message_id': str(message.id)},
                )
                fallback_sections = interactive_data.get('fallback_sections') or []
                if fallback_sections:
                    svc.send_interactive_list(
                        account_id=account_id,
                        to=message.from_number,
                        body_text=interactive_data.get('body') or unified_response.content,
                        button_text=interactive_data.get('button', 'Ver opcoes'),
                        sections=fallback_sections,
                        header=header.get('text') if isinstance(header, dict) else header,
                        footer=footer,
                        reply_to=str(message.whatsapp_message_id),
                    )
                    return

        if unified_response.interactive_type == 'list':
            svc.send_interactive_list(
                account_id=account_id,
                to=message.from_number,
                body_text=interactive_data.get('body') or unified_response.content,
                button_text=interactive_data.get('button', 'Ver opcoes'),
                sections=interactive_data.get('sections', []),
                header=header.get('text') if isinstance(header, dict) else header,
                footer=footer,
                reply_to=str(message.whatsapp_message_id),
            )
            return

        if unified_response.interactive_type == 'buttons' or unified_response.buttons:
            svc.send_interactive_buttons(
                account_id=account_id,
                to=message.from_number,
                body_text=interactive_data.get('body') or unified_response.content,
                buttons=interactive_data.get('buttons') or unified_response.buttons or [],
                header=header,
                footer=footer,
                reply_to=str(message.whatsapp_message_id),
            )
            return

        svc.send_text_message(
            account_id=account_id,
            to=message.from_number,
            text=unified_response.content,
            reply_to=str(message.whatsapp_message_id),
        )
    def _extract_name_from_message(self, text: str) -> str:
        """Extract name from message patterns like 'my name is John', 'sou o Carlos', etc."""
        import re
        
        text_lower = text.lower().strip()
        
        # Patterns to match name introductions
        patterns = [
            r'meu nome [Ã©|e]\s+(.+)',
            r'meu nome eh\s+(.+)',
            r'sou (?:o|a)\s+(.+)',
            r'(?:o|a) meu nome [Ã©|e]\s+(.+)',
            r'pode me chamar de\s+(.+)',
            r'(?:eu sou|sou)\s+(.+)',
        ]
        
        for pattern in patterns:
            match = re.search(pattern, text_lower)
            if match:
                name = match.group(1).strip()
                # Remove punctuation at the end
                name = re.sub(r'[.!?;,]$', '', name)
                # Capitalize first letter of each word
                name = name.title()
                if len(name) > 1 and len(name) < 50:  # Reasonable name length
                    return name
        
        return ""

    def _process_inbound_message(self, event: WebhookEvent) -> Optional[Message]:
        """Process an inbound message event."""
        payload = event.payload
        message_data = payload.get('message', {})
        contact_data = payload.get('contact', {})
        
        if not message_data:
            logger.warning(f"No message data in event {event.id}")
            return None
        
        # Extract message details
        whatsapp_message_id = message_data.get('id')
        from_number = message_data.get('from')
        timestamp = message_data.get('timestamp')
        message_type = message_data.get('type', 'unknown')
        
        # Check for duplicate message
        existing = Message.objects.filter(whatsapp_message_id=whatsapp_message_id).first()
        if existing:
            logger.info(f"Duplicate message ignored: {whatsapp_message_id}")
            return existing
        
        # Extract text content based on message type (parsing + side effects de
        # media/location ficam encapsulados em _build_message_content).
        text_body, content, media_id, media_url, media_mime_type, media_sha256 = (
            self._build_message_content(event, message_data, message_type, from_number)
        )

        logger.info(
            "[_process_inbound_message] Parsed inbound payload: type=%s text_len=%s context_id=%s",
            message_type,
            len(text_body or ''),
            message_data.get('context', {}).get('id', ''),
        )
        if message_type in {'text', 'interactive', 'button'} and not (text_body or '').strip():
            logger.warning(
                "[_process_inbound_message] Inbound message has empty text_body: type=%s message_id=%s",
                message_type,
                whatsapp_message_id,
            )
        
        # Get or create conversation
        logger.info("[_process_inbound_message] About to create conversation: account=%s, phone=%s",
                    event.account.id, mask_phone(from_number))
        try:
            conversation = self._get_or_create_conversation(
                account=event.account,
                phone_number=from_number,
                contact_name=contact_data.get('profile', {}).get('name', '')
            )
            contact_update_fields = []
            wa_id = contact_data.get('wa_id') or ''
            profile_name = contact_data.get('profile', {}).get('name', '')
            if wa_id and conversation.wa_id != wa_id:
                conversation.wa_id = wa_id
                contact_update_fields.append('wa_id')
            if profile_name and conversation.contact_name != profile_name:
                conversation.contact_name = profile_name
                conversation.profile_name_last_seen_at = timezone.now()
                contact_update_fields.extend(['contact_name', 'profile_name_last_seen_at'])
            elif profile_name:
                conversation.profile_name_last_seen_at = timezone.now()
                contact_update_fields.append('profile_name_last_seen_at')
            if contact_update_fields:
                conversation.save(update_fields=list(dict.fromkeys(contact_update_fields + ['updated_at'])))
            logger.info(f"[_process_inbound_message] Conversation created/retrieved: id={conversation.id}")
        except Exception as conv_error:
            logger.error(f"[_process_inbound_message] Failed to create conversation: {conv_error}", exc_info=True)
            raise
        
        # Create message
        message = Message.objects.create(
            account=event.account,
            conversation=conversation,
            whatsapp_message_id=whatsapp_message_id,
            direction=Message.MessageDirection.INBOUND,
            message_type=self._map_message_type(message_type),
            status=Message.MessageStatus.DELIVERED,
            from_number=from_number,
            to_number=event.account.phone_number,
            content=content,
            text_body=text_body,
            media_id=media_id,
            media_url=media_url,
            media_mime_type=media_mime_type,
            media_sha256=media_sha256,
            context_message_id=message_data.get('context', {}).get('id', ''),
            delivered_at=timezone.now(),
            metadata={
                'timestamp': timestamp,
                'contact': contact_data
            }
        )
        
        # Link event to message
        event.related_message = message
        event.save(update_fields=['related_message'])
        
        # Update conversation
        conversation.last_message_at = timezone.now()
        conversation.last_customer_message_at = timezone.now()
        conversation.save(update_fields=['last_message_at', 'last_customer_message_at', 'updated_at'])
        
        # Broadcast to connected clients
        self._broadcast_new_message(event.account, message, conversation, contact_data)
        
        logger.info(f"Processed inbound message: {message.id} from {from_number}")
        return message

    def _build_message_content(self, event, message_data, message_type, from_number):
        """Parse o payload inbound por tipo de mensagem.

        Retorna a tupla (text_body, content, media_id, media_url,
        media_mime_type, media_sha256). Mantém os efeitos colaterais originais:
        download de media e persistência do pin de localização como UserAddress.
        """
        text_body = ''
        content = {}
        media_id = ''
        media_url = ''
        media_mime_type = ''
        media_sha256 = ''

        if message_type == 'text':
            text_body = message_data.get('text', {}).get('body', '')
            content = {'text': text_body}
        elif message_type in ['image', 'video', 'audio', 'document', 'sticker']:
            media_data = message_data.get(message_type, {})
            media_id = media_data.get('id', '')
            media_mime_type = media_data.get('mime_type', '')
            text_body = media_data.get('caption', '')
            content = {message_type: media_data}
            media_url, media_sha256, media_bytes = self._baixar_midia(event.account, media_id, media_mime_type)
            if message_type == 'audio':
                # O bot ouve: a voz vira o texto da mensagem e segue o caminho
                # de qualquer mensagem escrita (rajada, handlers, LLM). Sem
                # transcrição o áudio fica como antes — inbox sim, bot calado.
                from apps.whatsapp.services import transcricao_de_audio
                transcricao = transcricao_de_audio.transcrever(media_bytes)
                if transcricao:
                    text_body = transcricao
                    content = {message_type: {**media_data, 'transcricao': transcricao}}
            elif message_type == 'image':
                # O bot vê (14/12, Nair e a foto da Basic Lombo): produto do
                # cardápio na foto vira texto e segue como mensagem escrita.
                # Sem produto reconhecido, a foto fica como antes.
                from apps.whatsapp.services import leitura_de_imagem
                produtos = leitura_de_imagem.produtos_na_foto(
                    media_bytes, media_mime_type,
                    leitura_de_imagem.nomes_do_cardapio(getattr(event.account, 'store', None)),
                )
                if produtos:
                    text_body = f"{text_body} 📷 {' ou '.join(produtos)}".strip()
                    content = {message_type: {**media_data, 'produtos_na_foto': produtos}}
        elif message_type == 'location':
            text_body, content = self._parse_location_content(event, message_data, from_number)
        elif message_type == 'contacts':
            contacts = message_data.get('contacts', [])
            content = {'contacts': contacts}
            text_body = f"\U0001f464 {len(contacts)} contato(s)"
        elif message_type == 'interactive':
            interactive = message_data.get('interactive', {})
            content = {'interactive': interactive}
            # Extract button/list reply
            if 'button_reply' in interactive:
                text_body = interactive['button_reply'].get('title', '')
            elif 'list_reply' in interactive:
                text_body = interactive['list_reply'].get('title', '')
        elif message_type == 'button':
            button = message_data.get('button', {})
            text_body = button.get('text', '')
            content = {'button': button}
        elif message_type == 'reaction':
            reaction = message_data.get('reaction', {})
            content = {'reaction': reaction}
            # 👍 de verdade. O default era o mesmo emoji corrompido do
            # carrinho — UTF-8 lido como latin-1 e colado no fonte.
            text_body = reaction.get('emoji', '👍')
        elif message_type == 'order':
            order = message_data.get('order', {})
            content = {'order': order}
            # 🛒 de verdade: o literal aqui era o emoji corrompido (UTF-8 lido
            # como latin-1) que alguém colou no fonte, e o texto estava em
            # inglês — num painel que o lojista brasileiro lê.
            _qtd_itens = len(order.get('product_items', []))
            text_body = (
                f"🛒 Pedido pelo catálogo: {_qtd_itens} "
                f"{'item' if _qtd_itens == 1 else 'itens'}"
            )
        else:
            content = message_data

        return text_body, content, media_id, media_url, media_mime_type, media_sha256

    def _parse_location_content(self, event, message_data, from_number):
        """Parse mensagem de localização e persiste o pin como UserAddress.

        A persistência é best-effort e não bloqueia o fluxo (mesma semântica
        do código original).
        """
        location = message_data.get('location', {})
        content = {'location': location}
        location_label = location.get('name') or location.get('address') or 'Localizacao'
        text_body = f"\U0001f4cd {location_label}"
        # Salvar pin como UserAddress do cliente (sem bloquear o fluxo)
        _lat = location.get('latitude')
        _lng = location.get('longitude')
        if _lat is not None and _lng is not None:
            self._save_whatsapp_location_as_address(
                phone=from_number,
                account=event.account,
                lat=float(_lat),
                lng=float(_lng),
            )
        return text_body, content

    @staticmethod
    def _save_whatsapp_location_as_address(phone: str, account, lat: float, lng: float) -> None:
        """
        Salva o pin de localização do WhatsApp como UserAddress do cliente.

        Faz reverse geocode via GoogleMapsProvider e cria/atualiza o registro.
        Falhas são silenciosas para não bloquear o pipeline principal.
        """
        try:
            from apps.users.models import UnifiedUser, UserAddress
            from apps.stores.models import Store
            from apps.stores.services.geo.google_provider import GoogleMapsProvider

            unified_user = UnifiedUser.objects.filter(phone_number__in=UnifiedUser._phone_candidates(phone)).first()
            if not unified_user:
                logger.debug("_save_whatsapp_location_as_address: UnifiedUser not found for %s", phone)
                return

            # Descobrir a loja vinculada ao account
            store = Store.objects.filter(whatsapp_account=account).first()
            if not store:
                logger.debug("_save_whatsapp_location_as_address: no Store for account %s", account.id)
                return

            # Reverse geocode
            address_data: dict = {}
            try:
                geo = GoogleMapsProvider()
                result = geo.reverse_geocode(lat, lng)
                if result:
                    address_data = result
            except Exception as geo_exc:
                logger.warning("_save_whatsapp_location_as_address: reverse_geocode failed: %s", geo_exc)

            # reverse_geocode retorna address_components como dict aninhado
            components = address_data.get('address_components') or {}
            if isinstance(components, dict):
                street       = components.get('street', '')
                number       = components.get('number', '')
                neighborhood = components.get('neighborhood', '')
                city         = components.get('city', '')
                state        = components.get('state_code') or components.get('state', '')
            else:
                street = number = neighborhood = city = state = ''

            UserAddress.objects.update_or_create(
                unified_user=unified_user,
                tenant=store,
                label='WhatsApp',
                defaults={
                    'street':       street,
                    'number':       number,
                    'neighborhood': neighborhood,
                    'city':         city,
                    'state':        state,
                    'lat':          lat,
                    'lng':          lng,
                },
            )
            logger.info(
                "_save_whatsapp_location_as_address: saved address for user=%s store=%s",
                unified_user.id,
                store.slug,
            )
        except Exception as exc:
            logger.warning("_save_whatsapp_location_as_address: unexpected error: %s", exc, exc_info=True)

    def _process_status_update(self, event: WebhookEvent) -> Optional[Message]:
        """Process a message status update event."""
        payload = event.payload
        
        whatsapp_message_id = payload.get('id')
        status = payload.get('status')
        timestamp = payload.get('timestamp')
        recipient_id = payload.get('recipient_id')
        
        if not whatsapp_message_id or not status:
            logger.warning(f"Invalid status update in event {event.id}")
            return None
        
        # Find the message
        message = Message.objects.filter(whatsapp_message_id=whatsapp_message_id).first()
        
        if not message:
            logger.warning(f"Message not found for status update: {whatsapp_message_id}")
            return None
        
        # Map Meta status to our status
        status_map = {
            'sent': Message.MessageStatus.SENT,
            'delivered': Message.MessageStatus.DELIVERED,
            'read': Message.MessageStatus.READ,
            'failed': Message.MessageStatus.FAILED,
        }
        
        new_status = status_map.get(status)
        if not new_status:
            logger.warning(f"Unknown status: {status}")
            return message
        
        # Only update if status is "higher" (sent < delivered < read)
        status_order = ['pending', 'sent', 'delivered', 'read', 'failed']
        current_idx = status_order.index(message.status) if message.status in status_order else 0
        new_idx = status_order.index(new_status) if new_status in status_order else 0
        
        if new_idx <= current_idx and new_status != 'failed':
            logger.debug(f"Ignoring status update {status} for message {message.id} (current: {message.status})")
            return message
        
        # Update message status
        message.status = new_status
        update_fields = ['status', 'updated_at']
        
        # Set timestamp fields
        status_time = timezone.now()
        if timestamp:
            try:
                import datetime as _dt
                status_time = _dt.datetime.fromtimestamp(int(timestamp), tz=_dt.timezone.utc)
            except (ValueError, TypeError):
                pass
        
        if new_status == Message.MessageStatus.SENT:
            message.sent_at = status_time
            update_fields.append('sent_at')
        elif new_status == Message.MessageStatus.DELIVERED:
            message.delivered_at = status_time
            update_fields.append('delivered_at')
        elif new_status == Message.MessageStatus.READ:
            message.read_at = status_time
            update_fields.append('read_at')
        elif new_status == Message.MessageStatus.FAILED:
            message.failed_at = status_time
            update_fields.append('failed_at')
            # Extract error info if available
            errors = payload.get('errors', [])
            if errors:
                message.error_code = str(errors[0].get('code', ''))
                message.error_message = errors[0].get('title', '')
                update_fields.extend(['error_code', 'error_message'])
        
        message.save(update_fields=update_fields)
        
        # Link event to message
        event.related_message = message
        event.save(update_fields=['related_message'])
        
        # O MESMO recibo alimenta os contadores da campanha. Sem esta linha,
        # `Campaign.messages_delivered` era estruturalmente zero — nenhuma
        # outra parte do código escrevia nele, e as campanhas concluídas da Cê
        # Saladas apareciam com "0 entregues" no painel de 08/ago.
        #
        # Falha em silêncio de propósito: recibo de conversa normal do inbox
        # não pertence a campanha nenhuma, e é a imensa maioria deles.
        try:
            from apps.campaigns.services.recibos import registrar_recibo

            registrar_recibo(
                whatsapp_message_id,
                status,
                erro=(payload.get('errors') or [None])[0],
            )
        except Exception:  # pragma: no cover - contabilidade não derruba webhook
            logger.exception('Falha ao registrar recibo de campanha')

        # Broadcast status update
        self.broadcast.broadcast_status_update(
            account_id=str(event.account.id),
            message_id=str(message.id),
            status=new_status,
            whatsapp_message_id=whatsapp_message_id,
            timestamp=status_time
        )
        
        logger.info(f"Updated message {message.id} status to {new_status}")
        return message

    def _process_error(self, event: WebhookEvent) -> None:
        """Process an error event."""
        payload = event.payload
        
        error_code = str(payload.get('code', ''))
        error_title = payload.get('title', 'Unknown error')
        error_message = payload.get('message', '')
        error_details = payload.get('error_data', {})
        
        logger.error(f"WhatsApp API error: {error_code} - {error_title}: {error_message}")
        
        # Broadcast error to clients
        self.broadcast.broadcast_error(
            account_id=str(event.account.id),
            error_code=error_code,
            error_message=f"{error_title}: {error_message}" if error_message else error_title
        )

    def _get_or_create_conversation(
        self,
        account: WhatsAppAccount,
        phone_number: str,
        contact_name: str = ''
    ):
        """Get or create a conversation for a phone number.
        
        Uses transaction-safe approach to handle race conditions where multiple
        webhook events try to create a conversation for the same phone number simultaneously.
        """
        from apps.conversations.models import Conversation
        from apps.whatsapp.services.fusao_de_conversas import obter_ou_criar_conversa

        # A thread da pessoa nesta conta, em QUALQUER forma do telefone. O
        # envio (MessageService) adotou isto em 10/ago; a entrada continuou só
        # com `normalize_phone_number`, que ACRESCENTA o nono dígito. Quando a
        # conversa existente era a forma sem o 9, a mensagem recebida abria uma
        # segunda aba: a Gabriela Ribeiro ficou com uma aba de mensagens dela e
        # outra só de notificações de status (09/set).
        logger.info("[_get_or_create_conversation] START - account=%s, phone=%s",
                    account.id, mask_phone(phone_number))

        try:
            conversation, created = obter_ou_criar_conversa(
                account,
                phone_number,
                defaults={
                    'contact_name': contact_name,
                    'status': Conversation.ConversationStatus.OPEN,
                    'mode': Conversation.ConversationMode.AUTO
                }
            )

            if created:
                logger.info(f"[_get_or_create_conversation] NEW conversation created: {conversation.id}")
                # Broadcast new conversation
                self.broadcast.broadcast_conversation_update(
                    account_id=str(account.id),
                    conversation={
                        'id': str(conversation.id),
                        'phone_number': conversation.phone_number,
                        'contact_name': contact_name,
                        'wa_id': '',
                        'profile_picture': '',
                        'profile_picture_url': '',
                        'status': conversation.status,
                        'mode': conversation.mode,
                        'created_at': conversation.created_at.isoformat()
                    }
                )
            else:
                logger.info(f"[_get_or_create_conversation] EXISTING conversation retrieved: {conversation.id}")
            
            if contact_name and not conversation.contact_name:
                # Update contact name if we didn't have it
                logger.info(f"[_get_or_create_conversation] Updating contact_name to: {contact_name}")
                conversation.contact_name = contact_name
                conversation.save(update_fields=['contact_name', 'updated_at'])
            
            logger.info(f"[_get_or_create_conversation] SUCCESS - returning conversation: {conversation.id}")
            return conversation
            
        # A corrida (dois webhooks criando a mesma conversa) é tratada dentro de
        # `obter_ou_criar_conversa`, que relê a conversa depois do IntegrityError.
        except Exception as e:
            logger.error(f"[_get_or_create_conversation] Unexpected error: {e}", exc_info=True)
            raise

    def _broadcast_new_message(
        self,
        account: WhatsAppAccount,
        message: Message,
        conversation,
        contact_data: Dict[str, Any]
    ) -> None:
        """Broadcast a new message to connected clients."""
        message_dict = {
            'id': str(message.id),
            'whatsapp_message_id': message.whatsapp_message_id,
            'direction': message.direction,
            'message_type': message.message_type,
            'status': message.status,
            'from_number': message.from_number,
            'to_number': message.to_number,
            'text_body': message.text_body,
            'content': message.content,
            'media_id': message.media_id,
            'media_url': message.media_url,
            'media_mime_type': message.media_mime_type,
            'media_sha256': message.media_sha256,
            'created_at': message.created_at.isoformat(),
            'delivered_at': message.delivered_at.isoformat() if message.delivered_at else None,
        }
        
        contact_dict = {
            'wa_id': contact_data.get('wa_id', message.from_number),
            'name': contact_data.get('profile', {}).get('name', ''),
        }
        
        self.broadcast.broadcast_new_message(
            account_id=str(account.id),
            message=message_dict,
            conversation_id=str(conversation.id) if conversation else None,
            contact=contact_dict
        )

    def _map_message_type(self, meta_type: str) -> str:
        """Map Meta message type to our MessageType."""
        type_map = {
            'text': Message.MessageType.TEXT,
            'image': Message.MessageType.IMAGE,
            'video': Message.MessageType.VIDEO,
            'audio': Message.MessageType.AUDIO,
            'document': Message.MessageType.DOCUMENT,
            'sticker': Message.MessageType.STICKER,
            'location': Message.MessageType.LOCATION,
            'contacts': Message.MessageType.CONTACTS,
            'interactive': Message.MessageType.INTERACTIVE,
            'template': Message.MessageType.TEMPLATE,
            'reaction': Message.MessageType.REACTION,
            'button': Message.MessageType.BUTTON,
            'order': Message.MessageType.ORDER,
            'system': Message.MessageType.SYSTEM,
        }
        return type_map.get(meta_type, Message.MessageType.UNKNOWN)

    def _fetch_and_store_media(
        self,
        account: WhatsAppAccount,
        media_id: str,
        mime_type: str
    ) -> Tuple[str, str]:
        """Download media from WhatsApp and store it locally or on the configured storage."""
        url, sha256, _ = self._baixar_midia(account, media_id, mime_type)
        return url, sha256

    def _baixar_midia(
        self,
        account: WhatsAppAccount,
        media_id: str,
        mime_type: str
    ) -> Tuple[str, str, bytes]:
        """Como `_fetch_and_store_media`, devolvendo também os bytes (o áudio vai para a transcrição)."""
        if not media_id:
            return '', '', b''

        try:
            api_service = WhatsAppAPIService(account)
            url = api_service.get_media_url(media_id)
            if not url:
                return '', '', b''

            media_bytes = api_service.download_media(url)
            sha256 = hashlib.sha256(media_bytes).hexdigest()
            extension = mime_to_extension(mime_type)
            filename = f"whatsapp/{account.id}/{media_id}{extension}"

            if default_storage.exists(filename):
                return build_absolute_media_url(default_storage.url(filename)), sha256, media_bytes

            saved_path = default_storage.save(filename, ContentFile(media_bytes))
            return build_absolute_media_url(default_storage.url(saved_path)), sha256, media_bytes

        except Exception as exc:
            logger.warning(f"Failed to persist media {media_id}: {exc}")
            return '', '', b''
