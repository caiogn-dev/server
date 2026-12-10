"""Entrar no app do entregador: código de 6 dígitos gerado pelo lojista → token do celular (spec §6.7).

O token não fica no banco, só o sha256 dele. Entrar de novo troca o token: o
celular antigo sai.

O código vale os 30 minutos inteiros, mesmo depois de usado (10/12): o
entregador que saiu do app (reinstalou, tocou em Sair) entra de novo com o
mesmo código, sem o dono gerar outro. Gerar um código novo mata o anterior.
"""
import hashlib
import secrets
from datetime import datetime, timedelta

from django.utils import timezone

from apps.entregas.regras import CODIGO_VALIDADE_MIN
from apps.stores.models import Entregador

_ACESSO_GRAVA_A_CADA = timedelta(minutes=5)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def gerar_codigo_app(entregador: Entregador) -> tuple[str, datetime]:
    agora = timezone.now()
    vivos = Entregador.objects.filter(codigo_app_expira__gt=agora).exclude(pk=entregador.pk)
    while True:
        codigo = f'{secrets.randbelow(10 ** 6):06d}'
        if not vivos.filter(codigo_app=codigo).exists():
            break
    expira = agora + timedelta(minutes=CODIGO_VALIDADE_MIN)
    Entregador.objects.filter(pk=entregador.pk).update(codigo_app=codigo, codigo_app_expira=expira, updated_at=agora)
    entregador.codigo_app, entregador.codigo_app_expira = codigo, expira
    return codigo, expira


def abrir_sessao(entregador: Entregador, *, agora=None) -> str:
    """Token novo para o celular (o anterior sai). Usado pelo entrar com WhatsApp."""
    agora = agora or timezone.now()
    token = secrets.token_urlsafe(32)
    Entregador.objects.filter(pk=entregador.pk).update(
        token_app_hash=_hash(token), app_ultimo_acesso=agora, updated_at=agora)
    entregador.token_app_hash, entregador.app_ultimo_acesso = _hash(token), agora
    return token


def entrar_com_codigo(codigo: str) -> tuple[Entregador, str] | None:
    codigo = str(codigo or '').strip()
    if len(codigo) != 6 or not codigo.isdigit():
        return None
    agora = timezone.now()
    entregador = Entregador.objects.select_related('store').filter(
        codigo_app=codigo, codigo_app_expira__gt=agora, is_active=True).first()
    if entregador is None:
        return None
    token = secrets.token_urlsafe(32)
    # Filtro pelo código na própria escrita: se o dono gerou outro no meio, este não entra.
    # Dois celulares com o mesmo código: o último a entrar fica, o anterior sai.
    usado = Entregador.objects.filter(pk=entregador.pk, codigo_app=codigo, codigo_app_expira__gt=agora).update(
        token_app_hash=_hash(token), app_ultimo_acesso=agora, updated_at=agora)
    if not usado:
        return None
    entregador.token_app_hash, entregador.app_ultimo_acesso = _hash(token), agora
    return entregador, token


def entregador_do_token(token: str) -> Entregador | None:
    if not token:
        return None
    entregador = Entregador.objects.select_related('store').filter(
        token_app_hash=_hash(token), is_active=True).first()
    if entregador is None:
        return None
    agora = timezone.now()
    if entregador.app_ultimo_acesso is None or agora - entregador.app_ultimo_acesso >= _ACESSO_GRAVA_A_CADA:
        Entregador.objects.filter(pk=entregador.pk).update(app_ultimo_acesso=agora)
        entregador.app_ultimo_acesso = agora
    return entregador
