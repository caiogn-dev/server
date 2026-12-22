"""Rotas do lojista, montadas em /api/v1/stores/{store_slug}/ (apps/stores/urls.py)."""
from django.urls import path

from apps.entregas.api import loja

urlpatterns = [
    path('entregas/', loja.EntregasView.as_view(), name='entregas'),
    path('entregas/repasse/', loja.RepasseView.as_view(), name='entregas-repasse'),
    path('entregas/recomendar/', loja.RecomendarView.as_view(), name='entregas-recomendar'),
    path('entregas/previa/', loja.PreviaView.as_view(), name='entregas-previa'),
    path('entregas/rotas/', loja.RotasView.as_view(), name='entregas-rotas'),
    path('entregas/rotas/<uuid:pk>/', loja.RotaView.as_view(), name='entregas-rota'),
    path('entregas/rotas/<uuid:pk>/ordem/', loja.OrdemDaRotaView.as_view(), name='entregas-rota-ordem'),
    path('entregas/rotas/<uuid:pk>/cancelar/', loja.CancelarRotaView.as_view(), name='entregas-rota-cancelar'),
    path('entregas/rotas/<uuid:pk>/iniciar/', loja.IniciarRotaView.as_view(), name='entregas-rota-iniciar'),
    path('entregas/paradas/<uuid:pk>/', loja.ParadaView.as_view(), name='entregas-parada'),
    path('entregas/paradas/<uuid:pk>/entregue/', loja.ParadaEntregueView.as_view(), name='entregas-parada-entregue'),
    path('entregas/paradas/<uuid:pk>/nao-entregue/', loja.ParadaNaoEntregueView.as_view(),
         name='entregas-parada-nao-entregue'),
    path('entregadores/<uuid:pk>/turno/', loja.TurnoView.as_view(), name='entregas-turno'),
    path('entregadores/<uuid:pk>/codigo-app/', loja.CodigoAppView.as_view(), name='entregas-codigo-app'),
]
