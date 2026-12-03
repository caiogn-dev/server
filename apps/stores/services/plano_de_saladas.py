"""Plano de saladas: o cliente compra N saladas adiantado e pede sem pagar a salada.

CONFIGURAÇÃO (metadata da loja, chave `planos_de_saladas`) — preço é dado, não
código; cada loja monta a própria tabela:

    {
      "ativo": true,
      "tamanhos": [{"id": "mensal", "nome": "Mensal", "saladas": 15,
                    "entregas": 10, "dias": 30}, ...],
      "faixas": [{"id": "classico", "nome": "Clássico",
                  "produtos": ["<id>", ...],
                  "precos": {"1": "33.90", "2": "34.90"}},          # por nº de sabores
                 {"id": "all", "nome": "ALL Inclusive", "produtos": [...],
                  "premium": ["<id salmão>", ...], "premium_a_cada": 5,
                  "precos": {"todos": "43.90"}}]                      # sem escolha
    }

O preço do plano é `saladas × preço da faixa pelo número de sabores`: quanto
menos sabores o cliente escolhe, mais barato (a cozinha prepara em lote).

FLUXO
1. `reservar` cria o plano PENDENTE (guarda faixa e sabores) e devolve a
   referência da cobrança. `comprar` faz isso e gera o Pix.
2. O webhook do Pix pago chama `aplicar_pagamento`: ativa as saladas, concede
   as entregas grátis (os mesmos cupons da carteira) e registra a VENDA.
3. No checkout, `desconto_do_carrinho` abate as saladas do plano (telefone
   COMPROVADO) e `consumir` baixa o crédito depois que o pedido existe.
"""
import logging
import uuid
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.stores.services.origem_utm import limpar_utm

logger = logging.getLogger(__name__)

PREFIXO = 'plano-'
_CENTAVOS = Decimal('0.01')


def e_de_plano(external_reference) -> bool:
    return str(external_reference or '').startswith(PREFIXO)


def _dinheiro(valor) -> Decimal:
    return Decimal(str(valor)).quantize(_CENTAVOS, rounding=ROUND_HALF_UP)


class PlanoDeSaladas:

    # ── configuração ────────────────────────────────────────────────────

    @staticmethod
    def config(store, previa: bool = False) -> dict:
        """`previa`: o dono vê (e compra) pelo link ?previa=1 antes de ligar
        para todo mundo — com `ativo: false, previa: true` no metadata o
        cliente comum não vê nada. Tamanho/faixa `oculto` (ex.: plano de teste
        de R$ 1) só existe na prévia."""
        bruto = (getattr(store, 'metadata', None) or {}).get('planos_de_saladas') or {}
        na_previa = bool(previa and bruto.get('previa'))
        visivel = lambda x: x.get('id') and (na_previa or not x.get('oculto'))  # noqa: E731
        return {
            'ativo': bool(bruto.get('ativo')) or na_previa,
            'tamanhos': [t for t in (bruto.get('tamanhos') or []) if visivel(t)],
            'faixas': [f for f in (bruto.get('faixas') or []) if visivel(f)],
            'maquininha': PlanoDeSaladas._maquininha(bruto),
        }

    @staticmethod
    def _maquininha(bruto):
        """Bandeiras que a loja cobra levando a maquininha, ou None se não leva.

        Config da loja (`planos_de_saladas.maquininha`): {'cartao': bool,
        'vales': ['Alelo', 'LeCard', …]}. Nada fixo aqui: cada loja diz o que aceita.
        """
        m = bruto.get('maquininha')
        if not isinstance(m, dict):
            return None
        vales = [str(v).strip() for v in (m.get('vales') or []) if str(v).strip()]
        cartao = bool(m.get('cartao'))
        if not cartao and not vales:
            return None
        return {'cartao': cartao, 'vales': vales}

    @staticmethod
    def _tamanho(cfg, tamanho_id):
        return next((t for t in cfg['tamanhos'] if t['id'] == tamanho_id), None)

    @staticmethod
    def _faixa(cfg, faixa_id):
        return next((f for f in cfg['faixas'] if f['id'] == faixa_id), None)

    @staticmethod
    def cotar(store, tamanho_id: str, faixa_id: str, sabores, previa: bool = False) -> dict:
        """Preço e conteúdo do plano escolhido. Levanta ValueError com a frase
        que o cliente lê quando a escolha não fecha."""
        cfg = PlanoDeSaladas.config(store, previa=previa)
        if not cfg['ativo']:
            raise ValueError('Os planos não estão ativos nesta loja.')
        tamanho = PlanoDeSaladas._tamanho(cfg, tamanho_id)
        faixa = PlanoDeSaladas._faixa(cfg, faixa_id)
        if tamanho is None or faixa is None:
            raise ValueError('Plano indisponível.')

        produtos = [str(p) for p in (faixa.get('produtos') or [])]
        cota = None
        if faixa.get('precos_por_tamanho'):
            escolhidos, preco = PlanoDeSaladas._preco_da_escada(faixa, tamanho, produtos, sabores)
            cota = PlanoDeSaladas._cota_da_mistura(faixa, escolhidos)
        else:
            escolhidos, preco = PlanoDeSaladas._preco_por_sabores(faixa, produtos, sabores)

        preco = _dinheiro(preco)
        pagas = int(tamanho.get('saladas') or 0)
        if pagas <= 0 or preco <= 0:
            raise ValueError('Plano indisponível.')
        valor = _dinheiro(preco * pagas)
        if tamanho.get('preco_fixo') is not None:
            # Plano de teste do dono: valor fechado (R$ 1), independe da faixa.
            valor = _dinheiro(tamanho['preco_fixo'])
            preco = _dinheiro(valor / pagas)
        # Salada de presente do combo grande: entra no crédito, não na cobrança.
        bonus = max(0, int(tamanho.get('bonus') or 0))
        saladas = pagas + bonus
        premium = [str(p) for p in (faixa.get('premium') or []) if str(p) in escolhidos]
        a_cada = int(faixa.get('premium_a_cada') or 0)
        premium_limite = (saladas // a_cada) if (premium and a_cada > 0) else 0
        if cota is not None:
            # Mistura paga a média: o sabor acima dela fica com a parte dele.
            premium, parte = cota
            premium_limite = -(-saladas * parte // len(escolhidos)) if premium else 0
        return {
            'tamanho': tamanho['id'], 'tamanho_nome': tamanho.get('nome') or tamanho['id'],
            'faixa': faixa['id'], 'faixa_nome': faixa.get('nome') or faixa['id'],
            'sabores': escolhidos,
            'premium': premium,
            'premium_limite': premium_limite,
            'preco_unitario': preco,
            'saladas': saladas,
            'saladas_pagas': pagas,
            'bonus': bonus,
            'entregas': int(tamanho.get('entregas') or 0),
            'dias': int(tamanho.get('dias') or 30),
            'valor': valor,
        }

    @staticmethod
    def _preco_da_escada(faixa, tamanho, produtos, sabores):
        """02/12: preço da salada pelo TAMANHO (cai no combo maior) + acréscimo
        do sabor mais caro escolhido. Quantos sabores, tanto faz."""
        base = (faixa.get('precos_por_tamanho') or {}).get(tamanho['id'])
        if base is None:
            raise ValueError('Plano indisponível.')
        if faixa.get('todos'):
            return produtos, Decimal(str(base))
        escolhidos = list(dict.fromkeys(str(s) for s in (sabores or [])))
        if any(s not in produtos for s in escolhidos):
            raise ValueError('Um dos sabores escolhidos não faz parte desta faixa.')
        limite = int(faixa.get('max_sabores') or 3)
        if not escolhidos or len(escolhidos) > limite:
            raise ValueError(f'Escolha de 1 a {limite} sabores.')
        valores = PlanoDeSaladas._acrescimos(faixa, escolhidos)
        if faixa.get('preco_pela_media'):
            # Gradual (dono, 02/12): Queridinha + Filé ≠ Queridinha + Almôndega.
            extra = _dinheiro(sum(valores) / len(valores))
        else:
            extra = max(valores)
        return escolhidos, Decimal(str(base)) + extra

    @staticmethod
    def _acrescimos(faixa, escolhidos):
        acrescimos = faixa.get('acrescimos') or {}
        return [Decimal(str(acrescimos.get(s) or 0)) for s in escolhidos]

    @staticmethod
    def _cota_da_mistura(faixa, escolhidos):
        """(sabores acima da média, quantos são) — só no preço pela média e
        com mistura de preços diferentes; senão None (sem cota)."""
        if not faixa.get('preco_pela_media') or faixa.get('todos') or len(escolhidos) < 2:
            return None
        valores = PlanoDeSaladas._acrescimos(faixa, escolhidos)
        media = sum(valores) / len(valores)
        acima = [s for s, v in zip(escolhidos, valores) if v > media]
        return (acima, len(acima)) if acima else None

    @staticmethod
    def _preco_por_sabores(faixa, produtos, sabores):
        """Tabela antiga (até 02/12): preço pelo número de sabores."""
        precos = faixa.get('precos') or {}
        if 'todos' in precos:
            return produtos, precos['todos']
        escolhidos = list(dict.fromkeys(str(s) for s in (sabores or [])))
        if any(s not in produtos for s in escolhidos):
            raise ValueError('Um dos sabores escolhidos não faz parte desta faixa.')
        preco = precos.get(str(len(escolhidos)))
        if not escolhidos or preco is None:
            validos = sorted(int(k) for k in precos if str(k).isdigit())
            raise ValueError(
                f'Escolha {" ou ".join(str(v) for v in validos)} sabor(es) para esta faixa.'
            )
        return escolhidos, preco

    # ── compra ──────────────────────────────────────────────────────────

    @staticmethod
    def reservar(store, phone: str, tamanho_id: str, faixa_id: str, sabores,
                 payer_name: str = '', previa: bool = False,
                 forma_pagamento: str = 'pix', bandeira: str = '', utm=None) -> dict:
        """Cria o plano PENDENTE e a referência da cobrança. Sem crédito ainda."""
        from apps.core.utils import normalize_phone_number
        from apps.stores.models import StoreSaladPlan

        telefone = normalize_phone_number(phone or '')
        if not telefone:
            raise ValueError('Informe um celular válido: é nele que o plano fica.')
        cotacao = PlanoDeSaladas.cotar(store, tamanho_id, faixa_id, sabores, previa=previa)
        referencia = f'{PREFIXO}{uuid.uuid4().hex[:16]}'
        plano = StoreSaladPlan.objects.create(
            store=store, phone=telefone,
            tamanho=cotacao['tamanho'], tamanho_nome=cotacao['tamanho_nome'],
            faixa=cotacao['faixa'], faixa_nome=cotacao['faixa_nome'],
            sabores=cotacao['sabores'], premium=cotacao['premium'],
            preco_unitario=cotacao['preco_unitario'], valor=cotacao['valor'],
            saladas=cotacao['saladas'], entregas=cotacao['entregas'],
            dias=cotacao['dias'], premium_restantes=cotacao['premium_limite'],
            source_ref=referencia, payer_name=(payer_name or '')[:120],
            forma_pagamento=forma_pagamento, bandeira=(bandeira or '')[:40],
            utm=limpar_utm(utm),
        )
        return {**cotacao, 'referencia': referencia, 'plano_id': str(plano.id)}

    @staticmethod
    def comprar(store, phone: str, tamanho_id: str, faixa_id: str, sabores,
                payer_name: str = '', payer_email: str = '', previa: bool = False,
                pagamento: str = 'pix', bandeira: str = '', payment=None, utm=None) -> dict:
        from apps.stores.services.checkout_service import CheckoutService

        if pagamento in ('cartao', 'vale'):
            return PlanoDeSaladas._comprar_online(
                store, phone, tamanho_id, faixa_id, sabores, payer_name, pagamento,
                payment if isinstance(payment, dict) else {}, previa, utm=utm,
            )
        if pagamento == 'maquininha':
            return PlanoDeSaladas._comprar_na_maquininha(
                store, phone, tamanho_id, faixa_id, sabores, payer_name, bandeira, previa,
                utm=utm,
            )
        if pagamento not in ('', 'pix'):
            raise ValueError('Forma de pagamento indisponível para o plano.')

        reserva = PlanoDeSaladas.reservar(
            store, phone, tamanho_id, faixa_id, sabores, payer_name=payer_name, previa=previa,
            utm=utm,
        )
        payload = {'external_reference': reserva['referencia'],
                   'payer_name': payer_name or 'Cliente'}
        if payer_email:
            payload['payer_email'] = payer_email
        resultado = CheckoutService.create_payment(
            order=None, payment_method='pix', payment_data=payload,
            amount=reserva['valor'], store=store,
            description=(
                f'Plano {reserva["tamanho_nome"]} {reserva["faixa_nome"]} · {store.name}'
            ),
        )
        resultado['plano'] = PlanoDeSaladas._resumo_da_cotacao(reserva)
        return resultado

    @staticmethod
    def _bandeira_aceita(store, bandeira, previa=False):
        """('cartao' | nome canônico do vale) ou ValueError."""
        m = PlanoDeSaladas.config(store, previa=previa)['maquininha']
        if not m:
            raise ValueError('Esta loja não leva a maquininha para o plano.')
        pedida = (bandeira or '').strip()
        if pedida.lower() == 'cartao' and m['cartao']:
            return 'cartao'
        for vale in m['vales']:
            if vale.lower() == pedida.lower():
                return vale
        raise ValueError('Escolha o cartão ou um dos vales aceitos.')

    @staticmethod
    def _comprar_na_maquininha(store, phone, tamanho_id, faixa_id, sabores,
                               payer_name, bandeira, previa, utm=None) -> dict:
        """Plano PENDENTE + venda pendente: a loja leva a máquina e confirma.

        A venda nasce agora porque é por ela que a loja é avisada ("Plano
        vendido · levar a maquininha") e é ela que vira paga — o signal de
        pedido pago ativa o plano.
        """
        from apps.stores.models import StoreOrder, StoreOrderItem, StoreSaladPlan

        canonica = PlanoDeSaladas._bandeira_aceita(store, bandeira, previa=previa)
        with transaction.atomic():
            reserva = PlanoDeSaladas.reservar(
                store, phone, tamanho_id, faixa_id, sabores, payer_name=payer_name,
                previa=previa, forma_pagamento='maquininha', bandeira=canonica, utm=utm,
            )
            PlanoDeSaladas._venda_pendente(
                StoreSaladPlan.objects.get(id=reserva['plano_id']),
                'card_on_delivery' if canonica == 'cartao' else 'voucher_on_delivery',
                {'maquininha': True, 'bandeira': canonica},
            )
        return {'maquininha': True, 'bandeira': canonica,
                'plano': PlanoDeSaladas._resumo_da_cotacao(reserva)}

    @staticmethod
    def _venda_pendente(plano, metodo, extra=None, acrescimo=Decimal('0.00')):
        """A venda do plano, ainda por pagar. É ela que o checkout cobra
        (cartão/vale exigem pedido) e é ela virar paga que ativa o plano."""
        from apps.stores.models import StoreOrder, StoreOrderItem

        valor = plano.valor
        order = StoreOrder.objects.create(
            store=plano.store, subtotal=valor, voucher_fee=acrescimo, total=valor + acrescimo,
            status=StoreOrder.OrderStatus.PENDING,
            payment_status=StoreOrder.PaymentStatus.PENDING,
            payment_method=metodo,
            customer_name=plano.payer_name or 'Cliente', customer_phone=plano.phone,
            delivery_method=StoreOrder.DeliveryMethod.DIGITAL,
            source='plano',
            metadata={'origem': 'plano_de_saladas', 'plano_id': str(plano.id),
                      'pago_pela_venda': True,
                      **({'utm': plano.utm} if plano.utm else {}), **(extra or {})},
        )
        StoreOrderItem.objects.create(
            order=order, product=None, product_name=PlanoDeSaladas._nome_da_venda(plano),
            unit_price=valor, quantity=1, subtotal=valor,
        )
        return order

    @staticmethod
    def _comprar_online(store, phone, tamanho_id, faixa_id, sabores, payer_name,
                        pagamento, payment, previa, utm=None) -> dict:
        """Cartão (Mercado Pago) ou vale (Pagar.me/Cielo) pelo MESMO caminho do checkout.

        Vale leva o acréscimo que a loja cobra no vale do cardápio. Recusado:
        plano e venda cancelados na hora — nada fica pendurado em Pendentes.
        """
        from apps.stores.models import StoreOrder, StoreSaladPlan
        from apps.stores.services.acrescimo_do_vale import acrescimo_do_vale
        from apps.stores.services.checkout_service import CheckoutService

        metodo = 'credit_card' if pagamento == 'cartao' else 'voucher'
        bandeira = str(payment.get('brand') or payment.get('payment_method_id') or '')[:40]
        with transaction.atomic():
            reserva = PlanoDeSaladas.reservar(
                store, phone, tamanho_id, faixa_id, sabores, payer_name=payer_name,
                previa=previa, forma_pagamento=pagamento, bandeira=bandeira, utm=utm,
            )
            plano = StoreSaladPlan.objects.get(id=reserva['plano_id'])
            order = PlanoDeSaladas._venda_pendente(
                plano, metodo, {'bandeira': bandeira},
                acrescimo=acrescimo_do_vale(store, plano.valor, metodo),
            )

        resultado = CheckoutService.create_payment(
            order=order, payment_method=metodo, payment_data=payment,
            amount=order.total, store=store,
            description=f'Plano {plano.tamanho_nome} {plano.faixa_nome} · {store.name}',
        ) or {}
        order.refresh_from_db()
        plano.refresh_from_db()
        aprovado = order.payment_status == StoreOrder.PaymentStatus.PAID
        if not aprovado and not resultado.get('success'):
            with transaction.atomic():
                StoreSaladPlan.objects.filter(
                    id=plano.id, status=StoreSaladPlan.Status.PENDENTE,
                ).update(status=StoreSaladPlan.Status.CANCELADO)
                order.status = StoreOrder.OrderStatus.CANCELLED
                order.save(update_fields=['status', 'updated_at'])
        return {
            'pagamento': pagamento,
            'aprovado': aprovado,
            'status': 'approved' if aprovado else (resultado.get('status') or 'rejected'),
            'erro': '' if aprovado or resultado.get('success')
                    else (resultado.get('error') or 'Pagamento não aprovado.'),
            'total': str(order.total),
            'plano': PlanoDeSaladas._resumo_da_cotacao(reserva),
        }

    @staticmethod
    def _nome_da_venda(plano) -> str:
        return (f'Plano {plano.tamanho_nome} {plano.faixa_nome} · '
                f'{plano.saladas} saladas + {plano.entregas} entregas')

    @staticmethod
    def _resumo_da_cotacao(c) -> dict:
        return {
            'tamanho': c['tamanho'], 'tamanho_nome': c['tamanho_nome'],
            'faixa': c['faixa'], 'faixa_nome': c['faixa_nome'],
            'sabores': c['sabores'], 'saladas': c['saladas'],
            'entregas': c['entregas'], 'dias': c['dias'], 'bonus': c.get('bonus', 0),
            'preco_unitario': str(c['preco_unitario']), 'valor': str(c['valor']),
        }

    # ── pagamento ───────────────────────────────────────────────────────

    @staticmethod
    def aplicar_pagamento(store_payment):
        """Pix do plano pago: ativa as saladas, concede as entregas e vira venda.

        Idempotente: só ativa plano PENDENTE, travado por select_for_update.
        """
        from apps.stores.models import StoreSaladPlan

        with transaction.atomic():
            plano = (
                StoreSaladPlan.objects.select_for_update()
                .filter(store=store_payment.store, source_ref=store_payment.external_reference)
                .first()
            )
            if plano is None:
                logger.warning('plano: cobrança %s sem plano reservado (%s)',
                               store_payment.id, store_payment.external_reference)
                return store_payment.order
            if plano.status != StoreSaladPlan.Status.PENDENTE:
                return store_payment.order
            PlanoDeSaladas._ativar(plano, store_payment.paid_at)

        return PlanoDeSaladas._venda(store_payment, plano)

    @staticmethod
    def _ativar(plano, pago_em=None):
        """PENDENTE → ATIVO: saladas, validade e entregas. Chamar com o plano travado."""
        from apps.stores.models import StoreDeliveryCoupon, StoreSaladPlan

        agora = timezone.now()
        plano.status = StoreSaladPlan.Status.ATIVO
        plano.paid_at = pago_em or agora
        plano.expires_at = agora + timedelta(days=plano.dias or 30)
        plano.restantes = plano.saladas
        plano.save(update_fields=['status', 'paid_at', 'expires_at', 'restantes'])

        if plano.entregas > 0:
            try:
                with transaction.atomic():
                    StoreDeliveryCoupon.objects.create(
                        store=plano.store, phone=plano.phone,
                        remaining=plano.entregas, granted=plano.entregas,
                        expires_at=plano.expires_at, source_ref=plano.source_ref,
                    )
            except IntegrityError:
                pass

    @staticmethod
    def ativar_pela_venda(order) -> bool:
        """Venda do plano (maquininha) marcada como paga → ativa o plano. Idempotente.

        Chamado pelo signal de pedido pago: qualquer caminho que marque a venda
        como paga (painel, baixa manual) ativa uma vez só.
        """
        from apps.stores.models import StoreSaladPlan

        plano_id = (order.metadata or {}).get('plano_id')
        if getattr(order, 'source', '') != 'plano' or not plano_id:
            return False
        with transaction.atomic():
            plano = (StoreSaladPlan.objects.select_for_update()
                     .filter(id=plano_id, store_id=order.store_id).first())
            if plano is None or plano.status != StoreSaladPlan.Status.PENDENTE:
                return False
            PlanoDeSaladas._ativar(plano, order.paid_at)
        logger.info('plano: %s ativado pela venda %s (%s)', plano, order.order_number, plano.bandeira)
        meta = order.metadata or {}
        if not (meta.get('maquininha') or meta.get('lancado_no_painel')):
            # Online: o aviso "Plano vendido" esperou a aprovação. Sai agora.
            from apps.stores.models import StoreOrder
            from apps.stores.tasks import notify_new_order_push
            meta = {**(order.metadata or {}), 'aviso_liberado': True}
            StoreOrder.objects.filter(id=order.id).update(metadata=meta)
            order_id = str(order.id)
            transaction.on_commit(lambda: notify_new_order_push.delay(order_id))
        return True

    @staticmethod
    def _venda(store_payment, plano):
        """A venda do plano no relatório: o que ENTROU, uma vez."""
        from apps.stores.models import StoreOrder, StoreOrderItem
        from apps.stores.services.carteira_service import CarteiraService

        store_payment.refresh_from_db()
        if store_payment.order_id:
            return store_payment.order
        order = StoreOrder.objects.create(
            store=store_payment.store,
            total=store_payment.amount, subtotal=store_payment.amount,
            status=StoreOrder.OrderStatus.CONFIRMED,
            payment_status=StoreOrder.PaymentStatus.PAID,
            payment_method=store_payment.payment_method or 'pix',
            paid_at=store_payment.paid_at or timezone.now(),
            customer_name=store_payment.payer_name or plano.payer_name or 'Cliente',
            customer_phone=plano.phone,
            # Nada para a cozinha preparar agora: as saladas saem nos pedidos.
            delivery_method=StoreOrder.DeliveryMethod.DIGITAL,
            source='plano',
            metadata={
                'origem': 'plano_de_saladas',
                'plano_id': str(plano.id),
                'store_payment_id': str(store_payment.id),
            },
        )
        StoreOrderItem.objects.create(
            order=order, product=None,
            product_name=PlanoDeSaladas._nome_da_venda(plano),
            unit_price=store_payment.amount, quantity=1, subtotal=store_payment.amount,
        )
        store_payment.order = order
        store_payment.save(update_fields=['order', 'updated_at'])
        usuario = CarteiraService._cadastrar_cliente(
            store_payment.store, plano.phone, store_payment.payer_name or plano.payer_name,
        )
        if usuario is not None:
            order.customer = usuario
            order.save(update_fields=['customer'])
        logger.info('plano: %s ativado para %s — pedido %s', plano, plano.phone, order.order_number)
        return order

    # ── uso ─────────────────────────────────────────────────────────────

    @staticmethod
    def _ativos(store, phone, travar=False):
        from apps.stores.models import StoreSaladPlan
        from apps.stores.services.cashback_service import CashbackService

        variantes = CashbackService._telefones(phone)
        if not variantes:
            return []
        qs = StoreSaladPlan.objects.filter(
            store=store, phone__in=variantes, status=StoreSaladPlan.Status.ATIVO,
            restantes__gt=0, expires_at__gt=timezone.now(),
        ).order_by('expires_at', 'created_at')
        if travar:
            qs = qs.select_for_update()
        return list(qs)

    @staticmethod
    def creditos(store, phone: str) -> list:
        """Planos com saladas a usar — o que a tela do cliente mostra."""
        return [
            {
                'id': str(p.id), 'tamanho_nome': p.tamanho_nome, 'faixa_nome': p.faixa_nome,
                'sabores': list(p.sabores), 'restantes': p.restantes, 'saladas': p.saladas,
                'premium': list(p.premium), 'premium_restantes': p.premium_restantes,
                'preco_unitario': str(p.preco_unitario),
                'expira_em': p.expires_at.isoformat() if p.expires_at else None,
            }
            for p in PlanoDeSaladas._ativos(store, phone)
        ]

    @staticmethod
    def _unidades_do_carrinho(cart):
        """(produto_id, preço da salada) por UNIDADE, mais cara primeiro.

        O plano paga a salada, não os adicionais: vale o menor entre o preço do
        item no carrinho (com extras) e o preço do produto.
        """
        unidades = []
        for item in cart.items.select_related('product').all():
            if item.product_id is None:
                continue
            normal = Decimal(str(item.product.price))
            preco = min(Decimal(str(item.unit_price)), normal)
            # Promoção do dia = o preço de hoje abaixo do NORMAL. Salada barata
            # sem promoção não é promoção (ALL Inclusive a 43,90 paga a Queridinha).
            unidades.extend([(str(item.product_id), preco, preco < normal)] * int(item.quantity or 0))
        unidades.sort(key=lambda u: u[1], reverse=True)
        return unidades

    @staticmethod
    def alocar(planos, unidades):
        """Distribui as unidades pelos planos (o que vence antes primeiro).

        Devolve (valor, [(plano, quantidade, premium, valor)]). Não grava nada.
        """
        sobra = {p.id: [p.restantes, p.premium_restantes] for p in planos}
        por_plano = {}
        for produto_id, preco, *promo in unidades:
            em_promocao = bool(promo and promo[0])
            for p in planos:
                if produto_id not in p.sabores or sobra[p.id][0] <= 0:
                    continue
                # Promoção do dia mais barata que a salada do plano: cobra a
                # promoção e guarda o crédito (dono, 28/11) — gastar o crédito
                # ali faria o assinante pagar mais caro que quem não assinou.
                if em_promocao and preco < Decimal(str(p.preco_unitario or 0)):
                    continue
                e_premium = produto_id in (p.premium or [])
                if e_premium and sobra[p.id][1] <= 0:
                    continue
                sobra[p.id][0] -= 1
                if e_premium:
                    sobra[p.id][1] -= 1
                q, prem, v = por_plano.get(p.id, (0, 0, Decimal('0')))
                por_plano[p.id] = (q + 1, prem + (1 if e_premium else 0), v + preco)
                break
        alocacao = [(p, *por_plano[p.id]) for p in planos if p.id in por_plano]
        total = sum((a[3] for a in alocacao), Decimal('0'))
        return _dinheiro(total), alocacao

    @staticmethod
    def desconto_do_carrinho(store, phone: str, cart, verificado: bool):
        """Quanto o plano abate deste carrinho. Só telefone COMPROVADO: o perfil
        é editável e o plano é dinheiro pago adiantado."""
        if not verificado:
            return Decimal('0.00'), []
        planos = PlanoDeSaladas._ativos(store, phone)
        if not planos:
            return Decimal('0.00'), []
        return PlanoDeSaladas.alocar(planos, PlanoDeSaladas._unidades_do_carrinho(cart))

    @staticmethod
    def consumir(store, phone: str, order, cart) -> int:
        """Baixa as saladas do plano para este pedido. Recalcula travado (dois
        checkouts ao mesmo tempo não gastam o mesmo crédito) e é idempotente."""
        from apps.stores.models import StoreSaladPlanUse

        planos = PlanoDeSaladas._ativos(store, phone, travar=True)
        if not planos:
            return 0
        _, alocacao = PlanoDeSaladas.alocar(planos, PlanoDeSaladas._unidades_do_carrinho(cart))
        gastas = 0
        for plano, qtd, prem, valor in alocacao:
            try:
                with transaction.atomic():
                    StoreSaladPlanUse.objects.create(
                        plano=plano, order=order, quantidade=qtd, premium=prem, valor=valor,
                    )
            except IntegrityError:
                continue
            plano.restantes -= qtd
            plano.premium_restantes = max(0, plano.premium_restantes - prem)
            plano.save(update_fields=['restantes', 'premium_restantes'])
            gastas += qtd
        return gastas

    @staticmethod
    def devolver(order) -> int:
        """Pedido cancelado pela loja: as saladas voltam para o plano."""
        from apps.stores.models import StoreSaladPlanUse

        devolvidas = 0
        with transaction.atomic():
            usos = StoreSaladPlanUse.objects.select_for_update().select_related('plano').filter(
                order=order, devolvido=False,
            )
            for uso in usos:
                plano = uso.plano
                plano.restantes += uso.quantidade
                plano.premium_restantes += uso.premium
                plano.save(update_fields=['restantes', 'premium_restantes'])
                uso.devolvido = True
                uso.save(update_fields=['devolvido'])
                devolvidas += uso.quantidade
        return devolvidas
