"""
Conversation API views.
"""
import logging
from django.utils import timezone
from django.db.models import Case, CharField, Exists, F, Func, IntegerField, OuterRef, Q, Value, When
from django.db.models.functions import Lower
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from django.contrib.auth import get_user_model
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view
from apps.core.permissions import accessible_whatsapp_account_ids
from ..models import Conversation, ConversationNote
from ..services import ConversationService
from .serializers import (
    ConversationSerializer,
    ConversationNoteSerializer,
    UniversalConversationSerializer,
    SwitchModeSerializer,
    AddNoteSerializer,
    UpdateContextSerializer,
    TagSerializer,
    AssignAgentSerializer,
)
from apps.whatsapp.api.serializers import MessageSerializer

logger = logging.getLogger(__name__)
User = get_user_model()


class ConversationPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 200


def _search_token_variants(token):
    variants = {token}
    lower = token.lower()
    if lower == 'audio':
        variants.add('áudio')
    if lower == 'áudio':
        variants.add('audio')
    return variants


# Mesmo tamanho nas duas pontas: o `translate` do Postgres troca letra por letra.
_ACENTOS = 'áàâãäéèêëíìîïóòôõöúùûüçñ'
_SEM_ACENTO = 'aaaaaeeeeiiiiooooouuuucn'
_TIRA_ACENTO = str.maketrans(_ACENTOS, _SEM_ACENTO)


def _sem_acento(texto):
    return texto.lower().translate(_TIRA_ACENTO)


def _sem_acento_no_banco(campo):
    """`translate(lower(campo))`: casa "joao" com "João" sem a extensão unaccent."""
    return Func(Lower(campo), Value(_ACENTOS), Value(_SEM_ACENTO), function='translate',
                output_field=CharField())


def _buscar_conversas(queryset, search):
    """Cada palavra tem que casar o nome/telefone OU o texto de alguma mensagem.

    Quem casou pelo NOME vem primeiro. A busca também acha o texto das
    mensagens, e a lista ia só por última mensagem: buscando "ana", quem escreveu
    "semana" ou "banana" ontem empurrava as Anas para fora da primeira página
    (16/12, Cê: 238 resultados, 33 Anas, 26 delas fora da página).

    Mensagem por EXISTS e não JOIN: o JOIN repetia a conversa uma vez por
    mensagem casada (exigia distinct) e, com duas palavras, cruzava as mensagens
    entre si.
    """
    from apps.whatsapp.models import Message

    queryset = queryset.annotate(_nome_da_busca=_sem_acento_no_banco('contact_name'))
    casou_o_nome = Q()
    for token in search.split():
        no_nome = (
            Q(_nome_da_busca__contains=_sem_acento(token))
            | Q(phone_number__icontains=token)
            | Q(wa_id__icontains=token)
        )
        no_texto = Q()
        for variant in _search_token_variants(token):
            no_texto |= Q(text_body__icontains=variant)
        numa_mensagem = Exists(Message.objects.filter(no_texto, conversation=OuterRef('pk')))
        queryset = queryset.filter(no_nome | Q(numa_mensagem))
        casou_o_nome &= no_nome
    return queryset.annotate(
        _casou_o_nome=Case(When(casou_o_nome, then=Value(1)), default=Value(0), output_field=IntegerField()),
    ).order_by(
        '-_casou_o_nome',
        F('last_message_at').desc(nulls_last=True),
        '-created_at',
    )


def _accessible_conversations(user, store=None):
    from django.db.models import Count, IntegerField, Subquery, OuterRef
    from django.db.models.functions import Coalesce
    from apps.whatsapp.models.message import Message
    from apps.users.models import UnifiedUser

    def _contar_mensagens(**filtros):
        # Subquery, não Count('messages'): o JOIN com GROUP BY agregava o histórico
        # de todas as conversas da loja antes do LIMIT da página. Com 30 mil
        # mensagens a lista levava 8 s (02/nov). Assim conta só as linhas da página.
        return Coalesce(
            Subquery(
                Message.objects.filter(conversation=OuterRef('pk'), **filtros)
                .order_by().values('conversation').annotate(total=Count('pk')).values('total'),
                output_field=IntegerField(),
            ),
            0,
        )

    # Sem isto o serializer fazia, POR conversa: 3 queries em whatsapp_messages
    # (count/preview/unread) + 1 no handover (OneToOne) + 1 no unified_users = N+1.
    # handover via select_related; o resto via annotate/Subquery (1 query total).
    _last_msg = Message.objects.filter(conversation=OuterRef('pk')).order_by('-created_at')
    _unified = UnifiedUser.objects.filter(phone_number=OuterRef('phone_number')).values('id')
    # Nome de fallback: o WhatsApp só entrega o nome do perfil em mensagem
    # RECEBIDA. Conversa que a loja abriu disparando (campanha, notificação)
    # nasce sem `contact_name` e o inbox virava uma parede de números — 116 de
    # 182 conversas em 06/ago. Os 116 nomes já existiam em unified_users.
    _unified_name = UnifiedUser.objects.filter(
        phone_number=OuterRef('phone_number')
    ).values('name')
    queryset = Conversation.objects.select_related(
        'account', 'assigned_agent', 'handover'
    ).prefetch_related(
        'account__stores', 'account__company_profile'
    ).annotate(
        anno_message_count=_contar_mensagens(),
        anno_unread_count=_contar_mensagens(direction='inbound', read_at__isnull=True),
        anno_last_text=Subquery(_last_msg.values('text_body')[:1]),
        # Imagem, documento e áudio não têm text_body: sem o tipo, a última
        # mensagem virava preview VAZIO e a conversa parecia em branco na lista
        # (06/ago: 77 de 78 imagens e 40 de 41 documentos).
        anno_last_type=Subquery(_last_msg.values('message_type')[:1]),
        anno_unified_user_id=Subquery(_unified[:1]),
        anno_unified_name=Subquery(_unified_name[:1]),
    )
    # Conversa é mensagem de cliente: nenhuma flag de conta vê cross-tenant.
    account_ids = accessible_whatsapp_account_ids(user)
    queryset = queryset.filter(is_active=True, account_id__in=account_ids)

    # ORDENAÇÃO EXPLÍCITA — não confie no `ordering` do Meta aqui.
    # A lista já voltou na ordem arbitrária do Postgres: com paginação, a conversa
    # que acabou de chegar caía numa página qualquer e o painel mostrava no topo
    # uma conversa de dias atrás (06/ago: Lúcia às 13:18 sumida, Juliana de 05/ago
    # no topo).
    #
    # nulls_last: conversa sem nenhuma mensagem tem last_message_at NULL e no
    # Postgres DESC coloca NULL PRIMEIRO — ela ia furar a fila no topo do inbox.
    #
    # Sem distinct(): nada aqui multiplica linha, e ele impedia o Django de limpar
    # as anotações da query de contagem da paginação.
    return _restrict_to_store(queryset, store).order_by(
        F('last_message_at').desc(nulls_last=True),
        '-created_at',
    )


def _restrict_to_store(queryset, store):
    """Restringe o inbox à loja selecionada no painel.

    A fronteira por usuário acima é a de SEGURANÇA (o que ele pode alcançar);
    esta é a de CONTEXTO (o que ele está olhando agora). Faltava a segunda: um
    dono de três lojas recebia as conversas das três misturadas numa lista só,
    porque nada no ViewSet aceitava a loja e o painel não mandava.

    `store` só RESTRINGE — nunca amplia. Slug desconhecido devolve vazio em vez
    de "sem filtro", senão um erro de digitação viraria o bug de novo.
    """
    if not store:
        return queryset

    import uuid as uuid_module
    from django.db.models import Q
    from apps.stores.models import Store

    loja = Store.objects.filter(slug=str(store)).first()
    if loja is None:
        try:
            uuid_module.UUID(str(store))
            loja = Store.objects.filter(id=store).first()
        except (ValueError, AttributeError, TypeError):
            loja = None
    if loja is None:
        return queryset.none()

    # A conta pode estar ligada à loja pelo M2M `stores` ou pelo CompanyProfile.
    # Por subquery: JOIN no M2M duplicaria a conversa de conta ligada nas duas formas.
    from apps.whatsapp.models import WhatsAppAccount
    contas = WhatsAppAccount.objects.filter(
        Q(stores=loja) | Q(company_profile__store=loja)
    ).values('pk')
    return queryset.filter(account_id__in=contas)


@extend_schema_view(
    list=extend_schema(summary="List conversations"),
    retrieve=extend_schema(summary="Get conversation details"),
)
class ConversationViewSet(viewsets.ModelViewSet):
    """ViewSet for Conversation management."""
    serializer_class = ConversationSerializer
    pagination_class = ConversationPagination
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['account', 'status', 'mode', 'assigned_agent']

    def get_queryset(self):
        # `store` = loja selecionada no painel. Sem isso o dono de várias lojas
        # via as conversas de todas misturadas numa lista só.
        queryset = _accessible_conversations(
            self.request.user,
            store=(self.request.query_params.get('store') or '').strip() or None,
        )
        search = (self.request.query_params.get('search') or '').strip()
        if search:
            queryset = _buscar_conversas(queryset, search)
        return queryset

    @extend_schema(
        summary="List multichannel conversations",
        responses={200: UniversalConversationSerializer(many=True)},
    )
    @action(detail=False, methods=['get'])
    def universal(self, request):
        """Return a normalized conversations list across WhatsApp, Instagram and Messenger."""
        from apps.conversations.services import UniversalConversationService

        service = UniversalConversationService()
        rows = service.list_conversations(
            request.user,
            store=(request.query_params.get('store') or '').strip() or None,
        )

        page = self.paginate_queryset(rows)
        if page is not None:
            serializer = UniversalConversationSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = UniversalConversationSerializer(rows, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="Get conversation messages",
        description="Returns messages for this conversation ordered oldest to newest. Use before_id for infinite scroll.",
        responses={200: dict}
    )
    @action(detail=True, methods=['get'])
    def messages(self, request, pk=None):
        """Return a cursor-friendly message history for a WhatsApp conversation."""
        conversation = self.get_object()

        try:
            limit = int(request.query_params.get('limit', 50))
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, 100))

        queryset = conversation.messages.select_related(
            'account', 'conversation', 'conversation__assigned_agent'
        ).order_by('-created_at', '-id')

        before_id = request.query_params.get('before_id')
        if before_id:
            before_message = queryset.filter(id=before_id).first()
            if before_message:
                queryset = queryset.filter(
                    Q(created_at__lt=before_message.created_at) |
                    Q(created_at=before_message.created_at, id__lt=before_message.id)
                )

        rows = list(queryset[:limit + 1])
        has_more = len(rows) > limit
        rows = rows[:limit]
        next_before_id = str(rows[-1].id) if has_more and rows else None
        rows.reverse()

        return Response({
            'results': MessageSerializer(rows, many=True, context={'request': request}).data,
            'has_more': has_more,
            'next_before_id': next_before_id,
        })

    @extend_schema(
        summary="Checkout/session debug for a conversation",
        responses={200: dict},
    )
    @action(detail=True, methods=['get'])
    def checkout_debug(self, request, pk=None):
        """Return the deterministic checkout/session state for support debugging."""
        conversation = self.get_object()

        from apps.automation.models import CustomerSession
        from apps.automation.services.context_service import AutomationContextService
        from apps.core.utils import normalize_phone_number

        digits = ''.join(ch for ch in str(conversation.phone_number or '') if ch.isdigit())
        normalized = normalize_phone_number(digits) if digits else ''
        phone_candidates = [
            conversation.phone_number,
            digits,
            normalized,
            f'+{normalized}' if normalized else '',
        ]
        if normalized.startswith('55') and len(normalized) > 11:
            local = normalized[2:]
            phone_candidates.extend([local, f'+{local}'])
        phone_candidates = [value for value in dict.fromkeys(v for v in phone_candidates if v)]

        context = AutomationContextService.resolve(conversation=conversation)
        sessions = CustomerSession.objects.filter(phone_number__in=phone_candidates)
        if context.store:
            sessions = sessions.filter(company__store=context.store)
        elif context.profile:
            sessions = sessions.filter(company=context.profile)

        session = sessions.order_by('-updated_at').first()
        messages = conversation.messages.order_by('-created_at')[:10]

        return Response({
            'conversation': {
                'id': str(conversation.id),
                'phone_number': conversation.phone_number,
                'wa_id': conversation.wa_id,
                'contact_name': conversation.contact_name,
                'mode': conversation.mode,
                'status': conversation.status,
                'last_message_at': conversation.last_message_at,
            },
            'context': {
                'store_id': str(context.store.id) if context.store else None,
                'store_slug': context.store.slug if context.store else None,
                'profile_id': str(context.profile.id) if context.profile else None,
                'account_id': str(context.account.id) if context.account else None,
            },
            'phone_candidates': phone_candidates,
            'session': None if not session else {
                'id': str(session.id),
                'status': session.status,
                'phone_number': session.phone_number,
                'updated_at': session.updated_at,
                'last_activity_at': session.last_activity_at,
                'cart_total': str(session.cart_total),
                'cart_items_count': session.cart_items_count,
                'external_order_id': session.external_order_id,
                'has_pix_code': bool(session.pix_code),
                'cart_data': session.cart_data,
                'last_checkout_step': (session.cart_data or {}).get('last_checkout_step'),
                'checkout_snapshots': (session.cart_data or {}).get('checkout_snapshots') or [],
            },
            'recent_messages': [
                {
                    'id': str(message.id),
                    'created_at': message.created_at,
                    'direction': message.direction,
                    'type': message.message_type,
                    'status': message.status,
                    'processed_by_agent': message.processed_by_agent,
                    'text': message.text_body,
                    'metadata': message.metadata,
                }
                for message in messages
            ],
        })

    @extend_schema(
        summary="Switch to human mode",
        request=SwitchModeSerializer,
        responses={200: ConversationSerializer}
    )
    @action(detail=True, methods=['post'])
    def switch_to_human(self, request, pk=None):
        """Switch conversation to human mode."""
        conversation = self.get_object()
        serializer = SwitchModeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        service = ConversationService()
        agent = None
        
        agent_id = serializer.validated_data.get('agent_id')
        if agent_id:
            try:
                agent = User.objects.get(id=agent_id)
            except User.DoesNotExist:
                return Response(
                    {'error': 'Agent not found'},
                    status=status.HTTP_404_NOT_FOUND
                )
            # Mesma régua de assign_agent: só quem tem acesso à conta.
            if conversation.account_id not in set(accessible_whatsapp_account_ids(agent)):
                return Response(
                    {'error': 'Agent does not have access to this conversation'},
                    status=status.HTTP_403_FORBIDDEN,
                )

        conversation = service.switch_to_human(str(conversation.id), agent)
        return Response(ConversationSerializer(conversation).data)

    @extend_schema(
        summary="Switch to auto mode",
        responses={200: ConversationSerializer}
    )
    @action(detail=True, methods=['post'])
    def switch_to_auto(self, request, pk=None):
        """Switch conversation to auto mode."""
        conversation = self.get_object()
        service = ConversationService()
        conversation = service.switch_to_auto(str(conversation.id))
        return Response(ConversationSerializer(conversation).data)

    @extend_schema(
        summary="Assign agent",
        request=AssignAgentSerializer,
        responses={200: ConversationSerializer}
    )
    @action(detail=True, methods=['post'])
    def assign_agent(self, request, pk=None):
        """Assign an agent to the conversation."""
        conversation = self.get_object()
        serializer = AssignAgentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            agent = User.objects.get(id=serializer.validated_data['agent_id'])
        except User.DoesNotExist:
            return Response(
                {'error': 'Agent not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        # Atribuir alguém a uma conversa exige que essa pessoa tenha acesso à
        # conta — flag de conta não substitui vínculo.
        agent_account_ids = set(accessible_whatsapp_account_ids(agent))
        if conversation.account_id not in agent_account_ids:
            return Response(
                {'error': 'Agent does not have access to this conversation'},
                status=status.HTTP_403_FORBIDDEN,
            )

        service = ConversationService()
        conversation = service.assign_agent(str(conversation.id), agent)
        return Response(ConversationSerializer(conversation).data)

    @extend_schema(
        summary="Unassign agent",
        responses={200: ConversationSerializer}
    )
    @action(detail=True, methods=['post'])
    def unassign_agent(self, request, pk=None):
        """Unassign agent from the conversation."""
        conversation = self.get_object()
        service = ConversationService()
        conversation = service.unassign_agent(str(conversation.id))
        return Response(ConversationSerializer(conversation).data)

    @extend_schema(
        summary="Close conversation",
        responses={200: ConversationSerializer}
    )
    @action(detail=True, methods=['post'])
    def close(self, request, pk=None):
        """Close the conversation."""
        conversation = self.get_object()
        service = ConversationService()
        conversation = service.close_conversation(str(conversation.id))
        return Response(ConversationSerializer(conversation).data)

    @extend_schema(summary="Fila humana: quem espera uma pessoa responder")
    @action(detail=False, methods=['get'], url_path='fila-humana')
    def fila_humana(self, request):
        """Clientes esperando resposta humana e atendimentos de hoje.

        Sai da conversa (modo humano + quem falou por último), não da tabela
        `HandoverRequest`, que nada preenchia — a fila do painel vivia vazia.
        """
        from apps.conversations.services.fila_humana import montar_fila
        conversas = _accessible_conversations(
            request.user, store=request.query_params.get('store'),
        )
        return Response(montar_fila(conversas))

    @action(detail=False, methods=['get'], url_path='mensagens-automaticas')
    def mensagens_automaticas(self, request):
        """O que a loja mandou sozinha: status, lembretes, avaliação, reengajamento."""
        from apps.automation.mensageiro.historico import listar_enviadas
        from apps.core.permissions import accessible_whatsapp_account_ids

        # Sem o `_accessible_conversations` inteiro: as anotações dele (contagem,
        # prévia) não servem aqui e viram subquery pesada. O recorte é o mesmo.
        conversas = _restrict_to_store(
            Conversation.objects.filter(
                is_active=True, account_id__in=accessible_whatsapp_account_ids(request.user),
            ),
            request.query_params.get('store'),
        )
        return Response(listar_enviadas(
            conversas,
            dias=request.query_params.get('dias'),
            tipo=request.query_params.get('tipo') or None,
        ))

    @extend_schema(
        summary="Resolve conversation",
        responses={200: ConversationSerializer}
    )
    @action(detail=True, methods=['post'])
    def resolve(self, request, pk=None):
        """Mark conversation as resolved."""
        conversation = self.get_object()
        service = ConversationService()
        conversation = service.resolve_conversation(str(conversation.id))
        return Response(ConversationSerializer(conversation).data)

    @extend_schema(
        summary="Reopen conversation",
        responses={200: ConversationSerializer}
    )
    @action(detail=True, methods=['post'])
    def reopen(self, request, pk=None):
        """Reopen the conversation."""
        conversation = self.get_object()
        service = ConversationService()
        conversation = service.reopen_conversation(str(conversation.id))
        return Response(ConversationSerializer(conversation).data)

    @extend_schema(
        summary="Get conversation notes",
        responses={200: ConversationNoteSerializer(many=True)}
    )
    @action(detail=True, methods=['get'])
    def notes(self, request, pk=None):
        """Get notes for the conversation."""
        conversation = self.get_object()
        service = ConversationService()
        notes = service.get_notes(str(conversation.id))
        return Response(ConversationNoteSerializer(notes, many=True).data)

    @extend_schema(
        summary="Add note to conversation",
        request=AddNoteSerializer,
        responses={201: ConversationNoteSerializer}
    )
    @action(detail=True, methods=['post'])
    def add_note(self, request, pk=None):
        """Add a note to the conversation."""
        conversation = self.get_object()
        serializer = AddNoteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        service = ConversationService()
        note = service.add_note(
            str(conversation.id),
            serializer.validated_data['content'],
            request.user
        )
        return Response(
            ConversationNoteSerializer(note).data,
            status=status.HTTP_201_CREATED
        )

    @extend_schema(
        summary="Update conversation context",
        request=UpdateContextSerializer,
        responses={200: ConversationSerializer}
    )
    @action(detail=True, methods=['post'])
    def update_context(self, request, pk=None):
        """Update conversation context."""
        conversation = self.get_object()
        serializer = UpdateContextSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        service = ConversationService()
        conversation = service.update_context(
            str(conversation.id),
            serializer.validated_data['context']
        )
        return Response(ConversationSerializer(conversation).data)

    @extend_schema(
        summary="Add tag to conversation",
        request=TagSerializer,
        responses={200: ConversationSerializer}
    )
    @action(detail=True, methods=['post'])
    def add_tag(self, request, pk=None):
        """Add a tag to the conversation."""
        conversation = self.get_object()
        serializer = TagSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        service = ConversationService()
        conversation = service.add_tag(str(conversation.id), serializer.validated_data['tag'])
        return Response(ConversationSerializer(conversation).data)

    @extend_schema(
        summary="Remove tag from conversation",
        request=TagSerializer,
        responses={200: ConversationSerializer}
    )
    @action(detail=True, methods=['post'])
    def remove_tag(self, request, pk=None):
        """Remove a tag from the conversation."""
        conversation = self.get_object()
        serializer = TagSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        service = ConversationService()
        conversation = service.remove_tag(str(conversation.id), serializer.validated_data['tag'])
        return Response(ConversationSerializer(conversation).data)

    @extend_schema(
        summary="Mark conversation as read",
        description="Marks all unread messages in this conversation as read",
        responses={200: ConversationSerializer}
    )
    @action(detail=True, methods=['post'])
    def mark_as_read(self, request, pk=None):
        """Mark all messages in conversation as read."""
        conversation = self.get_object()
        
        # Update all unread inbound messages in this conversation
        from apps.whatsapp.models import Message as WhatsAppMessage
        from apps.instagram.models import InstagramMessage
        
        # Mark WhatsApp messages as read
        WhatsAppMessage.objects.filter(
            conversation_id=conversation.id,
            direction='inbound',
            status__in=['delivered', 'sent']
        ).update(status='read', read_at=timezone.now())
        
        # Mark Instagram messages as read
        # InstagramMessage usa 'is_from_business' em vez de 'direction'
        InstagramMessage.objects.filter(
            conversation_id=conversation.id,
            is_from_business=False,  # Mensagens do cliente (inbound)
            is_read=False
        ).update(is_read=True, read_at=timezone.now())
        
        # Refresh conversation to update unread_count
        conversation.refresh_from_db()
        
        return Response(ConversationSerializer(conversation).data)

    @extend_schema(
        summary="Get conversation statistics",
        responses={200: dict}
    )
    @action(detail=False, methods=['get'])
    def stats(self, request):
        """Get conversation statistics."""
        account_id = request.query_params.get('account_id')
        
        if not account_id:
            return Response(
                {'error': 'account_id is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Enforce account ownership/access
        from apps.whatsapp.models import WhatsAppAccount
        account_exists = WhatsAppAccount.objects.filter(id=account_id).exists()
        if not account_exists:
            return Response(
                {'error': 'account not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        allowed_ids = accessible_whatsapp_account_ids(request.user)
        if not WhatsAppAccount.objects.filter(id=account_id, id__in=allowed_ids).exists():
            return Response(
                {'error': 'forbidden'},
                status=status.HTTP_403_FORBIDDEN
            )

        service = ConversationService()
        stats = service.get_conversation_stats(account_id)
        return Response(stats)

    # ── Operação do atendimento humano (26/09) ─────────────────────────────
    # Todas as rotas de conversa passam por `get_object()` → `get_queryset()`
    # → `_accessible_conversations`: conversa de outra loja é 404, nunca 403
    # (não confirma que o id existe).

    def _item_da_fila(self, conversa):
        from apps.conversations.services.fila_humana import _item

        conversa = _accessible_conversations(self.request.user).get(pk=conversa.pk)
        return _item(conversa, timezone.now())

    @extend_schema(summary="O que o bot já sabia desta conversa (para o atendente)")
    @action(detail=True, methods=['get'], url_path='contexto-do-bot')
    def contexto_do_bot(self, request, pk=None):
        from apps.conversations.services.operacao_humana import contexto_do_bot

        return Response(contexto_do_bot(self.get_object()))

    @extend_schema(summary="Assumir o atendimento desta conversa")
    @action(detail=True, methods=['post'])
    def assumir(self, request, pk=None):
        from apps.core.exceptions import ValidationError as ErroDeRegra
        from apps.conversations.services.operacao_humana import MOTIVO_ASSUMIU
        from apps.handover.models import ConversationHandover, HandoverLog, HandoverStatus

        conversa = self.get_object()
        service = ConversationService()
        if conversa.mode != Conversation.ConversationMode.HUMAN:
            try:
                service.switch_to_human(str(conversa.id), agent=request.user, motivo=MOTIVO_ASSUMIU)
            except ErroDeRegra as erro:
                return Response({'error': str(erro)}, status=status.HTTP_400_BAD_REQUEST)
        else:
            # Já era humana: só troca quem atende. O log humano→humano fica de
            # histórico e NÃO substitui o motivo da passagem (ver `motivo()`).
            service.assign_agent(str(conversa.id), request.user)
            handover, _ = ConversationHandover.objects.get_or_create(
                conversation=conversa, defaults={'status': HandoverStatus.HUMAN},
            )
            if handover.assigned_to_id != request.user.id or handover.status != HandoverStatus.HUMAN:
                handover.status = HandoverStatus.HUMAN
                handover.assigned_to = request.user
                handover.save(update_fields=['status', 'assigned_to', 'updated_at'])
            HandoverLog.objects.create(
                conversation=conversa, from_status=HandoverStatus.HUMAN,
                to_status=HandoverStatus.HUMAN, performed_by=request.user,
                assigned_to=request.user, reason=MOTIVO_ASSUMIU,
            )
        return Response(self._item_da_fila(conversa))

    @extend_schema(summary="Devolver a conversa ao bot")
    @action(detail=True, methods=['post'], url_path='devolver-ao-bot')
    def devolver_ao_bot(self, request, pk=None):
        conversa = self.get_object()
        if conversa.mode == Conversation.ConversationMode.HUMAN:
            ConversationService().switch_to_auto(
                str(conversa.id), motivo='Atendente devolveu ao bot', agent=request.user,
            )
        return Response(self._item_da_fila(conversa))

    def _lojas_pedidas(self, request, exigir_uma=False):
        """(ids das lojas, loja única | None, resposta de erro | None).

        `store` só restringe dentro do que o usuário alcança — loja alheia ou
        inexistente é 404, igual.
        """
        import uuid as uuid_module
        from apps.core.permissions import accessible_store_ids
        from apps.stores.models import Store

        alcancaveis = Store.objects.filter(id__in=accessible_store_ids(request.user))
        pedida = (request.query_params.get('store') or request.data.get('store') if request.method == 'POST'
                  else request.query_params.get('store'))
        pedida = (str(pedida or '')).strip()
        if pedida:
            filtro = Q(slug=pedida)
            try:
                filtro |= Q(id=uuid_module.UUID(pedida))
            except (ValueError, AttributeError, TypeError):
                pass
            loja = alcancaveis.filter(filtro).first()
            if loja is None:
                return None, None, Response({'error': 'Loja não encontrada.'}, status=status.HTTP_404_NOT_FOUND)
            return [loja.id], loja, None
        ids = list(alcancaveis.values_list('id', flat=True))
        if exigir_uma:
            if len(ids) != 1:
                return None, None, Response(
                    {'error': 'Informe a loja (store).'}, status=status.HTTP_400_BAD_REQUEST,
                )
            return ids, alcancaveis.get(), None
        return ids, None, None

    @extend_schema(summary="Mensagens que o bot não entendeu (deduplicadas)")
    @action(detail=False, methods=['get'], url_path='nao-entendi')
    def nao_entendi(self, request):
        from apps.conversations.services.nao_entendi import listar

        ids, _, erro = self._lojas_pedidas(request)
        if erro is not None:
            return erro
        todas = str(request.query_params.get('todas') or '').lower() in ('1', 'true', 'sim')
        return Response(listar(ids, dias=request.query_params.get('dias'), todas=todas))

    @extend_schema(summary="Conversão do bot: conversas → pedidos, e onde a venda parou")
    @action(detail=False, methods=['get'], url_path='bot/conversao')
    def bot_conversao(self, request):
        from apps.conversations.services.conversao_do_bot import funil
        from apps.stores.models import Store

        ids, _, erro = self._lojas_pedidas(request)
        if erro is not None:
            return erro
        lojas = Store.objects.filter(id__in=ids).only('id', 'whatsapp_account_id')
        return Response(funil(lojas, dias=request.query_params.get('dias')))

    @extend_schema(summary="Ensinar o bot: apelido de produto, resposta pronta ou ignorar")
    @action(detail=False, methods=['post'], url_path='nao-entendi/ensinar')
    def nao_entendi_ensinar(self, request):
        from apps.conversations.services.nao_entendi import NaoEncontrado, PedidoInvalido, ensinar

        _, loja, erro = self._lojas_pedidas(request, exigir_uma=True)
        if erro is not None:
            return erro
        try:
            return Response(ensinar(loja, request.data, usuario=request.user))
        except PedidoInvalido as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except NaoEncontrado as e:
            return Response({'error': str(e)}, status=status.HTTP_404_NOT_FOUND)
