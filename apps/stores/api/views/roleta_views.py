"""Roleta de descontos (11/12): API pública do cardápio e do painel.

Desenho: docs/superpowers/specs/2026-12-11-roleta-de-descontos-design.md.
"""
from django.http import Http404
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.throttling import SimpleRateThrottle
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


class RoletaGiroThrottle(SimpleRateThrottle):
    """Limite próprio do giro, por IP, logado ou não (padrão 10/hora).

    Não divide balde com o carrinho (public_write, 60/min) e vale também para
    quem está logado: sem isso um script trocando telefone e aparelho girava
    até tirar o 15% e cunhava milhares de cupons por hora.
    """
    scope = 'roleta_giro'
    PADRAO = '10/hour'

    def get_rate(self):
        return api_settings.DEFAULT_THROTTLE_RATES.get(self.scope) or self.PADRAO

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': self.get_ident(request)}


class RoletaGirarView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes = [RoletaGiroThrottle]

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


# ── Painel (Marketing › Roleta de descontos) ───────────────────────────

from apps.stores.api.views.operacao_views import _DaLoja  # noqa: E402
from apps.stores.services.roleta_config import aplicar_sugestoes, salvar_config  # noqa: E402
from apps.stores.services.roleta_resultados import resultados_da_roleta  # noqa: E402


class RoletaPainelView(_DaLoja):
    def get(self, request, store_slug):
        return Response(config_da_roleta(self.loja(request, store_slug)))

    def put(self, request, store_slug):
        return Response(salvar_config(self.loja(request, store_slug), request.data or {}))


class RoletaSugestoesView(_DaLoja):
    def post(self, request, store_slug):
        return Response(aplicar_sugestoes(self.loja(request, store_slug)))


class RoletaResultadosView(_DaLoja):
    def get(self, request, store_slug):
        try:
            dias = int(request.query_params.get('dias') or 30)
        except ValueError:
            dias = 30
        return Response(resultados_da_roleta(self.loja(request, store_slug), dias))
