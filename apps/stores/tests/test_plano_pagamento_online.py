"""Plano de saladas pago com CARTÃO (Mercado Pago) ou VALE (Pagar.me/Cielo) online.

Dono 30/11: "não faz sentido só Pix — é o mesmo checkout, cartão e vale com
bandeirinha". A cobrança de cartão/vale do checkout exige um pedido; o plano
agora nasce com a venda pendente e é ELA que o checkout cobra. Aprovou → venda
paga → signal ativa o plano. Recusou → plano e venda cancelados, nada creditado.
"""
from decimal import Decimal
from unittest import mock

import pytest
from rest_framework.test import APIClient

from apps.stores.models import StoreDeliveryCoupon, StoreOrder, StoreSaladPlan
from apps.stores.services.plano_de_saladas import PlanoDeSaladas
from apps.stores.tests.test_plano_de_saladas import TELEFONE, loja, saladas  # noqa: F401

CRIAR = 'apps.stores.services.checkout_service.CheckoutService.create_payment'


def _aprovar(order=None, payment_method=None, payment_data=None, amount=None, store=None, **_):
    order.payment_status = StoreOrder.PaymentStatus.PAID
    order.status = StoreOrder.OrderStatus.CONFIRMED
    order.save()
    return {'success': True, 'status': 'approved', 'payment_id': 'x'}


def _recusar(order=None, **_):
    return {'success': False, 'error': 'Cartão recusado pela operadora.'}


def _assinar(loja, pagamento, saladas, payment=None):  # noqa: F811
    return PlanoDeSaladas.comprar(
        loja, TELEFONE, 'mensal', 'classico', [str(saladas['queridinha'].id)],
        payer_name='Yuri', pagamento=pagamento, payment=payment or {'token': 't'},
    )


def _plano(loja):  # noqa: F811
    return StoreSaladPlan.objects.get(store=loja, phone=TELEFONE)


def _venda(plano):
    return StoreOrder.objects.get(source='plano', metadata__plano_id=str(plano.id))


@pytest.mark.django_db
class TestCartao:
    def test_aprovado_ativa_o_plano_na_hora(self, loja, saladas):  # noqa: F811
        with mock.patch(CRIAR, side_effect=_aprovar) as cobrar:
            r = _assinar(loja, 'cartao', saladas, {'token': 'tok', 'payment_method_id': 'visa'})
        kw = cobrar.call_args.kwargs
        assert kw['payment_method'] == 'credit_card'
        assert kw['payment_data']['token'] == 'tok'
        assert kw['order'].total == Decimal('508.50')
        assert r['aprovado'] is True
        plano = _plano(loja)
        assert plano.status == StoreSaladPlan.Status.ATIVO and plano.restantes == 15
        assert plano.forma_pagamento == 'cartao'
        assert StoreDeliveryCoupon.objects.get(source_ref=plano.source_ref).remaining == 10

    def test_recusado_cancela_e_nao_credita(self, loja, saladas):  # noqa: F811
        with mock.patch(CRIAR, side_effect=_recusar):
            r = _assinar(loja, 'cartao', saladas)
        assert r['aprovado'] is False and 'recusado' in r['erro']
        plano = _plano(loja)
        assert plano.status == StoreSaladPlan.Status.CANCELADO
        assert _venda(plano).status == StoreOrder.OrderStatus.CANCELLED
        assert not StoreDeliveryCoupon.objects.filter(source_ref=plano.source_ref).exists()

    def test_em_analise_fica_pendente_e_ativa_quando_o_webhook_pagar(self, loja, saladas):  # noqa: F811
        with mock.patch(CRIAR, return_value={'success': True, 'status': 'pending'}):
            r = _assinar(loja, 'cartao', saladas)
        assert r['aprovado'] is False and r['status'] == 'pending'
        plano = _plano(loja)
        assert plano.status == StoreSaladPlan.Status.PENDENTE
        venda = _venda(plano)
        venda.payment_status = StoreOrder.PaymentStatus.PAID
        venda.save()
        plano.refresh_from_db()
        assert plano.status == StoreSaladPlan.Status.ATIVO

    def test_venda_do_plano_nao_gera_cashback(self, loja, saladas):  # noqa: F811
        from apps.stores.services.cashback_service import CashbackService
        with mock.patch(CRIAR, side_effect=_aprovar):
            _assinar(loja, 'cartao', saladas)
        venda = _venda(_plano(loja))
        with mock.patch.object(CashbackService, 'is_enabled', return_value=True), \
             mock.patch.object(CashbackService, '_creditar') as creditar:
            CashbackService.credit_purchase(venda)
        creditar.assert_not_called()


@pytest.mark.django_db
class TestVale:
    def test_vale_cobra_com_o_acrescimo_da_loja(self, loja, saladas):  # noqa: F811
        loja.metadata['voucher_fee_percent'] = '10.00'
        loja.save(update_fields=['metadata'])
        with mock.patch(CRIAR, side_effect=_aprovar) as cobrar:
            r = _assinar(loja, 'vale', saladas, {'card_token': 'v', 'brand': 'vr', 'holder_document': '1'})
        kw = cobrar.call_args.kwargs
        assert kw['payment_method'] == 'voucher'
        assert kw['order'].total == Decimal('559.35')  # 508,50 + 10%
        assert kw['amount'] == kw['order'].total
        assert r['aprovado'] is True
        assert _plano(loja).status == StoreSaladPlan.Status.ATIVO
        assert _plano(loja).bandeira == 'vr'


@pytest.mark.django_db
class TestApi:
    def test_api_cartao(self, loja, saladas):  # noqa: F811
        with mock.patch(CRIAR, side_effect=_aprovar):
            r = APIClient().post(
                f'/api/v1/stores/{loja.slug}/planos/comprar/',
                {'phone': TELEFONE, 'tamanho': 'mensal', 'faixa': 'classico', 'name': 'Yuri',
                 'sabores': [str(saladas['queridinha'].id)],
                 'pagamento': 'cartao', 'payment': {'token': 't', 'payment_method_id': 'visa'}},
                format='json',
            )
        assert r.status_code == 201, r.content
        assert r.json()['aprovado'] is True

    def test_api_recusado_responde_402_com_o_motivo(self, loja, saladas):  # noqa: F811
        with mock.patch(CRIAR, side_effect=_recusar):
            r = APIClient().post(
                f'/api/v1/stores/{loja.slug}/planos/comprar/',
                {'phone': TELEFONE, 'tamanho': 'mensal', 'faixa': 'classico',
                 'sabores': [str(saladas['queridinha'].id)], 'pagamento': 'cartao', 'payment': {'token': 't'}},
                format='json',
            )
        assert r.status_code == 402
        assert 'recusado' in r.json()['error']

    def test_forma_desconhecida_e_recusada(self, loja, saladas):  # noqa: F811
        with pytest.raises(ValueError):
            _assinar(loja, 'boleto', saladas)


@pytest.mark.django_db
class TestAviso:
    def test_aviso_so_sai_depois_de_aprovado(self, loja, saladas, django_capture_on_commit_callbacks):  # noqa: F811
        from apps.stores import tasks
        with mock.patch.object(tasks.notify_new_order_push, 'delay') as atrasar:
            with django_capture_on_commit_callbacks(execute=True):
                with mock.patch(CRIAR, side_effect=_aprovar):
                    _assinar(loja, 'cartao', saladas)
        venda_id = str(_venda(_plano(loja)).id)
        assert [c.args[0] for c in atrasar.call_args_list].count(venda_id) >= 1
        # a tarefa disparada na criação não manda nada enquanto não liberado:
        venda = _venda(_plano(loja))
        assert venda.metadata.get('aviso_liberado') is True

    def test_recusado_nao_avisa(self, loja, saladas):  # noqa: F811
        from apps.stores.tasks import notify_new_order_push
        with mock.patch(CRIAR, side_effect=_recusar):
            _assinar(loja, 'cartao', saladas)
        venda = _venda(_plano(loja))
        with mock.patch('apps.notifications.services.NotificationService') as servico:
            notify_new_order_push.run(str(venda.id))
        servico.assert_not_called()
