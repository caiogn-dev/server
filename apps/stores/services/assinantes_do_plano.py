"""Assinantes do plano de saladas, vistos e ajustados pelo lojista.

Lista quem assinou (com o que falta e quando vence) e faz as três ações que
antes eram feitas no shell de produção: estender a validade, creditar saladas
e cancelar. Toda ação fica gravada em `plano.ajustes` com autor e motivo.
"""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

VENCENDO_DIAS = 5
MAX_DIAS = 90
MAX_SALADAS = 60


class AjusteInvalido(ValueError):
    pass


def _entregas_restantes(plano) -> int:
    from apps.stores.models.cashback import StoreDeliveryCoupon
    c = StoreDeliveryCoupon.objects.filter(store=plano.store, source_ref=plano.source_ref).first()
    return int(c.remaining) if c else 0


def _status_visivel(plano, agora) -> str:
    if plano.status == plano.Status.ATIVO and plano.expires_at and plano.expires_at <= agora:
        return 'vencido'
    return plano.status


def serializar(plano, agora=None) -> dict:
    agora = agora or timezone.now()
    usos = sorted(plano.usos.all(), key=lambda u: u.created_at, reverse=True)
    return {
        'id': str(plano.id),
        'nome': plano.payer_name or '',
        'phone': plano.phone,
        'plano': f'{plano.tamanho_nome or plano.tamanho} {plano.faixa_nome or plano.faixa}'.strip(),
        'tamanho': plano.tamanho,
        'faixa': plano.faixa,
        'sabores': list(plano.sabores or []),
        'saladas': plano.saladas,
        'restantes': plano.restantes,
        'premium_restantes': plano.premium_restantes,
        'entregas': plano.entregas,
        'entregas_restantes': _entregas_restantes(plano),
        'valor': str(plano.valor),
        'status': _status_visivel(plano, agora),
        'pago_em': plano.paid_at.isoformat() if plano.paid_at else None,
        'vence_em': plano.expires_at.isoformat() if plano.expires_at else None,
        'criado_em': plano.created_at.isoformat(),
        'usos': [
            {
                'pedido': u.order.order_number if u.order_id else None,
                'pedido_id': str(u.order_id) if u.order_id else None,
                'quantidade': u.quantidade,
                'devolvido': u.devolvido,
                'em': u.created_at.isoformat(),
            }
            for u in usos[:20]
        ],
        'ajustes': list(plano.ajustes or []),
        'forma_pagamento': plano.forma_pagamento or 'pix',
        'bandeira': plano.bandeira or '',
    }


def _buscar(qs, busca: str):
    """Telefone (qualquer formato, basta um pedaço dos dígitos) ou nome."""
    from django.db.models import Q
    busca = (busca or '').strip()
    if not busca:
        return qs
    digitos = ''.join(c for c in busca if c.isdigit())
    filtro = Q(payer_name__icontains=busca)
    if len(digitos) >= 4:
        # (63) 98888-7777 → 63988887777, gravado como 5563988887777.
        filtro |= Q(phone__contains=digitos[-11:] if len(digitos) > 11 else digitos)
    return qs.filter(filtro)


def listar(store, filtro: str = 'ativos', busca: str = '') -> dict:
    from apps.stores.models import StoreSaladPlan

    agora = timezone.now()
    base = StoreSaladPlan.objects.filter(store=store).prefetch_related('usos__order')
    S = StoreSaladPlan.Status
    ativos = base.filter(status=S.ATIVO, expires_at__gt=agora)
    filtros = {
        'ativos': ativos,
        'vencendo': ativos.filter(expires_at__lte=agora + timedelta(days=VENCENDO_DIAS)),
        'vencidos': base.filter(status=S.ATIVO, expires_at__lte=agora),
        'pendentes': base.filter(status=S.PENDENTE),
        'cancelados': base.filter(status=S.CANCELADO),
    }
    qs = filtros.get(filtro, ativos)
    if (busca or '').strip():
        # Buscando um cliente: procura em todos os planos, não só no filtro.
        qs = _buscar(base.exclude(status=S.PENDENTE, created_at__lt=agora - timedelta(days=7)), busca)
    lista = list(ativos)
    resumo = {
        'ativos': len(lista),
        'saladas_a_entregar': sum(p.restantes for p in lista),
        'vencendo': sum(1 for p in lista if p.expires_at <= agora + timedelta(days=VENCENDO_DIAS)),
        'vendido_no_mes': str(sum(
            (p.valor for p in base.filter(
                status__in=[S.ATIVO, S.CANCELADO],
                paid_at__gte=agora.replace(day=1, hour=0, minute=0, second=0, microsecond=0),
            )),
            start=0,
        )),
    }
    return {'resumo': resumo, 'assinantes': [serializar(p, agora) for p in qs.order_by('expires_at', 'created_at')]}


def _inteiro(valor, nome, maximo) -> int:
    try:
        n = int(valor)
    except (TypeError, ValueError):
        raise AjusteInvalido(f'{nome} inválido.')
    if n <= 0 or n > maximo:
        raise AjusteInvalido(f'{nome} precisa ficar entre 1 e {maximo}.')
    return n


def ajustar(plano_id, store, acao: str, dados: dict, autor) -> dict:
    from apps.stores.models import StoreSaladPlan
    from apps.stores.models.cashback import StoreDeliveryCoupon

    if acao == 'confirmar_pagamento':
        return _confirmar_pagamento(plano_id, store, autor)
    if acao == 'cancelar' and _pendente(plano_id, store):
        return _cancelar_pendente(plano_id, store, dados, autor)

    motivo = str(dados.get('motivo') or '').strip()
    if not motivo:
        raise AjusteInvalido('Diga o motivo.')

    with transaction.atomic():
        plano = StoreSaladPlan.objects.select_for_update().filter(id=plano_id, store=store).first()
        if plano is None:
            raise LookupError
        if plano.status != StoreSaladPlan.Status.ATIVO:
            raise AjusteInvalido('Só dá para ajustar plano pago e ativo.')

        cupom = StoreDeliveryCoupon.objects.select_for_update().filter(
            store=store, source_ref=plano.source_ref,
        ).first()
        agora = timezone.now()
        registro = {'acao': acao, 'motivo': motivo, 'autor': getattr(autor, 'username', '') or str(autor),
                    'em': agora.isoformat()}

        if acao == 'estender':
            dias = _inteiro(dados.get('dias'), 'Dias', MAX_DIAS)
            # Plano já vencido volta a contar de hoje; senão soma à validade.
            base = plano.expires_at if plano.expires_at and plano.expires_at > agora else agora
            plano.expires_at = base + timedelta(days=dias)
            plano.save(update_fields=['expires_at'])
            if cupom:
                cupom.expires_at = plano.expires_at
                cupom.save(update_fields=['expires_at'])
            registro['dias'] = dias
        elif acao == 'creditar':
            qtd = _inteiro(dados.get('saladas'), 'Saladas', MAX_SALADAS)
            plano.restantes += qtd
            plano.save(update_fields=['restantes'])
            registro['saladas'] = qtd
        elif acao == 'baixar_saladas':
            # Salada entregue fora do site (balcão, WhatsApp, PDV): sai do
            # saldo, senão o site paga a mesma salada de novo depois.
            qtd = _inteiro(dados.get('saladas'), 'Saladas', MAX_SALADAS)
            if qtd > plano.restantes:
                raise AjusteInvalido(f'O plano só tem {plano.restantes} salada(s).')
            plano.restantes -= qtd
            plano.save(update_fields=['restantes'])
            registro['saladas'] = qtd
        elif acao == 'baixar_entregas':
            qtd = _inteiro(dados.get('entregas'), 'Entregas', MAX_SALADAS)
            disponiveis = int(cupom.remaining) if cupom else 0
            if qtd > disponiveis:
                raise AjusteInvalido(f'O plano só tem {disponiveis} entrega(s) grátis.')
            cupom.remaining -= qtd
            cupom.save(update_fields=['remaining'])
            registro['entregas'] = qtd
        elif acao == 'cancelar':
            plano.status = StoreSaladPlan.Status.CANCELADO
            registro['restantes'] = plano.restantes
            plano.save(update_fields=['status'])
            if cupom and cupom.remaining:
                registro['entregas'] = cupom.remaining
                cupom.remaining = 0
                cupom.save(update_fields=['remaining'])
        else:
            raise AjusteInvalido('Ação desconhecida.')

        plano.ajustes = [*(plano.ajustes or []), registro]
        plano.save(update_fields=['ajustes'])
    return serializar(plano)


def _confirmar_pagamento(plano_id, store, autor) -> dict:
    """A loja passou a maquininha: a venda vira paga e o signal ativa o plano.

    Só para plano PENDENTE da maquininha — o Pix se confirma sozinho no webhook.
    """
    from apps.stores.models import StoreOrder, StoreSaladPlan

    with transaction.atomic():
        plano = StoreSaladPlan.objects.select_for_update().filter(id=plano_id, store=store).first()
        if plano is None:
            raise LookupError
        if plano.status != StoreSaladPlan.Status.PENDENTE or plano.forma_pagamento != 'maquininha':
            raise AjusteInvalido('Só dá para confirmar plano pendente da maquininha.')
        venda = (StoreOrder.objects.select_for_update()
                 .filter(store=store, source='plano', metadata__plano_id=str(plano.id)).first())
        if venda is None:
            raise AjusteInvalido('Venda do plano não encontrada.')
        agora = timezone.now()
        plano.ajustes = [*(plano.ajustes or []), {
            'acao': 'confirmar_pagamento', 'motivo': f'Pago na maquininha ({plano.bandeira})',
            'autor': getattr(autor, 'username', '') or str(autor), 'em': agora.isoformat(),
        }]
        plano.save(update_fields=['ajustes'])
        venda.payment_status = StoreOrder.PaymentStatus.PAID
        venda.status = StoreOrder.OrderStatus.CONFIRMED
        venda.paid_at = agora
        venda.save(update_fields=['payment_status', 'status', 'paid_at', 'updated_at'])
    plano.refresh_from_db()
    return serializar(plano)


def _pendente(plano_id, store) -> bool:
    from apps.stores.models import StoreSaladPlan
    return StoreSaladPlan.objects.filter(
        id=plano_id, store=store, status=StoreSaladPlan.Status.PENDENTE,
    ).exists()


def _vendas_do_plano(store, plano):
    from apps.stores.models import StoreOrder
    return StoreOrder.objects.select_for_update().filter(
        store=store, source='plano', metadata__plano_id=str(plano.id),
    )


def _cancelar_vendas_em_aberto(vendas):
    from apps.stores.models import StoreOrder
    for venda in vendas:
        if venda.payment_status == StoreOrder.PaymentStatus.PAID:
            continue
        venda.status = StoreOrder.OrderStatus.CANCELLED
        venda.payment_status = StoreOrder.PaymentStatus.FAILED
        venda.save(update_fields=['status', 'payment_status', 'updated_at'])


def _cancelar_pendente(plano_id, store, dados, autor) -> dict:
    """Pendente (Pix não pago, cartão que ficou em análise): cancela sem pedir motivo."""
    from apps.stores.models import StoreSaladPlan

    with transaction.atomic():
        plano = StoreSaladPlan.objects.select_for_update().filter(id=plano_id, store=store).first()
        if plano is None:
            raise LookupError
        if plano.status != StoreSaladPlan.Status.PENDENTE:
            raise AjusteInvalido('Este plano não está mais pendente.')
        vendas = list(_vendas_do_plano(store, plano))
        if any(v.payment_status == 'paid' for v in vendas):
            raise AjusteInvalido('O pagamento já entrou. Atualize a lista.')
        _cancelar_vendas_em_aberto(vendas)
        plano.status = StoreSaladPlan.Status.CANCELADO
        plano.ajustes = [*(plano.ajustes or []), {
            'acao': 'cancelar', 'motivo': str(dados.get('motivo') or '').strip() or 'Pendente cancelado',
            'autor': getattr(autor, 'username', '') or str(autor), 'em': timezone.now().isoformat(),
        }]
        plano.save(update_fields=['status', 'ajustes'])
    return serializar(plano)


def excluir(plano_id, store) -> None:
    """Some com plano que nunca foi pago (pendente ou cancelado antes de pagar).

    Plano pago não se exclui: é histórico de venda. A venda em aberto fica
    cancelada (não apagada) para o caixa continuar batendo.
    """
    from apps.stores.models import StoreSaladPlan

    with transaction.atomic():
        plano = StoreSaladPlan.objects.select_for_update().filter(id=plano_id, store=store).first()
        if plano is None:
            raise LookupError
        if plano.status == StoreSaladPlan.Status.ATIVO or plano.paid_at is not None:
            raise AjusteInvalido('Plano pago não se exclui. Cancele.')
        vendas = list(_vendas_do_plano(store, plano))
        if any(v.payment_status == 'paid' for v in vendas):
            raise AjusteInvalido('O pagamento deste plano já entrou. Não dá para excluir.')
        _cancelar_vendas_em_aberto(vendas)
        plano.delete()


#: Como o lojista recebeu o plano vendido fora do site → payment_method da venda.
PAGAMENTOS_NO_BALCAO = {
    'cash': 'cash', 'pix': 'pix', 'card_on_delivery': 'card_on_delivery',
    'voucher_on_delivery': 'voucher_on_delivery', 'bank_transfer': 'bank_transfer',
}


def lancar(store, dados: dict, autor) -> dict:
    """Plano vendido no balcão ou no WhatsApp: entra JÁ PAGO e ativo.

    Usa a mesma cotação do site (tamanho, faixa, sabores) e a mesma venda
    `source='plano'` — o caixa conta a venda e o cliente vê o saldo no site.
    `ja_usadas`/`entregas_usadas`: o que ele já levou antes de lançar.
    """
    from apps.stores.models import StoreOrder, StoreSaladPlan
    from apps.stores.models.cashback import StoreDeliveryCoupon
    from apps.stores.services.carteira_service import CarteiraService
    from apps.stores.services.plano_de_saladas import PlanoDeSaladas, _dinheiro

    metodo = PAGAMENTOS_NO_BALCAO.get(str(dados.get('pagamento') or ''))
    if metodo is None:
        raise AjusteInvalido('Diga como o cliente pagou.')
    sabores = dados.get('sabores') or []
    if not isinstance(sabores, list):
        raise AjusteInvalido('Sabores inválidos.')
    nome = str(dados.get('nome') or '').strip()
    ja_usadas = _opcional(dados.get('ja_usadas'), 'Saladas já usadas')
    entregas_usadas = _opcional(dados.get('entregas_usadas'), 'Entregas já usadas')
    autor_nome = getattr(autor, 'username', '') or str(autor)

    try:
        with transaction.atomic():
            reserva = PlanoDeSaladas.reservar(
                store, str(dados.get('phone') or ''), str(dados.get('tamanho') or ''),
                str(dados.get('faixa') or ''), [str(s) for s in sabores][:20],
                payer_name=nome, previa=True, forma_pagamento=metodo,
            )
            plano = StoreSaladPlan.objects.select_for_update().get(id=reserva['plano_id'])
            if dados.get('valor') not in (None, ''):
                try:
                    valor = _dinheiro(dados['valor'])
                except Exception:
                    raise AjusteInvalido('Valor inválido.')
                if valor < 0:
                    raise AjusteInvalido('Valor inválido.')
                plano.valor = valor
                plano.save(update_fields=['valor'])
            if ja_usadas > plano.saladas:
                raise AjusteInvalido(f'O plano tem {plano.saladas} saladas.')
            if entregas_usadas > plano.entregas:
                raise AjusteInvalido(f'O plano tem {plano.entregas} entregas.')

            venda = PlanoDeSaladas._venda_pendente(
                plano, metodo, {'lancado_no_painel': True, 'lancado_por': autor_nome},
            )
            # Paga → o signal ativa o plano (saladas, validade, entregas).
            agora = timezone.now()
            venda.payment_status = StoreOrder.PaymentStatus.PAID
            venda.status = StoreOrder.OrderStatus.CONFIRMED
            venda.paid_at = agora
            venda.save(update_fields=['payment_status', 'status', 'paid_at', 'updated_at'])
            plano.refresh_from_db()
            if plano.status != StoreSaladPlan.Status.ATIVO:
                raise AjusteInvalido('Não consegui ativar o plano.')

            registro = {'acao': 'lancar', 'motivo': f'Vendido fora do site ({metodo})',
                        'autor': autor_nome, 'em': agora.isoformat()}
            if ja_usadas:
                plano.restantes -= ja_usadas
                registro['saladas'] = ja_usadas
            if entregas_usadas:
                StoreDeliveryCoupon.objects.filter(store=store, source_ref=plano.source_ref).update(
                    remaining=max(0, plano.entregas - entregas_usadas),
                )
                registro['entregas'] = entregas_usadas
            plano.ajustes = [*(plano.ajustes or []), registro]
            plano.save(update_fields=['restantes', 'ajustes'])
    except ValueError as e:
        raise AjusteInvalido(str(e))

    usuario = CarteiraService._cadastrar_cliente(store, plano.phone, nome)
    if usuario is not None:
        StoreOrder.objects.filter(id=venda.id).update(customer=usuario)
    return serializar(plano)


def _opcional(valor, nome) -> int:
    if valor in (None, ''):
        return 0
    try:
        n = int(valor)
    except (TypeError, ValueError):
        raise AjusteInvalido(f'{nome} inválido.')
    if n < 0:
        raise AjusteInvalido(f'{nome} inválido.')
    return n
