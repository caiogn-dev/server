"""Cobrança de assinatura SaaS via PIX (fatura mensal/anual).

A fatura é um StorePayment avulso (order=None) cobrado na conta da PLATAFORMA
(subscription_service._sdk()), não no gateway da loja. Reconciliação e ciclo
de vida reaproveitam a infra existente.
"""
import logging
from decimal import Decimal
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.utils import timezone
from apps.stores import billing
from apps.stores.models import StorePayment, StoreSubscription
from apps.stores.services import mp_orders, subscription_service

logger = logging.getLogger(__name__)

#: Reexportado de `billing` para nao existir uma segunda copia do numero.
#: Quem muda o desconto anual mexe em UM lugar.
ANNUAL_MONTHS_CHARGED = billing.MESES_COBRADOS_NO_ANUAL  # paga 10, leva 12


# A Orders API do Mercado Pago só aceita external_reference em [A-Za-z0-9_-],
# até 64 caracteres. "subpix:<uuid>:<mês>" voltava 400 "does not match
# pattern" e nenhuma fatura de assinatura nasceu até 03/10/2026. O prefixo
# antigo continua reconhecido na leitura (webhook, lista de faturas).
PREFIXO_FATURA = "subpix-"
PREFIXOS_DE_FATURA = ("subpix-", "subpix:")


def eh_fatura_de_assinatura(referencia) -> bool:
    return str(referencia or "").startswith(PREFIXOS_DE_FATURA)


def _period_key(subscription, now):
    if subscription.billing_cycle == StoreSubscription.BillingCycle.ANNUAL:
        return now.strftime("%Y")
    return now.strftime("%Y-%m")


def _invoice_amount(plan, cycle):
    monthly = Decimal(str(plan["monthly_price"]))
    if cycle == StoreSubscription.BillingCycle.ANNUAL:
        return monthly * ANNUAL_MONTHS_CHARGED
    return monthly


def _validade_do_pix(bruto, now):
    """Quando o PIX vence, segundo o Mercado Pago. Sem a data, 24 h."""
    from django.utils.dateparse import parse_datetime
    try:
        quando = parse_datetime(bruto) if bruto else None
    except (TypeError, ValueError):
        quando = None
    return quando or (now + timezone.timedelta(hours=24))


def generate_invoice(subscription, now=None):
    """Gera (ou retorna a existente) a fatura PIX do período atual. None se isenta."""
    store = subscription.store
    if billing.is_billing_exempt(store):
        return None
    now = now or timezone.now()
    period_key = _period_key(subscription, now)
    ext_ref = f"{PREFIXO_FATURA}{subscription.id}-{period_key}"

    referencia_antiga = f"subpix:{subscription.id}:{period_key}"
    existing = StorePayment.objects.filter(
        store=store, external_reference__in=[ext_ref, referencia_antiga],
        status__in=[StorePayment.PaymentStatus.PENDING, StorePayment.PaymentStatus.COMPLETED],
    ).first()
    if existing and (
        existing.status == StorePayment.PaymentStatus.COMPLETED
        or not existing.expires_at or existing.expires_at > now
    ):
        return existing

    plan = billing.get_plan(subscription.plan)
    adicionais = billing.valor_dos_adicionais(subscription.adicionais, subscription.billing_cycle)
    # Adesão diluída (22/12): até a 10ª mensalidade, uma parcela entra junto.
    parcela, numero_da_parcela = billing.parcela_da_adesao_na_fatura(
        subscription.plan, subscription.billing_cycle, subscription.adesao_parcelas_pagas,
    )
    amount = _invoice_amount(plan, subscription.billing_cycle) + adicionais["total"] + parcela
    kind = "annual" if subscription.billing_cycle == StoreSubscription.BillingCycle.ANNUAL else "monthly"
    rotulo_da_parcela = (
        f" + adesão {numero_da_parcela}/{billing.PARCELAS_DA_ADESAO}" if numero_da_parcela else ""
    )

    # Orders API (/v1/orders), igual ao PIX das lojas. A rota antiga
    # (/v1/payments) responde 403 PolicyAgent para esta aplicação desde 19/08 —
    # deixá-la aqui manteria a NOSSA cobrança morta depois de consertar a delas.
    valor = str(Decimal(str(amount)).quantize(Decimal("0.01")))
    email_pagador = (
        getattr(store, "owner_email", None) or f"{store.slug}@cardapidex.com.br"
    )
    payload = {
        "type": "online",
        "processing_mode": "automatic",
        "total_amount": valor,
        "external_reference": ext_ref,
        "description": f"Cardapidex {plan['name']} — {store.name} ({kind}{rotulo_da_parcela})"[:256],
        "payer": {"email": email_pagador},
        "transactions": {"payments": [{
            "amount": valor,
            "payment_method": {"id": "pix", "type": "bank_transfer"},
        }]},
    }
    status_code, body = mp_orders.create_order(
        subscription_service.access_token(), payload,
    )
    criado, _st, _pid, _detalhe = mp_orders.interpret(status_code, body)
    if not criado:
        logger.error("Falha ao gerar PIX de assinatura p/ %s: %s", store.slug, body)
        raise RuntimeError(f"MercadoPago recusou o PIX da fatura: {status_code}")
    tx = mp_orders.extract_pix(body)
    validade = _validade_do_pix(tx.get('date_of_expiration'), now)

    if existing:
        # O PIX da Orders API vence em ~24 h. Fatura ainda em aberto ganha
        # código novo na MESMA linha — o aviso de véspera/dia não pode mandar
        # um código morto (03/10).
        existing.external_id = str(tx.get("payment_id") or "")
        existing.qr_code = tx.get("qr_code", "")
        existing.qr_code_base64 = tx.get("qr_code_base64", "")
        existing.ticket_url = tx.get("ticket_url", "")
        existing.expires_at = validade
        existing.save(update_fields=[
            'external_id', 'qr_code', 'qr_code_base64', 'ticket_url', 'expires_at', 'updated_at',
        ])
        return existing

    return StorePayment.objects.create(
        store=store, order=None,
        amount=amount, currency="BRL",
        payment_method=StorePayment.PaymentMethod.PIX,
        status=StorePayment.PaymentStatus.PENDING,
        external_id=str(tx.get("payment_id") or ""),
        external_reference=ext_ref,
        qr_code=tx.get("qr_code", ""),
        qr_code_base64=tx.get("qr_code_base64", ""),
        ticket_url=tx.get("ticket_url", ""),
        expires_at=validade,
        metadata={
            "kind": kind, "subscription_id": str(subscription.id),
            "period_key": period_key, "sent_steps": [],
            # Quais adicionais esta fatura cobrou: pagá-la quita a implantação
            # deles (apply_invoice_paid). Sem isso a implantação voltaria
            # todo mês.
            "adicionais": adicionais["chaves"],
            # Pagá-la conta a parcela da adesão (apply_invoice_paid).
            **({"adesao_parcela": numero_da_parcela} if numero_da_parcela else {}),
        },
    )


def apply_invoice_paid(store_payment):
    """Fatura PIX paga → avança a assinatura. Idempotente."""
    meta = store_payment.metadata or {}
    sub_id = meta.get("subscription_id")
    if not sub_id:
        return {"processed": False, "reason": "no_subscription"}
    if meta.get("applied"):
        return {"processed": False, "reason": "already_applied"}
    sub = StoreSubscription.objects.select_related("store").filter(pk=sub_id).first()
    if not sub:
        return {"processed": False, "reason": "subscription_not_found"}
    store = sub.store
    if billing.is_billing_exempt(store):
        return {"processed": False, "reason": "billing_exempt"}

    now = timezone.now()
    base = sub.current_period_end if (sub.current_period_end and sub.current_period_end > now) else now
    months = 12 if meta.get("kind") == "annual" else 1
    sub.current_period_end = base + relativedelta(months=months)
    sub.status = StoreSubscription.Status.ACTIVE
    sub.dunning_since = None
    sub.grace_until = None
    sub.downgraded_for_nonpayment = False
    if not sub.started_at:
        sub.started_at = now
    sub.save(update_fields=[
        "current_period_end", "status", "dunning_since", "grace_until",
        "downgraded_for_nonpayment", "started_at",
    ])
    if store.plan != sub.plan:
        store.plan = sub.plan
        store.save(update_fields=["plan"])

    if meta.get("adesao_parcela"):
        # O número da parcela, não um +1: webhook repetido ou fora de ordem não
        # conta parcela a mais (a trava de "applied" acima já barra o repetido).
        sub.adesao_parcelas_pagas = max(sub.adesao_parcelas_pagas, int(meta["adesao_parcela"]))
        sub.save(update_fields=["adesao_parcelas_pagas"])

    quitados = [c for c in meta.get("adicionais") or [] if c in (sub.adicionais or {})]
    if quitados:
        for chave in quitados:
            sub.adicionais[chave] = {**(sub.adicionais[chave] or {}), "implantacao_quitada": True}
        sub.save(update_fields=["adicionais"])

    meta["applied"] = True
    store_payment.metadata = meta
    store_payment.save(update_fields=["metadata"])
    logger.info("Fatura %s paga → assinatura %s ACTIVE até %s", store_payment.id, sub.id, sub.current_period_end)
    return {"processed": True, "period_end": sub.current_period_end}
