"""
API Views for Unified Automation System

Endpoints para o sistema unificado de automação que integra:
- Templates (AutoMessages)
- Handlers (Intents)
- Agents (LLM)
"""
import logging
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from drf_spectacular.utils import extend_schema, OpenApiParameter

from apps.automation.services import LLMOrchestratorService, ResponseSource
from apps.whatsapp.models import WhatsAppAccount
from apps.conversations.models import Conversation
from apps.stores.permissions import lojas_com_permissao
from apps.core.ensaio import ensaio
from django.core.exceptions import ValidationError as DjangoValidationError

logger = logging.getLogger(__name__)


class UnifiedProcessView(APIView):
    """
    Endpoint para processar mensagens usando o sistema unificado.
    
    O sistema decide automaticamente qual abordagem usar:
    1. Template (se houver template para o evento)
    2. Handler (se intent tiver handler configurado)
    3. Agent (fallback para LLM com contexto)
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Processar mensagem com sistema unificado",
        description="""
        Processa uma mensagem usando o sistema unificado que orquestra entre:
        - Templates (respostas rápidas)
        - Handlers (lógica específica)
        - Agent (LLM com contexto)
        """,
        request={
            'application/json': {
                'type': 'object',
                'properties': {
                    'account_id': {'type': 'string', 'description': 'ID da conta WhatsApp'},
                    'message': {'type': 'string', 'description': 'Mensagem do usuário'},
                    'phone_number': {'type': 'string', 'description': 'Número do telefone'},
                    'use_llm': {'type': 'boolean', 'default': True},
                    'enable_templates': {'type': 'boolean', 'default': True},
                    'enable_handlers': {'type': 'boolean', 'default': True},
                },
                'required': ['account_id', 'message', 'phone_number']
            }
        },
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'content': {'type': 'string'},
                    'source': {'type': 'string', 'enum': ['template', 'handler', 'agent', 'fallback']},
                    'buttons': {'type': 'array', 'items': {'type': 'object'}},
                    'metadata': {'type': 'object'},
                }
            }
        }
    )
    def post(self, request):
        """Responde como o robô responderia no WhatsApp, em ensaio (ver apps/core/ensaio.py).

        Nada é mandado, cobrado ou gravado: a conversa de teste some no fim. Para a
        conversa ter memória sem gravar nada, a tela manda as mensagens anteriores
        em `historico`; elas são refeitas (sem modelo de linguagem) antes da nova.
        """
        data = request.data
        account_id = data.get('account_id')
        message = (data.get('message') or '').strip()
        botao = _botao(data.get('botao'))
        historico = [_passo(m) for m in (data.get('historico') or [])]
        historico = [p for p in historico if p[0]][-10:]

        if not account_id and data.get('store_id'):
            from apps.stores.models import Store
            try:
                loja = Store.objects.filter(
                    id__in=lojas_com_permissao(request.user, 'whatsapp'), id=data['store_id'],
                ).first()
            except (ValueError, DjangoValidationError):
                loja = None
            account_id = getattr(loja, 'whatsapp_account_id', None)
            if not account_id:
                return Response({'error': 'Loja sem WhatsApp ligado'}, status=status.HTTP_404_NOT_FOUND)

        if not account_id or not message:
            return Response(
                {'error': 'account_id (ou store_id) e message são obrigatórios'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            account_qs = WhatsAppAccount.objects.filter(id=account_id, is_active=True)
            from django.db.models import Q as _Q
            account_qs = account_qs.filter(
                _Q(owner=request.user) |
                _Q(stores__id__in=lojas_com_permissao(request.user, 'whatsapp'))
            )
            account = account_qs.distinct().get()
        except (WhatsAppAccount.DoesNotExist, ValueError, DjangoValidationError):
            return Response(
                {'error': 'Conta WhatsApp não encontrada'},
                status=status.HTTP_404_NOT_FOUND
            )

        try:
            with ensaio() as registro:
                conversation = Conversation.objects.create(
                    account=account,
                    phone_number=TELEFONE_DO_ENSAIO,
                    contact_name=(request.user.first_name or 'Cliente'),
                    status=Conversation.ConversationStatus.OPEN,
                )
                for texto, toque in historico:
                    conversation.refresh_from_db()
                    LLMOrchestratorService(
                        account=account, conversation=conversation, use_llm=False, debug=True,
                    ).process_message(texto, interactive_reply=toque)
                registro['enviados'].clear()  # só o que a mensagem nova mandaria
                conversation.refresh_from_db()
                response = LLMOrchestratorService(
                    account=account, conversation=conversation,
                    use_llm=bool(data.get('use_llm', True)), debug=True,
                ).process_message(message, interactive_reply=botao)
                enviados = [_texto_do_envio(e) for e in registro['enviados']]
                if response is None:  # o robô fica calado (ex.: conversa já é da equipe)
                    return Response({'content': '', 'source': 'silencio', 'buttons': [],
                                     'interactive_type': None, 'enviados': enviados, 'metadata': {}})
                interativo = response.interactive_data or {}
                return Response({
                    'content': response.content,
                    'source': response.source.value,
                    'buttons': interativo.get('buttons') or response.buttons or [],
                    'interactive_type': response.interactive_type,
                    'acao': _acao_do_whatsapp(response.interactive_type, interativo),
                    'enviados': enviados,
                    'metadata': response.metadata,
                })
        except Exception:
            logger.exception('[UnifiedAPI] Error processing message (ensaio do painel)')
            return Response(
                {'error': 'Erro ao processar mensagem.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


#: Número que não existe: se uma guarda do ensaio falhar, a Meta recusa o envio.
TELEFONE_DO_ENSAIO = '5500000000000'


def _botao(valor):
    """Toque num botão chega ao robô como no WhatsApp: id + título."""
    if isinstance(valor, dict) and valor.get('id'):
        return {'type': 'button_reply', 'id': str(valor['id']), 'title': str(valor.get('title', ''))}
    return None


#: Botão que o WhatsApp desenha sozinho embaixo da mensagem (não é resposta rápida).
_ACOES_DO_WHATSAPP = {
    'catalog_message': 'Ver catálogo',
    'product_list': 'Ver itens',
    'location_request': 'Enviar localização',
}


def _acao_do_whatsapp(tipo, dados):
    """O que o cliente veria de botão de catálogo/lista/localização — a tela mostra, sem tocar."""
    if tipo == 'list':
        return (dados or {}).get('button') or 'Ver opções'
    if tipo == 'cta_url':
        return (dados or {}).get('display_text') or 'Ver cardápio'
    return _ACOES_DO_WHATSAPP.get(tipo)


def _passo(item):
    """(texto, toque) de um passo do histórico: texto solto ou {texto, botao}."""
    if isinstance(item, dict):
        return str(item.get('texto') or '').strip(), _botao(item.get('botao'))
    return str(item or '').strip(), None


def _texto_do_envio(corpo):
    """Texto que o cliente veria numa mensagem segurada pelo ensaio."""
    if not isinstance(corpo, dict):
        return ''
    if corpo.get('type') == 'text':
        return (corpo.get('text') or {}).get('body', '')
    if corpo.get('type') == 'interactive':
        return ((corpo.get('interactive') or {}).get('body') or {}).get('text', '')
    midia = corpo.get(corpo.get('type') or '') or {}
    return midia.get('caption') or f"[{corpo.get('type', 'mensagem')}]"


class UnifiedStatsView(APIView):
    """
    Endpoint para obter estatísticas do sistema unificado.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Estatísticas do sistema unificado",
        parameters=[
            OpenApiParameter(
                name='account_id',
                type=str,
                location=OpenApiParameter.QUERY,
                description='ID da conta WhatsApp'
            ),
        ],
    )
    def get(self, request):
        """Retorna estatísticas do sistema unificado."""
        account_id = request.query_params.get('account_id')
        
        if not account_id:
            return Response(
                {'error': 'account_id é obrigatório'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            account_qs = WhatsAppAccount.objects.filter(id=account_id, is_active=True)
            from django.db.models import Q as _Q
            account_qs = account_qs.filter(
                _Q(owner=request.user) |
                _Q(stores__id__in=lojas_com_permissao(request.user, 'whatsapp'))
            )
            account = account_qs.distinct().get()
        except WhatsAppAccount.DoesNotExist:
            return Response(
                {'error': 'Conta WhatsApp não encontrada'},
                status=status.HTTP_404_NOT_FOUND
            )

        # Retorna estatísticas básicas (em produção, isso viria do cache/banco)
        return Response({
            'templates_used': 0,
            'handlers_used': 0,
            'agent_used': 0,
            'fallbacks': 0,
            'session_context': {
                'account_id': str(account.id),
                'account_name': account.name,
            }
        })
