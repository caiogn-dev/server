"""Rotas do app do entregador, montadas em /api/v1/entregador/ (config/urls.py)."""
from django.urls import path

from apps.entregas.api import entregador

urlpatterns = [
    path('entrar/', entregador.EntrarView.as_view(), name='entregador-entrar'),
    path('whatsapp/enviar/', entregador.WhatsAppEnviarView.as_view(), name='entregador-whatsapp-enviar'),
    path('whatsapp/entrar/', entregador.WhatsAppEntrarView.as_view(), name='entregador-whatsapp-entrar'),
    path('rotas/', entregador.RotasView.as_view(), name='entregador-rotas'),
    path('rotas/<uuid:pk>/iniciar/', entregador.IniciarView.as_view(), name='entregador-rota-iniciar'),
    path('rotas/<uuid:pk>/ordem/', entregador.OrdemView.as_view(), name='entregador-rota-ordem'),
    path('paradas/<uuid:pk>/entregue/', entregador.EntregueView.as_view(), name='entregador-parada-entregue'),
    path('paradas/<uuid:pk>/nao-entregue/', entregador.NaoEntregueView.as_view(),
         name='entregador-parada-nao-entregue'),
    path('posicao/', entregador.PosicaoView.as_view(), name='entregador-posicao'),
    path('ganhos/', entregador.GanhosView.as_view(), name='entregador-ganhos'),
]
