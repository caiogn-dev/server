"""
WhatsApp API URLs.
"""
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .api.comando_views import ExecutarComandoView
from .api.ligacao_views import (
    CardapioDaLigacaoView, EntregaDaLigacaoView, InicioDaLigacaoView, PedidoDaLigacaoView,
)
from .api import WhatsAppAccountViewSet, MessageViewSet, MessageTemplateViewSet
from .api.intent_views import (
    IntentStatsViewSet,
    IntentLogViewSet,
    AutomationDashboardViewSet,
    AutomationSettingsViewSet,
)

router = DefaultRouter()
router.register(r'accounts', WhatsAppAccountViewSet, basename='whatsapp-account')
router.register(r'messages', MessageViewSet, basename='message')
router.register(r'templates', MessageTemplateViewSet, basename='message-template')

# Intent Detection URLs
router.register(r'intents', IntentStatsViewSet, basename='intent-stats')
router.register(r'intents/logs', IntentLogViewSet, basename='intent-log')

# Automation Dashboard URLs
router.register(r'automation/dashboard', AutomationDashboardViewSet, basename='automation-dashboard')
router.register(r'automation/settings', AutomationSettingsViewSet, basename='automation-settings')

urlpatterns = [
    # Atalhos "/" do inbox. Interpretados de novo no servidor de propósito: o
    # cliente HTTP não decide se /cancelar precisa de confirmação.
    path('comandos/executar/', ExecutarComandoView.as_view(), name='comando-executar'),
    # Ferramentas do Dex na ligação (ElevenLabs), com a chave da loja no cabeçalho.
    path('ligacao/<slug:store_slug>/inicio/', InicioDaLigacaoView.as_view(), name='ligacao-inicio'),
    path('ligacao/<slug:store_slug>/cardapio/', CardapioDaLigacaoView.as_view(), name='ligacao-cardapio'),
    path('ligacao/<slug:store_slug>/entrega/', EntregaDaLigacaoView.as_view(), name='ligacao-entrega'),
    path('ligacao/<slug:store_slug>/pedido/', PedidoDaLigacaoView.as_view(), name='ligacao-pedido'),
    path('', include(router.urls)),
]
