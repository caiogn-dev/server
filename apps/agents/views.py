"""
API Views for Agents
"""
import logging
from apps.agents.runtime.modelos import modelo_vivo
from rest_framework import viewsets, status

logger = logging.getLogger(__name__)


def _uuid_ok(valor: str) -> bool:
    """O identificador da loja pode vir como slug ou uuid; filtrar por `id`
    com um slug qualquer estoura ValidationError no Postgres."""
    import uuid as _uuid

    try:
        _uuid.UUID(str(valor))
        return True
    except (ValueError, AttributeError, TypeError):
        return False
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import PermissionDenied
from rest_framework.throttling import UserRateThrottle
from django_filters.rest_framework import DjangoFilterBackend
from django.conf import settings
from django.db.models import Q
from drf_spectacular.utils import extend_schema, extend_schema_view

from .models import Agent, AgentConversation, AgentMessage
from .services import LangchainService, AgentService
from apps.whatsapp.models import WhatsAppAccount
from apps.core.permissions import accessible_whatsapp_account_ids
from apps.stores.permissions import lojas_com_permissao
from .serializers import (
    AgentListSerializer,
    AgentDetailSerializer,
    AgentCreateUpdateSerializer,
    AgentConversationSerializer,
    ProcessMessageSerializer,
    ProcessMessageResponseSerializer,
    AgentStatsSerializer,
)


def _accessible_agents(user):
    queryset = Agent.objects.filter(is_active=True)

    # Nenhuma flag de conta concede cross-tenant — nem is_staff nem is_superuser.
    account_ids = list(accessible_whatsapp_account_ids(user))

    # Escopo continua fechado por tenant — o fallback antigo (todos os ativos)
    # expunha conversations/history de agentes alheios. A diferença é que a
    # loja também é dona do agente: sem os dois últimos Q, um lojista sem conta
    # WhatsApp vinculada não via o próprio agente e o painel caía no modo criar.
    return queryset.filter(
        Q(accounts__id__in=account_ids) |
        Q(whatsapp_accounts__id__in=account_ids) |
        Q(company_profiles__account__id__in=account_ids) |
        Q(company_profiles__store_id__in=lojas_com_permissao(user, 'whatsapp'))
    ).distinct()


@extend_schema_view(
    list=extend_schema(summary="Listar agentes"),
    retrieve=extend_schema(summary="Detalhes do agente"),
    create=extend_schema(summary="Criar agente"),
    update=extend_schema(summary="Atualizar agente"),
    destroy=extend_schema(summary="Excluir agente"),
)
class AgentViewSet(viewsets.ModelViewSet):
    """ViewSet for managing AI Agents."""
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['status', 'provider']
    
    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Agent.objects.none()
        return _accessible_agents(self.request.user)

    def _enforce_account_scope(self, serializer):
        """Non-admin users can only attach agents to accessible WhatsApp accounts."""
        # Nenhuma flag de conta bypassa o escopo de conta.
        accounts = serializer.validated_data.get('accounts')
        if accounts is None:
            return

        allowed_ids = set(accessible_whatsapp_account_ids(self.request.user))
        requested_ids = {account.id for account in accounts}
        if not requested_ids.issubset(allowed_ids):
            raise PermissionDenied('You do not have access to one or more selected accounts.')

    def perform_create(self, serializer):
        self._enforce_account_scope(serializer)
        serializer.save()

    def perform_update(self, serializer):
        self._enforce_account_scope(serializer)
        serializer.save()
    
    def get_serializer_class(self):
        if self.action == 'list':
            return AgentListSerializer
        elif self.action in ['create', 'update', 'partial_update']:
            return AgentCreateUpdateSerializer
        return AgentDetailSerializer
    
    def perform_destroy(self, instance):
        instance.is_active = False
        instance.save()
    
    @extend_schema(
        summary="Processar mensagem",
        request=ProcessMessageSerializer,
        responses={200: ProcessMessageResponseSerializer}
    )
    @action(detail=True, methods=['post'], throttle_classes=[type('AgentProcessThrottle', (UserRateThrottle,), {'scope': 'agent_process'})])
    def process(self, request, pk=None):
        """Process a message through the agent."""
        agent = self.get_object()
        
        serializer = ProcessMessageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        # A loja precisa chegar às ferramentas: sem ela, `buscar_produto`
        # responde "Cardápio indisponível no momento" e quem testa conclui que
        # o catálogo caiu, quando é a tela que não disse de qual loja fala.
        loja = None
        slug = (serializer.validated_data.get('store') or '').strip()
        if slug:
            from apps.stores.models import Store

            from apps.core.permissions import accessible_store_ids

            # Escopo de vínculo: informar um slug não pode abrir o catálogo alheio.
            qs = Store.objects.filter(id__in=accessible_store_ids(request.user))
            loja = qs.filter(slug=slug).first() or qs.filter(id=slug).first() if _uuid_ok(slug) else qs.filter(slug=slug).first()
            if not loja:
                return Response(
                    {'error': 'Loja não encontrada ou sem acesso.'},
                    status=status.HTTP_404_NOT_FOUND,
                )

        try:
            service = LangchainService(agent)
            result = service.process_message(
                message=serializer.validated_data['message'],
                session_id=serializer.validated_data.get('session_id'),
                phone_number=serializer.validated_data.get('phone_number'),
                store=loja,
            )
            return Response(result)
        except Exception as e:
            logger.exception('Erro ao processar mensagem no agente %s', pk)
            return Response(
                {'error': 'Erro ao processar mensagem.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
    
    @extend_schema(summary="Estatísticas do agente")
    @action(detail=True, methods=['get'])
    def stats(self, request, pk=None):
        """Get agent statistics."""
        agent = self.get_object()
        
        conversations = AgentConversation.objects.filter(agent=agent)
        messages = AgentMessage.objects.filter(conversation__agent=agent)
        
        total_conversations = conversations.count()
        total_messages = messages.count()
        
        # Calculate average response time
        from django.db.models import Avg
        avg_time = messages.filter(response_time_ms__isnull=False).aggregate(
            avg=Avg('response_time_ms')
        )['avg'] or 0
        
        # Active sessions (conversations with recent messages)
        from django.utils import timezone
        from datetime import timedelta
        active_sessions = conversations.filter(
            last_message_at__gte=timezone.now() - timedelta(hours=24)
        ).count()
        
        return Response({
            'total_conversations': total_conversations,
            'total_messages': total_messages,
            'avg_response_time_ms': round(avg_time, 2),
            'active_sessions': active_sessions,
        })
    
    @extend_schema(summary="Conversas do agente")
    @action(detail=True, methods=['get'])
    def conversations(self, request, pk=None):
        """Get agent conversations."""
        agent = self.get_object()
        conversations = AgentConversation.objects.filter(agent=agent).prefetch_related('messages').order_by('-last_message_at')
        
        page = self.paginate_queryset(conversations)
        if page is not None:
            serializer = AgentConversationSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        
        serializer = AgentConversationSerializer(conversations, many=True)
        return Response(serializer.data)
    
    @extend_schema(summary="Listar modelos disponíveis por provider")
    @action(detail=False, methods=['get'])
    def available_models(self, request):
        """Get available models for each provider."""
        models = {
            'kimi': [
                {'value': 'kimi-for-coding', 'label': 'Kimi for Coding'},
                {'value': 'kimi-k2', 'label': 'Kimi K2'},
                {'value': 'kimi-k2.5', 'label': 'Kimi K2.5'},
            ],
            'openai': [
                {'value': 'gpt-4o', 'label': 'GPT-4o'},
                {'value': 'gpt-4o-mini', 'label': 'GPT-4o Mini'},
                {'value': 'gpt-4-turbo', 'label': 'GPT-4 Turbo'},
            ],
            'anthropic': [
                {'value': 'claude-opus-4-7', 'label': 'Claude Opus 4.7 (Mais capaz)'},
                {'value': 'claude-sonnet-4-6', 'label': 'Claude Sonnet 4.6 (Recomendado)', 'default': True},
                {'value': 'claude-haiku-4-5-20251001', 'label': 'Claude Haiku 4.5 (Mais rápido)'},
            ],
            'ollama': [
                {'value': 'llama3', 'label': 'Llama 3'},
                {'value': 'mistral', 'label': 'Mistral'},
                {'value': 'codellama', 'label': 'Code Llama'},
            ],
            'nvidia': [
                # A família llama-3.1 de texto saiu do catálogo da NIM em
                # 26/ago/2026 (410 Gone). Oferecer modelo morto no seletor faz
                # o dono configurar um agente que nunca vai responder.
                # 18/dez/2026: o Ultra pendurou >60 s; o 3.5 Super VL respondeu
                # em 0,8 s e fecha pedido com ferramenta. O "Recomendado" segue
                # o primeiro da PREFERENCIA (apps/agents/runtime/modelos.py).
                {'value': 'nvidia/nemotron-3.5-super-vl-120b-a12b', 'label': 'Nemotron 3.5 Super (Recomendado)'},
                {'value': 'nvidia/nemotron-3-ultra-550b-a55b', 'label': 'Nemotron Ultra 550B'},
                {'value': 'deepseek-ai/deepseek-v4-flash-0731', 'label': 'DeepSeek V4 Flash'},
            ]
        }
        return Response(models)

    
    @extend_schema(summary="Configuração dos providers (base URLs do backend)")
    @action(detail=False, methods=['get'])
    def provider_config(self, request):
        """Get provider configuration including base URLs from backend."""
        config = {
            'kimi': {
                'base_url': getattr(settings, 'KIMI_BASE_URL', 'https://api.moonshot.cn/v1'),
                'model_name': getattr(settings, 'KIMI_MODEL_NAME', 'kimi-for-coding'),
                'api_style': 'openai',  # backend usa ChatOpenAI para Kimi
            },
            'openai': {
                'base_url': getattr(settings, 'OPENAI_BASE_URL', 'https://api.openai.com/v1'),
                'model_name': getattr(settings, 'OPENAI_MODEL_NAME', 'gpt-4o-mini'),
                'api_style': 'openai',
            },
            'anthropic': {
                'base_url': getattr(settings, 'ANTHROPIC_BASE_URL', 'https://api.anthropic.com'),
                'model_name': getattr(settings, 'ANTHROPIC_MODEL_NAME', 'claude-sonnet-4-6'),
                'api_style': 'anthropic',
            },
            'nvidia': {
                'base_url': getattr(settings, 'NVIDIA_API_BASE_URL', 'https://integrate.api.nvidia.com/v1'),
                'model_name': modelo_vivo(getattr(settings, 'NVIDIA_MODEL_NAME', None)),
                'api_style': 'openai',
            },
            'ollama': {
                'base_url': getattr(settings, 'OLLAMA_BASE_URL', 'http://localhost:11434/v1'),
                'model_name': getattr(settings, 'OLLAMA_MODEL_NAME', 'llama3'),
                'api_style': 'openai',
            },
        }
        return Response(config)


class AgentConversationViewSet(viewsets.ReadOnlyModelViewSet):
    """ViewSet for agent conversations."""
    serializer_class = AgentConversationSerializer
    permission_classes = [IsAuthenticated]
    lookup_field = 'session_id'
    
    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return AgentConversation.objects.none()
        agents_qs = _accessible_agents(self.request.user)
        # `messages` vai aninhado na lista: prefetch evita 1 query por conversa.
        return AgentConversation.objects.filter(
            agent__is_active=True,
            agent__in=agents_qs,
        ).prefetch_related('messages').order_by('-last_message_at')
    
    @extend_schema(summary="Histórico da conversa")
    @action(detail=True, methods=['get'])
    def history(self, request, session_id=None):
        """Get conversation history from memory."""
        conversation = self.get_object()
        service = LangchainService(conversation.agent)
        history = service.get_conversation_history(str(session_id))
        return Response(history)
    
    @extend_schema(summary="Limpar memória da conversa")
    @action(detail=True, methods=['post'])
    def clear_memory(self, request, session_id=None):
        """Clear conversation memory."""
        conversation = self.get_object()
        service = LangchainService(conversation.agent)
        success = service.clear_memory(str(session_id))
        return Response({'success': success})


class ConhecimentoViewSet(viewsets.ModelViewSet):
    """O que o dono ensinou à IA da loja (`AgentKnowledgeEntry` manual/revisado).

    Escopo pela loja (`?store=slug|uuid`), como o resto do painel: loja que o
    usuário não alcança é 404. Entradas automáticas (extraídas pelo beat) não
    aparecem aqui — o dono edita o que ELE ensinou.
    """
    permission_classes = [IsAuthenticated]
    pagination_class = None  # a tela lista tudo que o dono ensinou; são dezenas, não milhares
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    def get_serializer_class(self):
        from .serializers import ConhecimentoSerializer
        return ConhecimentoSerializer

    def _loja(self):
        from rest_framework.exceptions import NotFound
        from apps.core.permissions import accessible_store_ids
        from apps.stores.models import Store

        pedida = str(self.request.query_params.get('store') or '').strip()
        if not pedida:
            raise NotFound('Informe a loja (store).')
        filtro = Q(slug=pedida)
        if _uuid_ok(pedida):
            filtro |= Q(id=pedida)
        loja = Store.objects.filter(id__in=accessible_store_ids(self.request.user)).filter(filtro).first()
        if loja is None:
            raise NotFound('Loja não encontrada.')
        return loja

    def get_queryset(self):
        from .models import AgentKnowledgeEntry
        if getattr(self, 'swagger_fake_view', False):
            return AgentKnowledgeEntry.objects.none()
        qs = AgentKnowledgeEntry.objects.filter(store=self._loja())
        if self.action == 'list':
            # Sugestões do atendimento ficam numa lista própria: o que ainda não
            # foi aprovado não se mistura com o que o dono ensinou.
            quer_sugestoes = str(self.request.query_params.get('sugestoes') or '') in ('1', 'true', 'sim')
            origens = ('sugestao',) if quer_sugestoes else ('manual', 'reviewed')
        else:
            origens = ('manual', 'reviewed', 'sugestao')
        return qs.filter(source__in=origens).order_by('-updated_at')

    @action(detail=True, methods=['post'])
    def aprovar(self, request, pk=None):
        """Sugestão vira ensinamento: entra no prompt da IA. Aceita a resposta editada."""
        entrada = self.get_object()
        resposta = str(request.data.get('example_response') or '').strip()
        if resposta:
            entrada.example_response = resposta[:2000]
        entrada.source = 'reviewed'
        entrada.is_active = True
        entrada.confidence = 1.0
        entrada.save(update_fields=['example_response', 'source', 'is_active', 'confidence', 'updated_at'])
        return Response(self.get_serializer(entrada).data)

    def create(self, request, *args, **kwargs):
        from apps.conversations.services.nao_entendi import PedidoInvalido, _agente_da_loja
        loja = self._loja()
        try:
            agente = _agente_da_loja(loja)
        except PedidoInvalido as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(agent=agente, store=loja, source='manual', confidence=1.0)
        return Response(serializer.data, status=status.HTTP_201_CREATED)
