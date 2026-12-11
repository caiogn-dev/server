"""Giro da roleta de descontos (11/12): sorteio no servidor e cupom por giro.

Cada giro premiado vira um StoreCoupon de verdade — 1 uso, preso ao telefone
de quem girou (`metadata.telefone`) — e por isso passa por checkout, sacola,
validação e relatórios de cupom sem caminho próprio de desconto.

O limite por período vale por número OU por aparelho (como o Prefiro:
"por aparelho e por cliente"), e o "Quase!" também conta como giro.
"""
import random
import secrets
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.core.utils import normalize_phone_number, phone_variants
from apps.stores.services.roleta_config import config_da_roleta

ALFABETO = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'  # sem 0/O/1/I: o cliente dita o código
TIPO_DO_CUPOM = {'percentual': 'percentage', 'valor': 'fixed', 'frete': 'free_delivery'}


class GiroRecusado(Exception):
    """`motivo` ∈ roleta_desligada | telefone_invalido | publico | ja_girou."""

    def __init__(self, motivo: str, **extra):
        super().__init__(motivo)
        self.motivo = motivo
        self.extra = extra


def sortear(premios: list[dict], rng=None) -> dict | None:
    """Sorteio por peso entre os prêmios ativos (peso ≤ 0 nunca sai)."""
    rng = rng or random.SystemRandom()
    candidatos = [p for p in premios if p.get('ativo', True) and (p.get('peso') or 0) > 0]
    if not candidatos:
        return None
    alvo = rng.random() * sum(p['peso'] for p in candidatos)
    acumulado = 0
    for premio in candidatos:
        acumulado += premio['peso']
        if alvo < acumulado:
            return premio
    return candidatos[-1]


def _reais(valor) -> str:
    return f'R$ {Decimal(valor):.2f}'.replace('.', ',')


def _numero(valor) -> str:
    d = Decimal(valor)
    return str(int(d)) if d == int(d) else f'{d:.2f}'.rstrip('0').replace('.', ',')


def resumo_do_cupom(cupom) -> str:
    """'10% OFF a partir de R$ 40,00' — usado na tela do prêmio e no bot."""
    if cupom.discount_type == 'free_delivery':
        texto = 'Frete grátis'
    elif cupom.discount_type == 'percentage':
        texto = f'{_numero(cupom.discount_value)}% OFF'
        if cupom.max_discount:
            texto += f' até {_reais(cupom.max_discount)}'
    else:
        texto = f'{_reais(cupom.discount_value)} OFF'
    if cupom.min_purchase and cupom.min_purchase > 0:
        texto += f' a partir de {_reais(cupom.min_purchase)}'
    return texto


def _cupom_dict(cupom) -> dict:
    return {
        'codigo': cupom.code,
        'valido_ate': timezone.localtime(cupom.valid_until).date().isoformat(),
        'resumo': resumo_do_cupom(cupom),
    }


def _cupom_ainda_vale(cupom) -> bool:
    return bool(
        cupom and cupom.is_active and cupom.valid_until > timezone.now()
        and (not cupom.usage_limit or cupom.used_count < cupom.usage_limit)
    )


def _ja_pediu(store, telefone: str) -> bool:
    from apps.stores.models import StoreOrder
    # metrics-ok: público "sem_pedido" da roleta usa a regra de VALIDADE de
    # cupom (StoreCoupon.pedidos_de_verdade), não faturamento.
    return StoreOrder.objects.filter(store=store, customer_phone__in=phone_variants(telefone)).filter(
        Q(payment_status='paid') | ~Q(status__in=['pending', 'cancelled', 'failed'])
    ).exists()


def _codigo_novo(store) -> str:
    from apps.stores.models import StoreCoupon
    for _ in range(5):
        codigo = 'RODA-' + ''.join(secrets.choice(ALFABETO) for _ in range(5))
        if not StoreCoupon.objects.filter(store=store, code__iexact=codigo).exists():
            return codigo
    raise RuntimeError('Não foi possível gerar um código de cupom único')


def _criar_cupom(store, giro, premio: dict, telefone: str, cupom_dias: int):
    from apps.stores.models import StoreCoupon
    ultimo_dia = timezone.localdate() + timedelta(days=cupom_dias)
    return StoreCoupon.objects.create(
        store=store,
        code=_codigo_novo(store),
        description=f'Roleta: {premio["texto_fatia"]}',
        discount_type=TIPO_DO_CUPOM[premio['tipo']],
        discount_value=Decimal(str(premio.get('valor') or 0)) if premio['tipo'] != 'frete' else Decimal('0'),
        min_purchase=Decimal(str(premio.get('pedido_minimo') or 0)),
        max_discount=(Decimal(str(premio['desconto_maximo'])) if premio.get('desconto_maximo') else None),
        usage_limit=1,
        usage_limit_per_user=1,
        is_active=True,
        is_featured=False,
        valid_from=timezone.now(),
        valid_until=timezone.make_aware(datetime.combine(ultimo_dia, time(23, 59, 59))),
        metadata={'origem': 'roleta', 'giro_id': str(giro.id), 'telefone': telefone},
    )


def girar(store, telefone: str, dispositivo: str = '', user=None) -> dict:
    """Sorteia, registra o giro e cria o cupom. Levanta GiroRecusado."""
    from apps.stores.models import RoletaGiro, Store

    cfg = config_da_roleta(store)
    if not cfg['ativo'] or not any(p.get('ativo', True) for p in cfg['premios']):
        raise GiroRecusado('roleta_desligada')
    numero = normalize_phone_number(telefone or '')
    if not 10 <= len(numero) <= 15:  # E.164 tem no máximo 15 dígitos
        raise GiroRecusado('telefone_invalido')
    if cfg['publico'] == 'sem_conta' and user is not None and user.is_authenticated:
        raise GiroRecusado('publico')
    if cfg['publico'] == 'sem_pedido' and _ja_pediu(store, numero):
        raise GiroRecusado('publico')
    dispositivo = (dispositivo or '').strip()[:64]

    with transaction.atomic():
        # Serializa os giros da loja: clique duplo ou duas abas não geram 2 cupons.
        Store.objects.select_for_update().only('id').get(pk=store.pk)
        mesmo = Q(telefone__in=phone_variants(numero))
        if dispositivo:
            mesmo |= Q(dispositivo=dispositivo)
        ultimo = RoletaGiro.objects.filter(store=store).filter(mesmo).select_related('cupom').first()
        if ultimo is not None:
            periodo = cfg['girar_de_novo_dias']
            libera_em = (timezone.localtime(ultimo.criado_em).date() + timedelta(days=periodo)
                         if periodo else None)
            if libera_em is None or timezone.localdate() < libera_em:
                raise GiroRecusado(
                    'ja_girou',
                    pode_girar_em=libera_em.isoformat() if libera_em else None,
                    cupom=_cupom_dict(ultimo.cupom) if _cupom_ainda_vale(ultimo.cupom) else None,
                )

        premio = sortear(cfg['premios'])
        giro = RoletaGiro.objects.create(store=store, telefone=numero, dispositivo=dispositivo, premio=premio)
        cupom = None
        if premio['tipo'] != 'nada':
            cupom = _criar_cupom(store, giro, premio, numero, cfg['cupom_dias'])
            giro.cupom = cupom
            giro.save(update_fields=['cupom'])

    return {
        'fatia': premio['id'],
        'premio': {'tipo': premio['tipo'], 'texto': premio['texto_fatia']},
        'cupom': _cupom_dict(cupom) if cupom else None,
    }
