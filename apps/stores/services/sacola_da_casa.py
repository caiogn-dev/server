"""Sacola da casa: marcas da mesma sede vendendo numa sacola só (dono, 03/12).

Agrião, Pastita e Ivoneth Congelados dividem cozinha e motoboy. O cliente monta
uma sacola com produtos das três e paga UMA vez; cada marca recebe o SEU pedido
(painel, comanda e relatório continuam por marca) e o frete entra uma vez só.
O dinheiro cai na conta da loja que recebe (`casa_recebe`, hoje o Agrião).

Configuração no metadata de cada loja da casa:
- `grupo_de_marcas`: mesma chave do "Conheça nossas outras marcas";
- `sacola_da_casa: true`: liga a loja na sacola (a Cê é do grupo, mas recebe em
  conta própria — fica sem a chave e, portanto, fora);
- `casa_recebe`: slug da loja cuja conta do Mercado Pago recebe o pagamento.

A trava é a mesma de `outras_marcas`: mesmo DONO. A chave do grupo sozinha não
pode puxar loja de outra pessoa para dentro da cobrança.

Cada pedido nasce pelo `CheckoutService.create_order` de sempre — nenhuma regra
de preço, estoque ou endereço é copiada aqui.
"""
import logging
import uuid
from decimal import Decimal

from django.db import transaction

from apps.stores.models import Store, StoreOrder

logger = logging.getLogger(__name__)

PREFIXO = 'casa:'
CARTAO = {'credit_card', 'debit_card', 'card'}


class SacolaInvalida(ValueError):
    """Pedido da casa recusado — a mensagem vai para o cliente."""


def e_da_casa(external_reference) -> bool:
    return str(external_reference or '').startswith(PREFIXO)


def _dinheiro(valor) -> Decimal:
    return Decimal(str(valor or 0)).quantize(Decimal('0.01'))


class SacolaDaCasa:

    @staticmethod
    def lojas(loja) -> list:
        """As lojas da casa desta loja (ela inclusa), ou [] se ela não está numa."""
        meta = loja.metadata or {}
        grupo = meta.get('grupo_de_marcas')
        if not grupo or not meta.get('sacola_da_casa') or not loja.owner_id:
            return []
        return list(
            Store.objects
            .filter(owner_id=loja.owner_id, status='active',
                    metadata__grupo_de_marcas=grupo, metadata__sacola_da_casa=True)
            .order_by('name')
        )

    @staticmethod
    def loja_que_recebe(lojas):
        slug = str((lojas[0].metadata or {}).get('casa_recebe') or '') if lojas else ''
        return next((s for s in lojas if s.slug == slug), None)

    @staticmethod
    def _sacolas(lojas, partes, usuario=None):
        """[(loja, carrinho)] das partes; recusa loja de fora e sacola vazia.

        Logada, a sacola de cada marca é a da CONTA (a do navegador entra nela),
        igual ao checkout de uma marca só."""
        from apps.stores.services.cart_service import cart_service

        por_slug = {s.slug: s for s in lojas}
        escolhidas = []
        for parte in partes or []:
            loja = por_slug.get(str((parte or {}).get('loja') or ''))
            if loja is None:
                raise SacolaInvalida('Um dos produtos é de uma loja que não está nesta sacola.')
            chave = str(parte.get('sacola') or '').strip()
            logada = usuario if usuario is not None and usuario.is_authenticated else None
            cart = cart_service.get_or_create_cart(loja, logada, chave) if (chave or logada) else None
            if cart is None or (not cart.items.exists() and not cart.combo_items.exists()):
                raise SacolaInvalida(f'A sacola de {loja.name} está vazia.')
            escolhidas.append((loja, cart))
        if len({s.slug for s, _ in escolhidas}) != len(escolhidas) or not escolhidas:
            raise SacolaInvalida('Sacola inválida.')
        return escolhidas

    @staticmethod
    def _frete(loja, delivery_data):
        """Frete da sede, uma vez só, pela loja onde o cliente fechou — a mesma
        cotação que a tela dele mostrou. Retirada = None (o checkout zera sozinho)."""
        from apps.stores.services.checkout_service import CheckoutService

        if (delivery_data or {}).get('method') != 'delivery':
            return None
        info = CheckoutService.calculate_delivery_fee_for_payload(loja, dict(delivery_data))
        fee = (info or {}).get('fee')
        if fee is None:
            raise SacolaInvalida((info or {}).get('message') or 'Não entregamos neste endereço.')
        return _dinheiro(fee)

    @staticmethod
    def formas(recebe) -> dict:
        """O que a sacola aceita: PIX e cartão online da loja que recebe."""
        if recebe is None:
            return {'formas': [], 'mp_public_key': ''}
        from apps.stores.api.views.storefront_views import build_store_payment_config

        config = build_store_payment_config(recebe)
        formas = [f for f in ('pix', 'credit_card') if f in config['enabled_methods']]
        return {
            'formas': formas,
            'mp_public_key': config['mercado_pago']['public_key'] if 'credit_card' in formas else '',
        }

    @staticmethod
    def fechar(loja, partes, customer_data, delivery_data, notes='', telefone_verificado=False,
               payment_method='pix', payment=None, usuario=None) -> dict:
        """Cria um pedido por marca + UMA cobrança (PIX ou cartão) na loja que recebe."""
        from apps.stores.services.checkout_service import CheckoutService

        lojas = SacolaDaCasa.lojas(loja)
        recebe = SacolaDaCasa.loja_que_recebe(lojas)
        if recebe is None:
            raise SacolaInvalida('Esta loja não vende pela sacola da casa.')
        metodo = 'credit_card' if payment_method in CARTAO else 'pix'
        if metodo not in SacolaDaCasa.formas(recebe)['formas']:
            raise SacolaInvalida('Forma de pagamento indisponível nesta sacola.')
        sacolas = SacolaDaCasa._sacolas(lojas, partes, usuario)
        frete = SacolaDaCasa._frete(loja, delivery_data)  # HTTP fora da transação

        casa_id = uuid.uuid4().hex[:16]
        with transaction.atomic():
            pedidos = []
            for i, (s, cart) in enumerate(sacolas):
                pedido = CheckoutService.create_order(
                    cart=cart, customer_data=customer_data, delivery_data=delivery_data,
                    notes=notes, telefone_verificado=telefone_verificado,
                    trusted_delivery_fee=None if frete is None else (frete if i == 0 else Decimal('0')),
                    payment_method=metodo,
                )
                pedidos.append(pedido)
            numeros = [p.order_number for p in pedidos]
            for p in pedidos:
                p.metadata = {**(p.metadata or {}), 'casa': {
                    'id': casa_id, 'pedidos': numeros, 'recebe': recebe.slug,
                }}
                # No checkout normal quem grava a forma é a cobrança do pedido;
                # aqui a cobrança é da casa. Sem isto o pedido ficava sem forma
                # no painel e o PIX vencido nunca era cancelado.
                p.payment_method = metodo
                p.save(update_fields=['metadata', 'payment_method', 'updated_at'])

            # A cobrança fica DENTRO da transação: PIX que não sai ou cartão
            # recusado desfaz os pedidos — sem isso a cozinha veria pedidos que
            # ninguém pagou.
            total = _dinheiro(sum((p.total for p in pedidos), Decimal('0')))
            if metodo == 'credit_card':
                cobranca = SacolaDaCasa._cobrar_cartao(
                    recebe, pedidos, total, casa_id, payment or {}, customer_data or {})
                return {
                    **cobranca, 'casa_id': casa_id, 'total': total,
                    'pedidos': SacolaDaCasa._resumo(pedidos),
                }
            payload = {'external_reference': f'{PREFIXO}{casa_id}',
                       'payer_name': (customer_data or {}).get('name') or 'Cliente'}
            if (customer_data or {}).get('email'):
                payload['payer_email'] = customer_data['email']
            cobranca = CheckoutService.create_payment(
                order=None, payment_method='pix', payment_data=payload, amount=total, store=recebe,
                description=' + '.join(f'{p.store.name} #{p.order_number}' for p in pedidos),
            )
            if not (cobranca or {}).get('pix_code') and not (cobranca or {}).get('pix_qr_code'):
                raise SacolaInvalida('Não conseguimos gerar o PIX agora. Tente de novo em instantes.')
            # O PIX fica em cada pedido da casa (metadata, não em `pix_code`:
            # ali o bot e o lembrete tratariam cada marca como cobrança própria).
            # É o que a tela de pagamento relê pelo token se o navegador perder tudo.
            for p in pedidos:
                p.metadata['casa'].update({
                    'total': str(total),
                    'pix_code': (cobranca or {}).get('pix_code') or '',
                    'pix_qr_code': (cobranca or {}).get('pix_qr_code') or '',
                })
                p.save(update_fields=['metadata', 'updated_at'])
        return {
            **(cobranca or {}),
            'casa_id': casa_id,
            'total': total,
            'pedidos': SacolaDaCasa._resumo(pedidos),
        }

    @staticmethod
    def _resumo(pedidos):
        return [
            {'loja': p.store.slug, 'nome': p.store.name, 'numero': p.order_number,
             'total': _dinheiro(p.total), 'access_token': p.access_token}
            for p in pedidos
        ]

    @staticmethod
    def _cobrar_cartao(recebe, pedidos, total, casa_id, payment, cliente) -> dict:
        """Um cartão paga a casa inteira, na conta da loja que recebe.

        Mesmo Mercado Pago do checkout (Orders API; /v1/payments quando a loja
        paga comissão). Recusado → SacolaInvalida, e a transação de quem chama
        desfaz os pedidos.
        """
        from apps.stores.models import StorePayment
        from apps.stores.services import mp_orders
        from apps.stores.services.checkout_service import CheckoutService

        token = payment.get('token')
        bandeira = payment.get('payment_method_id')
        if not token or not bandeira:
            raise SacolaInvalida('Os dados do cartão não chegaram. Digite o cartão de novo.')
        credenciais = CheckoutService.get_payment_credentials(recebe)
        if not credenciais:
            raise SacolaInvalida('Cartão indisponível agora. Pague com PIX.')
        try:
            parcelas = max(1, int(payment.get('installments') or 1))
        except (TypeError, ValueError):
            parcelas = 1
        pagador = payment.get('payer') if isinstance(payment.get('payer'), dict) else {}
        email = pagador.get('email') or cliente.get('email') or 'cliente@noreply.com'
        nome, sobrenome = mp_orders.split_name(cliente.get('name') or 'Cliente')
        doc_tipo = pagador.get('identification_type') or pagador.get('identificationType')
        doc_num = pagador.get('identification_number') or pagador.get('identificationNumber')
        identificacao = {'type': doc_tipo, 'number': str(doc_num)} if doc_tipo and doc_num else None
        referencia = f'{PREFIXO}{casa_id}'
        descricao = (' + '.join(f'{p.store.name} #{p.order_number}' for p in pedidos))[:256]
        aparelho = payment.get('device_id') or payment.get('deviceId')

        # Rede ANTES de cobrar: se o MP aprovar e esta transação cair depois
        # (rede na resposta, erro ao gravar, commit), não sobra pedido nem
        # cobrança no banco — só o dinheiro da cliente. A conferência roda fora
        # da transação (Celery) e estorna. Sem a rede, não se cobra.
        from apps.stores.tasks import CONFERENCIA_DA_CASA_EM, conferir_cobranca_da_casa
        try:
            conferir_cobranca_da_casa.apply_async(
                args=[str(recebe.id), casa_id], countdown=CONFERENCIA_DA_CASA_EM)
        except Exception:
            logger.exception('casa %s: não deu para agendar a conferência do cartão', casa_id)
            raise SacolaInvalida('Cartão indisponível agora. Pague com PIX.')

        if mp_orders.cobra_comissao(recebe):
            corpo = {
                'transaction_amount': float(total), 'description': descricao,
                'external_reference': referencia, 'token': token,
                'payment_method_id': bandeira, 'installments': parcelas,
                'statement_descriptor': mp_orders.statement_descriptor(recebe),
                'payer': {'email': email, 'first_name': nome, 'last_name': sobrenome,
                          **({'identification': identificacao} if identificacao else {})},
            }
            taxa = mp_orders.comissao_da_plataforma(recebe, total)
            if taxa:
                corpo['application_fee'] = float(taxa)
            status_code, resposta = mp_orders.create_payment(
                credenciais['access_token'], corpo, device_id=aparelho)
            ok, estado, pay_id, detalhe = mp_orders.interpret_payment(status_code, resposta)
        else:
            corpo = {
                'type': 'online', 'processing_mode': 'automatic',
                'total_amount': str(total), 'external_reference': referencia,
                'description': descricao,
                'payer': {'email': email, 'first_name': nome, 'last_name': sobrenome,
                          **({'identification': identificacao} if identificacao else {})},
                'transactions': {'payments': [{
                    'amount': str(total),
                    'payment_method': {
                        'id': bandeira,
                        'type': mp_orders.tipo_do_cartao('credit_card', payment),
                        'token': token, 'installments': parcelas,
                        'statement_descriptor': mp_orders.statement_descriptor(recebe),
                    },
                }]},
            }
            status_code, resposta = mp_orders.create_order(
                credenciais['access_token'], corpo, device_id=aparelho)
            ok, estado, pay_id, detalhe = mp_orders.interpret(status_code, resposta)

        if not ok:
            raise SacolaInvalida(mp_orders.mensagem_de_recusa(detalhe))

        aprovado = estado == 'approved'
        cobranca = StorePayment.objects.create(
            order=None, store=recebe, amount=total,
            payment_method=StorePayment.PaymentMethod.CREDIT_CARD,
            status=(StorePayment.PaymentStatus.COMPLETED if aprovado
                    else StorePayment.PaymentStatus.PENDING),
            external_id=str(pay_id or (resposta or {}).get('id') or ''),
            external_reference=referencia, payer_email=email,
            payer_name=cliente.get('name') or 'Cliente',
        )
        if aprovado:
            for p in pedidos:
                CheckoutService._apply_order_webhook_status(p, 'approved')
        return {
            'success': True, 'payment_method': 'credit_card',
            'status': 'approved' if aprovado else 'pending',
            'payment_db_id': str(cobranca.id),
        }

    @staticmethod
    def situacao(casa_id, token) -> dict | None:
        """A cobrança da casa vista por quem tem o token de UM dos pedidos."""
        dono = StoreOrder.objects.filter(access_token=token, metadata__casa__id=casa_id).first() if token else None
        if dono is None:
            return None
        pedidos = list(
            StoreOrder.objects.select_related('store')
            .filter(metadata__casa__id=casa_id, store__owner_id=dono.store.owner_id)
            .order_by('created_at')
        )
        casa = dono.metadata.get('casa') or {}
        return {
            'casa_id': casa_id,
            'total': casa.get('total') or str(_dinheiro(sum((p.total for p in pedidos), Decimal('0')))),
            'pix_code': casa.get('pix_code') or '',
            'pix_qr_code': casa.get('pix_qr_code') or '',
            'pago': bool(pedidos) and all(p.payment_status == StoreOrder.PaymentStatus.PAID for p in pedidos),
            'pedidos': [
                {'loja': p.store.slug, 'nome': p.store.name, 'numero': p.order_number,
                 'total': str(_dinheiro(p.total)), 'status': p.status,
                 'payment_status': p.payment_status}
                for p in pedidos
            ],
        }

    @staticmethod
    def aplicar_pagamento(store_payment):
        """PIX da casa pago → todos os pedidos da casa pagos (uma vez só: a
        cobrança já COMPLETED nem chega aqui)."""
        from apps.stores.services.checkout_service import CheckoutService

        casa_id = str(store_payment.external_reference)[len(PREFIXO):]
        pedidos = list(
            StoreOrder.objects.select_for_update()
            .filter(metadata__casa__id=casa_id, store__owner_id=store_payment.store.owner_id)
        )
        for p in pedidos:
            CheckoutService._apply_order_webhook_status(p, 'approved')
        # As comandas ficaram esperando o PIX (print_service): saem agora.
        from apps.stores.services.print_service import enqueue_order_print_job
        for p in pedidos:
            transaction.on_commit(
                lambda pk=p.pk: enqueue_order_print_job(StoreOrder.objects.get(pk=pk))
            )
        return pedidos[0] if pedidos else None
