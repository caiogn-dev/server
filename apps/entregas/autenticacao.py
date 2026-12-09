"""Autenticação do app do entregador: `Authorization: Entregador <token>`.

Separada do Token do lojista de propósito: o token do entregador não abre o
painel, e o do lojista não abre o app.
"""
from django.contrib.auth.models import AnonymousUser
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission
from rest_framework.throttling import AnonRateThrottle

from apps.entregas.services.acesso import entregador_do_token
from apps.stores.models import Entregador

PALAVRA = 'Entregador'


class TokenDoEntregador(BaseAuthentication):
    def authenticate(self, request):
        partes = get_authorization_header(request).split()
        if not partes or partes[0].decode(errors='ignore') != PALAVRA:
            return None
        if len(partes) != 2:
            raise AuthenticationFailed('Entre de novo no app.')
        entregador = entregador_do_token(partes[1].decode(errors='ignore'))
        if entregador is None:
            raise AuthenticationFailed('Entre de novo no app.')
        return AnonymousUser(), entregador

    def authenticate_header(self, request):
        return PALAVRA


class EhEntregador(BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.auth, Entregador)


class EntrarThrottle(AnonRateThrottle):
    """10 tentativas/min por IP. IP = CF-Connecting-IP (a Cloudflare sobrescreve) ou o do socket —
    nunca o X-Forwarded-For, que o cliente forja à vontade."""
    scope = 'entregador_entrar'
    rate = '10/minute'

    def get_ident(self, request):
        return request.META.get('HTTP_CF_CONNECTING_IP') or request.META.get('REMOTE_ADDR') or ''
