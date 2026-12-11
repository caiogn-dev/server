"""Roleta de descontos (11/12): API pública do cardápio e do painel.

Desenho: docs/superpowers/specs/2026-12-11-roleta-de-descontos-design.md.
"""
from django.http import Http404
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.utils import normalize_phone_number
from apps.stores.api.views.storefront_views import PublicWriteThrottle
from apps.stores.models import RoletaVista, Store
from apps.stores.services.roleta_config import config_da_roleta, roleta_para_vitrine
from apps.stores.services.roleta_giro import GiroRecusado, girar


def whatsapp_da_loja(store) -> str:
    """Número do cadastro da loja (com ou sem Meta) — destino do 'Guardar no WhatsApp'."""
    return normalize_phone_number(getattr(store, 'whatsapp_number', '') or '')


def roleta_da_vitrine(store) -> dict | None:
    """Bloco `roleta` do app-config: None quando desligada."""
    roleta = roleta_para_vitrine(store)
    if roleta is None:
        return None
    return {**roleta, 'whatsapp': whatsapp_da_loja(store)}


def _loja_ativa(store_slug) -> Store:
    # Sem o cache de get_active_store: o dono pode ter acabado de desligar a roleta.
    loja = Store.objects.filter(slug=store_slug, status='active').first()
    if loja is None:
        raise Http404
    return loja


class RoletaGirarView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes = [PublicWriteThrottle]

    def post(self, request, store_slug):
        loja = _loja_ativa(store_slug)
        try:
            resultado = girar(
                loja,
                str(request.data.get('telefone') or ''),
                str(request.data.get('dispositivo') or ''),
                user=request.user,
            )
        except GiroRecusado as recusa:
            codigo = status.HTTP_409_CONFLICT if recusa.motivo == 'ja_girou' else status.HTTP_400_BAD_REQUEST
            return Response({'motivo': recusa.motivo, **recusa.extra}, status=codigo)
        return Response({**resultado, 'whatsapp': whatsapp_da_loja(loja)})


class RoletaVistaView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes = [PublicWriteThrottle]

    def post(self, request, store_slug):
        loja = _loja_ativa(store_slug)
        if config_da_roleta(loja)['ativo']:
            RoletaVista.contar(loja)
        return Response(status=status.HTTP_204_NO_CONTENT)
