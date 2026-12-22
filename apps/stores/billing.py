"""
Catálogo de planos e helpers de feature-gate do SaaS Cardapidex.

Valores/limites são PLACEHOLDER configuráveis (definidos aqui, fonte única).
Enforcement (bloquear ações por plano) e cobrança MercadoPago são wired no
sub-projeto Billing — este módulo só define o catálogo e os helpers de leitura.
"""
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

#: Adesão dos planos pagos. Dono, 22/12/2026: "a adesão está muito cara,
#: liquide ela na mensalidade" e "500,00… nós monta a loja em 3 minutos".
#: Era R$ 1.200 cobrados de uma vez. Agora NÃO é cobrada à parte: entra na
#: mensalidade em PARCELAS_DA_ADESAO vezes (10 × R$ 50), no PIX e no cartão.
#: Quem fecha o ano não paga adesão (cobra_adesao).
ADESAO = Decimal('500.00')
PARCELAS_DA_ADESAO = 10

# Catálogo dos 4 planos. limits.max_products / max_orders_per_month = None => ilimitado.
#
# Escada desenhada em estrategia-monetizacao-2026-08-02.md. Duas decisões que
# parecem detalhe e não são:
#   1. O Grátis tem que DOER. Antes permitia 30 pedidos/mês enquanto a maior loja
#      da plataforma fazia 32 — ninguém encostava no teto, então não existia
#      motivo para pagar. 15 é o número em que a loja que virou negócio percebe.
#   2. O bot do WhatsApp é o único motivo real de compra, então ele marca a
#      fronteira entre "Loja" e "Loja + WhatsApp". Não vem no plano de entrada.
#   3. R$ 249 no plano com bot é o número da estratégia (LTV/CAC 5,5x contra
#      1,97x nas faixas baixas), não um arredondamento. Ele estava 329 aqui,
#      249 no documento e nas mensagens de prospecção — as três fontes diziam
#      coisas diferentes ao mesmo tempo. Agora tem teste.
#
# Lojas grandfather (billing_exempt=True) ignoram tudo isto — ver is_billing_exempt.
PLAN_CATALOG = {
    'free': {
        'key': 'free',
        'name': 'Grátis',
        'setup_fee': Decimal('0.00'),
        'monthly_price': Decimal('0.00'),
        'charges_setup_fee': False,
        'limits': {
            'max_products': 20,
            'max_orders_per_month': 15,
            'custom_domain': False,
            'whatsapp_bot': False,
            'ai_agent': False,
            'advanced_reports': False,
            'coupon_banner': False,
            'bio_custom_links': False,
            'bio_analytics': False,
        },
    },
    'starter': {
        'key': 'starter',
        'name': 'Loja',
        'setup_fee': ADESAO,
        'monthly_price': Decimal('179.00'),
        'charges_setup_fee': True,
        'limits': {
            'max_products': None,
            'max_orders_per_month': None,
            'custom_domain': False,
            'whatsapp_bot': False,
            'ai_agent': False,
            'advanced_reports': False,
            'coupon_banner': True,
            'bio_custom_links': True,
            'bio_analytics': False,
        },
    },
    'pro': {
        'key': 'pro',
        'name': 'Loja + WhatsApp',
        'setup_fee': ADESAO,
        'monthly_price': Decimal('249.00'),
        'charges_setup_fee': True,
        'limits': {
            'max_products': None,
            'max_orders_per_month': None,
            'custom_domain': True,
            'whatsapp_bot': True,
            'ai_agent': False,
            'advanced_reports': True,
            'coupon_banner': True,
            'bio_custom_links': True,
            'bio_analytics': True,
        },
    },
    'premium': {
        'key': 'premium',
        'name': 'Rede',
        'setup_fee': ADESAO,
        'monthly_price': Decimal('549.00'),
        'charges_setup_fee': True,
        'limits': {
            'max_products': None,
            'max_orders_per_month': None,
            'max_stores': 3,
            'custom_domain': True,
            'whatsapp_bot': True,
            'ai_agent': True,
            'advanced_reports': True,
            'coupon_banner': True,
            'bio_custom_links': True,
            'bio_analytics': True,
        },
    },
}

DEFAULT_PLAN = 'free'

#: Adicionais vendidos à parte do plano. Fonte ÚNICA do preço: a vitrine
#: (/public/plans/), a fatura e o painel leem daqui.
#:
#: A implantação segue a régua da adesão (`cobra_adesao`): quem fecha o anual
#: não paga. A mensalidade entra em toda fatura, × MESES_COBRADOS_NO_ANUAL no
#: anual.
ADICIONAIS = {
    'etiqueta_anvisa': {
        'key': 'etiqueta_anvisa',
        'nome': 'Etiqueta nutricional ANVISA',
        'implantacao': Decimal('390.00'),
        'mensal': Decimal('79.00'),
        'descricao': (
            'Tabela nutricional calculada pela receita, pronta para imprimir '
            'na embalagem dentro das regras da ANVISA.'
        ),
        'inclui': [
            'Base de alimentos TACO e POF para montar a receita',
            'Alergênicos declarados conforme a RDC 26',
            'Lupa frontal (alto em açúcar, sódio, gordura) conforme a RDC 429',
            'Arredondamento dos valores conforme a IN 75',
            'Impressão em etiquetadora Zebra ou Elgin',
        ],
    },
}


def get_plan(plan_key):
    """Retorna a config do plano (fallback no default)."""
    return PLAN_CATALOG.get(plan_key) or PLAN_CATALOG[DEFAULT_PLAN]


def plan_limits(plan_key):
    return get_plan(plan_key)['limits']


def is_billing_exempt(store):
    """Lojas grandfather (pré-SaaS) não têm limites nem cobrança."""
    return bool(getattr(store, 'billing_exempt', False))


def plan_allows(store, feature):
    """
    True se o plano permite a feature.
    Aceita uma instância de Store OU diretamente uma plan_key (str).
    NÃO é enforcement automático — chamadores decidem quando aplicar.
    Features booleanas: custom_domain, whatsapp_bot, ai_agent, coupon_banner.
    """
    if isinstance(store, str):
        return bool(plan_limits(store).get(feature, False))
    if is_billing_exempt(store):
        return True
    limits = plan_limits(getattr(store, 'plan', DEFAULT_PLAN))
    return bool(limits.get(feature, False))


def bot_order_allowed(store):
    """True se a loja pode usar o BOT DE PEDIDOS do WhatsApp (feature Pro/Premium).

    Isentas passam sempre; trial ativo libera tudo (o lojista precisa provar o
    produto); fora isso decide o plano (limits.whatsapp_bot).
    """
    if is_billing_exempt(store):
        return True
    trial_ends = getattr(store, 'trial_ends_at', None)
    if trial_ends and trial_ends > timezone.now():
        return True
    return plan_allows(store, 'whatsapp_bot')


def within_product_limit(store, current_count):
    """True se a loja ainda pode adicionar produto (None = ilimitado)."""
    if is_billing_exempt(store):
        return True
    cap = plan_limits(getattr(store, 'plan', DEFAULT_PLAN)).get('max_products')
    return cap is None or current_count < cap


def orders_in_current_month(store) -> int:
    """Conta pedidos da loja no mês corrente (fuso local).

    Usa um range [início_do_mês, início_do_próximo_mês) em vez de
    created_at__year/__month — o `__month` gera EXTRACT(MONTH ...) que impede o
    índice (store, created_at) de restringir ao mês (só restringia ao ano). O
    range é montado em horário LOCAL (timezone.localtime) para casar com a
    semântica de "mês" que o cliente enxerga, e comparado contra created_at
    (UTC no banco); o Django converte os limites aware para UTC.
    """
    from datetime import timedelta
    from django.utils import timezone
    from apps.stores.models import StoreOrder
    now_local = timezone.localtime(timezone.now())
    month_start = now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month = (month_start + timedelta(days=32)).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0,
    )
    return StoreOrder.objects.filter(
        store=store,
        created_at__gte=month_start,
        created_at__lt=next_month,
    ).count()


def within_order_limit(store, current_month_count):
    """True se a loja ainda pode receber pedido neste mês (None = ilimitado)."""
    if is_billing_exempt(store):
        return True
    cap = plan_limits(getattr(store, 'plan', DEFAULT_PLAN)).get('max_orders_per_month')
    return cap is None or current_month_count < cap


def store_accepts_orders(store):
    """False só se a assinatura está 'suspended' e a loja NÃO é isenta."""
    if is_billing_exempt(store):
        return True
    sub = getattr(store, 'subscription', None)
    return not (sub is not None and sub.status == 'suspended')


def charges_setup_fee(plan_key):
    """True se ESTE plano deve cobrar a taxa de adesão (setup_fee). Toggle por plano."""
    return bool(get_plan(plan_key).get('charges_setup_fee', False))


def adicionais_da_loja(store) -> list:
    """Chaves dos adicionais que a loja pode usar agora.

    Grandfather tem todos: ela não paga nada e já usava o módulo antes de ele
    virar produto — tirar agora seria confiscar o que o cliente já tinha.
    """
    if is_billing_exempt(store):
        return list(ADICIONAIS)
    from apps.stores.models import StoreSubscription
    try:
        contratados = store.subscription.adicionais or {}
    except StoreSubscription.DoesNotExist:
        return []
    return [chave for chave in ADICIONAIS if chave in contratados]


def loja_tem_adicional(store, chave) -> bool:
    return chave in adicionais_da_loja(store)


def q_lojas_com_adicional(chave, prefixo='') -> Q:
    """O mesmo critério de `loja_tem_adicional`, como filtro de banco.

    `prefixo` é o caminho até a loja (ex.: 'product__store__').
    """
    return (
        Q(**{f'{prefixo}billing_exempt': True})
        | Q(**{f'{prefixo}subscription__adicionais__has_key': chave})
    )


#: Quantas mensalidades o anual cobra. "Paga 10, leva 12".
#:
#: Estava escrito em DOIS lugares — aqui multiplicado na mão e em
#: `pix_billing_service.ANNUAL_MONTHS_CHARGED`. Preço em duas fontes já
#: divergiu neste repo (11/ago: R$ 329 no código, R$ 249 no documento e nas
#: mensagens de prospecção, ao mesmo tempo). `pix_billing_service` agora
#: importa daqui.
MESES_COBRADOS_NO_ANUAL = 10

#: Ciclos que valem como compromisso de 12 meses. Quem se compromete não paga
#: implantação; quem não se compromete, paga. A implantação custa 7,9 h
#: medidas — dá-la sem contrapartida é regalar o item mais caro da oferta, que
#: foi exatamente o erro do "monto seu cardápio de graça".
CICLOS_COM_COMPROMISSO = frozenset({'annual'})


def cobra_adesao(plan_key, billing_cycle=None) -> bool:
    """A taxa de adesão entra nesta venda?

    Falha FECHADA de propósito: ciclo desconhecido COBRA. O contrário regala
    R$ 1.200 por um typo no nome do ciclo.
    """
    if not charges_setup_fee(plan_key):
        return False
    return str(billing_cycle or '') not in CICLOS_COM_COMPROMISSO


def valor_dos_adicionais(contratados, billing_cycle) -> dict:
    """Quanto os adicionais somam na fatura deste ciclo.

    `contratados` é o `StoreSubscription.adicionais`. A implantação entra na
    primeira fatura depois da contratação e some quando uma fatura com ela é
    paga (`implantacao_quitada`). Chave fora do catálogo não cobra nada.
    """
    anual = str(billing_cycle or '') in CICLOS_COM_COMPROMISSO
    total = Decimal('0')
    chaves = []
    for chave, estado in (contratados or {}).items():
        adicional = ADICIONAIS.get(chave)
        if not adicional:
            continue
        chaves.append(chave)
        if anual:
            total += adicional['mensal'] * MESES_COBRADOS_NO_ANUAL
            continue
        total += adicional['mensal']
        if not (estado or {}).get('implantacao_quitada'):
            total += adicional['implantacao']
    return {'total': total, 'chaves': chaves}


def public_adicionais():
    """Adicionais serializáveis para a vitrine e o painel."""
    return [
        {
            'key': a['key'],
            'nome': a['nome'],
            'descricao': a['descricao'],
            'inclui': list(a['inclui']),
            'implantacao': float(a['implantacao']),
            'mensal': float(a['mensal']),
            'anual': float(a['mensal'] * MESES_COBRADOS_NO_ANUAL),
        }
        for a in ADICIONAIS.values()
    ]


def parcela_da_adesao(plan_key) -> Decimal:
    """Uma das PARCELAS_DA_ADESAO parcelas da adesão do plano (R$ 50). 0 sem adesão."""
    if not charges_setup_fee(plan_key):
        return Decimal('0.00')
    adesao = Decimal(str(get_plan(plan_key).get('setup_fee') or 0))
    return (adesao / PARCELAS_DA_ADESAO).quantize(Decimal('0.01'))


def parcela_da_adesao_na_fatura(plan_key, billing_cycle, parcelas_pagas):
    """(valor, número) da parcela da adesão que entra NESTA mensalidade.

    (0, None) quando não entra: chave BILLING_SETUP_FEE_ENABLED desligada,
    plano sem adesão, ciclo com compromisso (anual) ou as 10 já pagas.
    """
    from django.conf import settings

    nada = (Decimal('0.00'), None)
    if not getattr(settings, 'BILLING_SETUP_FEE_ENABLED', False):
        return nada
    if not cobra_adesao(plan_key, billing_cycle):
        return nada
    pagas = int(parcelas_pagas or 0)
    if pagas >= PARCELAS_DA_ADESAO:
        return nada
    parcela = parcela_da_adesao(plan_key)
    if parcela <= 0:
        return nada
    return parcela, pagas + 1


def annual_price(plan_key):
    """Preço anual do plano (mensal × 10 — paga 10, leva 12). Decimal."""
    return Decimal(str(get_plan(plan_key)['monthly_price'])) * MESES_COBRADOS_NO_ANUAL


def economia_do_anual(plan_key) -> dict:
    """O que o lojista economiza fechando o ano — o número que vai para a tela.

    Compara o caminho REAL de quem não se compromete (adesão + 12 mensalidades)
    com o anual (10 mensalidades, implantação inclusa). Sem a adesão na conta,
    a comparação esconde justamente o degrau que trava a venda.
    """
    plano = get_plan(plan_key)
    mensal = Decimal(str(plano['monthly_price']))
    adesao = Decimal(str(plano.get('setup_fee') or 0)) if charges_setup_fee(plan_key) else Decimal('0')
    sem_compromisso = adesao + mensal * 12
    anual = mensal * MESES_COBRADOS_NO_ANUAL
    return {
        'mensal': mensal,
        'adesao': adesao,
        'sem_compromisso': sem_compromisso,
        'anual': anual,
        'economia': sem_compromisso - anual,
    }


def public_catalog():
    """Catálogo serializável (para landing/dash). Decimals viram float/str."""
    out = []
    for p in PLAN_CATALOG.values():
        entry = {
            'key': p['key'],
            'name': p['name'],
            'setup_fee': float(p['setup_fee']),
            'monthly_price': float(p['monthly_price']),
            'limits': p['limits'],
        }
        # A oferta sai PRONTA daqui. Quando a tela montava o preço sozinha, o
        # repo chegou a ter três fontes discordando ao mesmo tempo (11/ago).
        conta = economia_do_anual(p['key'])
        entry['adesao_no_mensal'] = float(conta['adesao'])
        entry['adesao_no_anual'] = 0.0
        if p['monthly_price'] > 0:
            entry['annual_price'] = float(annual_price(p['key']))
            entry['economia_no_anual'] = float(conta['economia'])
            # "1 mês + adesão = X" (dono 22/12): a adesão vem diluída, então o
            # primeiro mês é a mensalidade + UMA parcela, não + a adesão inteira.
            parcela = parcela_da_adesao(p['key'])
            entry['parcela_da_adesao'] = float(parcela)
            entry['parcelas_da_adesao'] = PARCELAS_DA_ADESAO if parcela > 0 else 0
            entry['primeiro_mes_com_adesao'] = float(Decimal(str(p['monthly_price'])) + parcela)
        out.append(entry)
    return out


def advanced_reports_allowed(store):
    """True se a loja pode usar os relatórios avançados (BI) — Pro/Premium.

    Mesma régua do bot: isentas sempre; trial ativo libera; senão o plano.
    """
    if is_billing_exempt(store):
        return True
    trial_ends = getattr(store, 'trial_ends_at', None)
    if trial_ends and trial_ends > timezone.now():
        return True
    return plan_allows(store, 'advanced_reports')
