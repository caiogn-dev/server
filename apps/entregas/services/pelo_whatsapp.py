"""Entrar no app do entregador pelo WhatsApp dele (10/12).

Só o número vinculado a um entregador ativo recebe código — o cadastro da loja
é a autorização. Reusa o OTP do login do cliente (WhatsAppAuthService: código de
6 dígitos, hash no cache por 15 min, 3 tentativas, número oficial do
Cardapidex). Entrar troca o token: o celular anterior sai.
"""
from datetime import datetime

from django.core.cache import cache
from django.utils import timezone

from apps.core.auth.whatsapp_auth import WhatsAppAuthError, WhatsAppAuthService
from apps.core.utils import normalize_phone_number
from apps.entregas.services.acesso import abrir_sessao
from apps.entregas.services.grupo import loja_base
from apps.stores.models import Entregador


class NumeroInvalido(Exception):
    pass


class NaoCadastrado(Exception):
    pass


class EnvioFalhou(Exception):
    pass


class Espere(Exception):
    def __init__(self, segundos: int):
        super().__init__(f'Aguarde {segundos} segundos para pedir outro código.')
        self.segundos = segundos


class CodigoRecusado(Exception):
    pass


def _conta_do_codigo() -> str:
    # A mesma escolha do login do cliente: o número oficial do Cardapidex.
    from apps.core.auth.views import _resolve_whatsapp_account_id
    return _resolve_whatsapp_account_id(None, None)


def _normalizar(telefone) -> str:
    try:
        return normalize_phone_number(str(telefone or '')) or ''
    except Exception:
        return ''


def _mesmo_numero(a: str, b: str) -> bool:
    """Igual, ou celular brasileiro com/sem o 9: mesmo DDD e os 8 últimos."""
    if not a or not b:
        return False
    if a == b:
        return True
    return (a.startswith('55') and b.startswith('55') and len(a) in (12, 13) and len(b) in (12, 13)
            and a[2:4] == b[2:4] and a[-8:] == b[-8:])


def entregador_do_telefone(telefone) -> Entregador | None:
    alvo = _normalizar(telefone)
    if not alvo:
        return None
    candidatos = Entregador.objects.filter(is_active=True, telefone__endswith=alvo[-4:]).select_related('store')
    achados = [e for e in candidatos if _mesmo_numero(_normalizar(e.telefone), alvo)]
    if not achados:
        return None
    # O mesmo motoboy em várias lojas do grupo: o registro da loja-base (de onde as rotas saem).
    achados.sort(key=lambda e: (loja_base(e.store).pk != e.store_id, e.created_at))
    return achados[0]


def enviar_codigo(telefone) -> Entregador:
    numero = _normalizar(telefone)
    if not numero:
        raise NumeroInvalido
    entregador = entregador_do_telefone(numero)
    if entregador is None:
        raise NaoCadastrado
    chave = WhatsAppAuthService._get_cache_key(numero)
    anterior = cache.get(chave)
    if anterior:
        passou = (timezone.now() - datetime.fromisoformat(anterior['created_at'])).total_seconds()
        if passou < WhatsAppAuthService.RESEND_COOLDOWN_SECONDS:
            raise Espere(int(WhatsAppAuthService.RESEND_COOLDOWN_SECONDS - passou) or 1)
        cache.delete(chave)
    conta = _conta_do_codigo()
    if not conta:
        raise EnvioFalhou
    try:
        resultado = WhatsAppAuthService.send_auth_code(numero, conta, store_name=entregador.store.name)
    except WhatsAppAuthError as exc:
        raise EnvioFalhou from exc
    if not resultado.get('success'):
        raise Espere(int(resultado.get('retry_after') or 60))
    return entregador


def entrar(telefone, codigo) -> tuple[Entregador, str]:
    numero = _normalizar(telefone)
    if not numero:
        raise NumeroInvalido
    entregador = entregador_do_telefone(numero)
    if entregador is None:
        raise NaoCadastrado
    resultado = WhatsAppAuthService.verify_code(numero, str(codigo or '').strip())
    if resultado.get('valid') is not True:  # verify_code responde 'valid', não 'success'
        raise CodigoRecusado(resultado.get('message') or 'Código inválido.')
    return entregador, abrir_sessao(entregador)
