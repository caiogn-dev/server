"""
Assinatura SaaS via MercadoPago (preapproval recorrente).

O merchant é a PLATAFORMA Cardapidex (settings.MERCADO_PAGO_ACCESS_TOKEN),
não o gateway da loja. Criar a assinatura gera um init_point que o DONO
autoriza com o cartão dele — não cobra ninguém automaticamente.

A cobrança automática no fim do trial é gated por settings.BILLING_AUTOCHARGE_ENABLED
(default False) — fica pronta mas desligada até validar em sandbox.
"""
import logging
from decimal import Decimal

from django.conf import settings
from django.utils import timezone
from apps.stores import billing
from apps.stores.models import StoreSubscription

logger = logging.getLogger(__name__)


class SubscriptionError(Exception):
    pass


def is_sandbox():
    return bool(getattr(settings, 'MERCADO_PAGO_SANDBOX_TOKEN', ''))


def access_token():
    """Token da PLATAFORMA (assinaturas), sem embrulhar no SDK.

    A Orders API não é exposta pela SDK 2.x — mp_orders fala REST direto e
    precisa do token cru. Fonte única para os dois caminhos.
    """
    # Prefere o token de SANDBOX (TEST-) se setado — testa sem cobrar de verdade.
    token = getattr(settings, 'MERCADO_PAGO_SANDBOX_TOKEN', '') or getattr(settings, 'MERCADO_PAGO_ACCESS_TOKEN', '')
    if not token:
        raise SubscriptionError('Token MercadoPago não configurado.')
    return token


def _sdk():
    import mercadopago
    return mercadopago.SDK(access_token())


def create_subscription(store, plan_key, payer_email, back_url, billing_cycle='monthly'):
    """
    Cria um preapproval (assinatura mensal) no MercadoPago para a loja.
    Retorna dict { 'init_point', 'preapproval_id' }. Persiste StoreSubscription.

    NÃO cobra: o dono precisa abrir o init_point e autorizar o cartão.
    A adesão vem DILUÍDA (22/12/2026): a recorrência nasce em mensalidade +
    parcela da adesão e `ajustar_mensalidade_do_cartao` baixa para a
    mensalidade cheia quando as parcelas acabam. Não há mais cobrança avulsa.

    `billing_cycle` decide se a adesão entra: quem fecha 12 meses não paga
    implantação (decisão de 22/09). Hoje este caminho é só mensal — o anual vai
    pelo PIX — mas o parâmetro existe para a regra não depender de QUAL caminho
    chamou. Regra que mora em dois lugares diverge; esta mora em
    `billing.cobra_adesao`.
    """
    if billing.is_billing_exempt(store):
        raise SubscriptionError('Loja isenta de cobrança (grandfather).')

    plan = billing.get_plan(plan_key)
    sdk = _sdk()
    existente = StoreSubscription.objects.filter(store=store).first()
    parcelas_pagas = existente.adesao_parcelas_pagas if existente else 0
    parcela, _numero = billing.parcela_da_adesao_na_fatura(plan_key, billing_cycle, parcelas_pagas)

    # URL pra onde o MercadoPago manda os eventos da assinatura (preapproval).
    backend = getattr(settings, 'BACKEND_URL', '').rstrip('/')
    notification_url = f"{backend}/webhooks/payments/mercadopago/" if backend else None

    data = {
        'reason': f"Cardapidex {plan['name']} — {store.name}",
        'auto_recurring': {
            'frequency': 1,
            'frequency_type': 'months',
            'transaction_amount': float(Decimal(str(plan['monthly_price'])) + parcela),
            'currency_id': 'BRL',
        },
        'back_url': back_url,
        'payer_email': payer_email,
        'status': 'pending',
    }
    if notification_url:
        data['notification_url'] = notification_url

    resp = sdk.preapproval().create(data)
    if resp.get('status') not in (200, 201):
        logger.error('MP preapproval falhou: %s', resp)
        raise SubscriptionError(f"MercadoPago recusou a assinatura: {resp.get('status')}")

    body = resp['response']
    preapproval_id = body.get('id', '')
    init_point = body.get('init_point') or body.get('sandbox_init_point', '')

    sub, _ = StoreSubscription.objects.update_or_create(
        store=store,
        defaults={
            'plan': plan_key,
            'status': StoreSubscription.Status.TRIALING,
            'mp_preapproval_id': preapproval_id,
            # Relógios e timestamps zerados: re-assinar começa limpo.
            'grace_until': None,
            'dunning_since': None,
            'canceled_at': None,
        },
    )
    # NÃO aplica o plano na loja aqui: o dono ainda precisa abrir o init_point e
    # pagar. O plano escolhido fica só na assinatura; store.plan (que governa os
    # feature-gates) só muda quando o preapproval for autorizado (apply_preapproval_event).

    result = {'init_point': init_point, 'preapproval_id': preapproval_id}

    logger.info('Preapproval criado p/ loja %s plano %s: %s', store.slug, plan_key, preapproval_id)
    return result


def apply_preapproval_event(preapproval_id, mp_status):
    """
    Atualiza StoreSubscription a partir de um evento de preapproval do webhook.
    mp_status: 'authorized' | 'paused' | 'cancelled' (MercadoPago).
    """
    sub = StoreSubscription.objects.filter(mp_preapproval_id=preapproval_id).select_related('store').first()
    if not sub:
        return {'processed': False, 'reason': 'subscription_not_found'}
    # Defesa em profundidade: loja isenta nunca tem status/plano mexidos por
    # evento de preapproval (não deveria ter assinatura viva, mas se tiver linha
    # legada com mp_preapproval_id, ignoramos o evento).
    if billing.is_billing_exempt(sub.store):
        return {'processed': False, 'reason': 'billing_exempt'}

    mapping = {
        'authorized': StoreSubscription.Status.ACTIVE,
        'paused': StoreSubscription.Status.PAST_DUE,
        'cancelled': StoreSubscription.Status.CANCELED,
    }
    new_status = mapping.get(mp_status)
    if not new_status:
        return {'processed': False, 'reason': f'unknown_status:{mp_status}'}

    sub.status = new_status
    store = sub.store
    if new_status == StoreSubscription.Status.ACTIVE:
        if not sub.started_at:
            sub.started_at = timezone.now()
            sub.setup_fee_paid = True
        # Relógios de carência/dunning: zerados na recuperação para evitar
        # suspensão instantânea na próxima varredura do ciclo de vida.
        sub.grace_until = None
        sub.dunning_since = None
        # Pagamento autorizado: AGORA o plano pago vale na loja (feature-gates).
        if store.plan != sub.plan:
            store.plan = sub.plan
            store.save(update_fields=['plan'])
        sub.save(update_fields=['status', 'started_at', 'setup_fee_paid', 'grace_until', 'dunning_since'])
    elif new_status == StoreSubscription.Status.CANCELED:
        sub.canceled_at = timezone.now()
        sub.save(update_fields=['status', 'canceled_at'])
        # Assinatura cancelada: loja perde o plano pago e volta pro default.
        if store.plan != billing.DEFAULT_PLAN:
            store.plan = billing.DEFAULT_PLAN
            store.save(update_fields=['plan'])
    else:
        sub.save(update_fields=['status'])
    logger.info('Subscription %s → %s (loja %s)', preapproval_id, new_status, store.slug)
    return {'processed': True, 'status': new_status}


def _cobrancas_do_cartao(preapproval_id):
    """(cobranças já feitas, valor atual) do preapproval no MP, ou None se não deu para ler."""
    try:
        resp = _sdk().preapproval().get(str(preapproval_id))
    except Exception as e:  # rede/SDK: quem chama decide, nada quebra
        logger.error('Falha ao ler preapproval %s: %s', preapproval_id, e)
        return None
    if resp.get('status') != 200:
        logger.error('MP não devolveu o preapproval %s: %s', preapproval_id, resp.get('status'))
        return None
    corpo = resp.get('response') or {}
    cobradas = int((corpo.get('summarized') or {}).get('charged_quantity') or 0)
    valor = Decimal(str((corpo.get('auto_recurring') or {}).get('transaction_amount') or 0))
    return cobradas, valor


def _parcelas_com_o_cartao(sub, cobradas):
    """Parcelas pagas somando as cobranças deste cartão (nunca passa de 10)."""
    return min(billing.PARCELAS_DA_ADESAO, sub.adesao_parcelas_pagas + max(0, cobradas))


def guardar_parcelas_do_cartao(sub):
    """Antes de largar um cartão (troca de plano, cancelamento), soma ao contador
    as parcelas da adesão que ele já cobrou — o próximo caminho cobra só o resto."""
    if not sub or not sub.mp_preapproval_id or sub.adesao_parcelas_pagas >= billing.PARCELAS_DA_ADESAO:
        return
    lido = _cobrancas_do_cartao(sub.mp_preapproval_id)
    if lido is None:
        return
    novas = _parcelas_com_o_cartao(sub, lido[0])
    if novas != sub.adesao_parcelas_pagas:
        sub.adesao_parcelas_pagas = novas
        sub.save(update_fields=['adesao_parcelas_pagas'])


def ajustar_mensalidade_do_cartao(sub):
    """Cartão com a adesão diluída: quando as 10 parcelas se completam, a
    recorrência baixa para a mensalidade cheia. Roda todo dia
    (tasks.ajustar_mensalidades_do_cartao); idempotente."""
    if not sub or not sub.mp_preapproval_id or billing.is_billing_exempt(sub.store):
        return {'ajustado': False, 'motivo': 'fora'}
    if sub.adesao_parcelas_pagas >= billing.PARCELAS_DA_ADESAO:
        return {'ajustado': False, 'motivo': 'quitada'}
    lido = _cobrancas_do_cartao(sub.mp_preapproval_id)
    if lido is None:
        return {'ajustado': False, 'motivo': 'mp_indisponivel'}
    cobradas, valor_atual = lido
    if _parcelas_com_o_cartao(sub, cobradas) < billing.PARCELAS_DA_ADESAO:
        return {'ajustado': False, 'motivo': 'faltam_parcelas'}
    mensal = Decimal(str(billing.get_plan(sub.plan)['monthly_price']))
    if valor_atual > mensal:
        resp = _sdk().preapproval().update(sub.mp_preapproval_id, {
            'auto_recurring': {'transaction_amount': float(mensal), 'currency_id': 'BRL'},
        })
        if resp.get('status') not in (200, 201):
            logger.error('MP recusou baixar a recorrência %s: %s', sub.mp_preapproval_id, resp)
            return {'ajustado': False, 'motivo': 'mp_recusou'}
    sub.adesao_parcelas_pagas = billing.PARCELAS_DA_ADESAO
    sub.save(update_fields=['adesao_parcelas_pagas'])
    logger.info('Adesão quitada no cartão: loja %s volta a %s/mês', sub.store.slug, mensal)
    return {'ajustado': True}


def cancel_subscription(store):
    """Cancela o preapproval no MP e marca a assinatura como canceled."""
    # Loja isenta NÃO pode ter o preapproval no MP tocado nem o plano resetado:
    # guarda ANTES de qualquer chamada ao MP (mesma proteção de create/change_plan).
    if billing.is_billing_exempt(store):
        raise SubscriptionError('Loja isenta de cobrança (grandfather).')
    sub = StoreSubscription.objects.filter(store=store).first()
    if not sub:
        raise SubscriptionError('Loja sem assinatura.')
    if sub.mp_preapproval_id:
        guardar_parcelas_do_cartao(sub)
        try:
            _sdk().preapproval().update(sub.mp_preapproval_id, {'status': 'cancelled'})
        except Exception as e:
            logger.error('Falha ao cancelar preapproval %s: %s', sub.mp_preapproval_id, e)
    sub.status = StoreSubscription.Status.CANCELED
    sub.canceled_at = timezone.now()
    sub.save(update_fields=['status', 'canceled_at'])
    if store.plan != billing.DEFAULT_PLAN:
        store.plan = billing.DEFAULT_PLAN
        store.save(update_fields=['plan'])
    return sub


def change_plan(store, new_plan, payer_email, back_url):
    """Troca de plano = cancela o preapproval atual e cria um novo do plano alvo."""
    # Loja isenta NÃO entra no fluxo de cobrança: guarda ANTES de cancelar o
    # preapproval no MP, senão a loja ficaria sem autorização de pagamento e
    # create_subscription levantaria depois (estado meio-cancelado).
    if billing.is_billing_exempt(store):
        raise SubscriptionError('Loja isenta de cobrança (grandfather).')
    if new_plan not in billing.PLAN_CATALOG:
        raise SubscriptionError('Plano inválido.')
    existing = StoreSubscription.objects.filter(store=store).first()
    if existing and existing.mp_preapproval_id:
        guardar_parcelas_do_cartao(existing)
        try:
            _sdk().preapproval().update(existing.mp_preapproval_id, {'status': 'cancelled'})
        except Exception as e:
            logger.error('Falha ao cancelar preapproval antigo: %s', e)
    return create_subscription(store, new_plan, payer_email, back_url)


def mark_setup_fee_paid(external_reference, mp_status):
    """Marca setup_fee_paid=True quando o pagamento da adesão é aprovado.
    external_reference no formato 'setup:<store_slug>'."""
    if not (external_reference or '').startswith('setup:'):
        return {'processed': False, 'reason': 'not_setup_ref'}
    if mp_status != 'approved':
        return {'processed': False, 'reason': 'not_approved'}
    slug = external_reference.split(':', 1)[1]
    sub = StoreSubscription.objects.filter(store__slug=slug).first()
    if not sub:
        return {'processed': False, 'reason': 'subscription_not_found'}
    if not sub.setup_fee_paid:
        sub.setup_fee_paid = True
        sub.save(update_fields=['setup_fee_paid'])
        logger.info('Setup fee paga p/ loja %s', slug)
    return {'processed': True, 'slug': slug}

def assinar_no_anual(store, plan_key, *, criado_por=None):
    """Contrata o plano no ANUAL: grava o ciclo e emite a fatura PIX do ano.

    NÃO abre preapproval no Mercado Pago. Preapproval é cartão recorrente
    mensal; misturar os dois cobraria o ano inteiro E deixaria uma recorrência
    autorizada no cartão do lojista.

    Quem fecha 12 meses não paga implantação — a regra mora em
    `billing.cobra_adesao` e aqui não se repete.
    """
    from apps.stores.services import pix_billing_service

    if billing.is_billing_exempt(store):
        raise SubscriptionError('Loja isenta de cobrança (grandfather).')

    sub, _ = StoreSubscription.objects.update_or_create(
        store=store,
        defaults={
            'plan': plan_key,
            'billing_cycle': StoreSubscription.BillingCycle.ANNUAL,
            'status': StoreSubscription.Status.TRIALING,
            # Anual não tem cartão recorrente: o campo fica vazio de propósito,
            # e limpá-lo evita que uma assinatura mensal anterior deixe um id
            # órfão apontando para uma recorrência que ninguém mais lê.
            'mp_preapproval_id': '',
            'canceled_at': None,
        },
    )
    fatura = pix_billing_service.generate_invoice(sub)
    logger.info(
        'Assinatura ANUAL para loja %s plano %s (fatura=%s)',
        store.slug, plan_key, getattr(fatura, 'id', None),
    )
    return {'billing_cycle': 'annual', 'invoice_id': str(getattr(fatura, 'id', '') or '')}
