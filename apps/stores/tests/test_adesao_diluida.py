"""Adesão de R$ 500 diluída em 10× R$ 50 dentro da mensalidade.

Dono, 22/12/2026: "a adesão está muito cara, liquide ela na mensalidade… tipo:
1 mês + adesão = x, plano anual + adesão = x (desconto escancarado)" e depois
"vamos mudar a taxa de adesão para 500,00… nós monta a loja em 3 minutos".

Antes: R$ 1.200 cobrados de uma vez (preference avulsa no cartão; o PIX mensal
nem cobrava). Agora a adesão entra na mensalidade até completar 10 parcelas,
nos dois caminhos (PIX e cartão), e quem fecha o ano não paga adesão.

O contador `adesao_parcelas_pagas` mora na assinatura: trocar de plano ou de
caminho (cartão → PIX) não faz ninguém pagar a adesão duas vezes.
"""
from datetime import datetime, timezone as dtz
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings

from apps.stores import billing
from apps.stores.models import Store, StorePayment, StoreSubscription
from apps.stores.services import pix_billing_service, subscription_service


class CatalogoDaAdesaoTest(TestCase):
    def test_adesao_de_500_em_10_parcelas_de_50(self):
        assert billing.PARCELAS_DA_ADESAO == 10
        for chave in ('starter', 'pro', 'premium'):
            assert billing.get_plan(chave)['setup_fee'] == Decimal('500.00'), chave
            assert billing.parcela_da_adesao(chave) == Decimal('50.00'), chave
        assert billing.parcela_da_adesao('free') == Decimal('0.00')

    def test_vitrine_traz_a_conta_pronta(self):
        """1 mês + adesão e anual + adesão, com o desconto — números do servidor."""
        pro = next(p for p in billing.public_catalog() if p['key'] == 'pro')
        assert pro['parcela_da_adesao'] == 50.0
        assert pro['parcelas_da_adesao'] == 10
        assert pro['primeiro_mes_com_adesao'] == 299.0
        assert pro['adesao_no_mensal'] == 500.0
        assert pro['adesao_no_anual'] == 0.0
        assert pro['annual_price'] == 2490.0
        # Sem compromisso: 12 × 249 + 500 = 3.488. Anual: 2.490.
        assert pro['economia_no_anual'] == 998.0
        free = next(p for p in billing.public_catalog() if p['key'] == 'free')
        assert 'primeiro_mes_com_adesao' not in free

    @override_settings(BILLING_SETUP_FEE_ENABLED=True)
    def test_parcela_da_fatura(self):
        assert billing.parcela_da_adesao_na_fatura('pro', 'monthly', 0) == (Decimal('50.00'), 1)
        assert billing.parcela_da_adesao_na_fatura('pro', 'monthly', 9) == (Decimal('50.00'), 10)
        assert billing.parcela_da_adesao_na_fatura('pro', 'monthly', 10) == (Decimal('0.00'), None)
        assert billing.parcela_da_adesao_na_fatura('pro', 'annual', 0) == (Decimal('0.00'), None)
        assert billing.parcela_da_adesao_na_fatura('free', 'monthly', 0) == (Decimal('0.00'), None)

    @override_settings(BILLING_SETUP_FEE_ENABLED=False)
    def test_chave_desligada_nao_cobra_parcela(self):
        assert billing.parcela_da_adesao_na_fatura('pro', 'monthly', 0) == (Decimal('0.00'), None)


def _orders_fatura():
    return (201, {
        'status': 'action_required',
        'transactions': {'payments': [{
            'id': 'PAY01', 'status': 'action_required',
            'payment_method': {
                'id': 'pix', 'type': 'bank_transfer', 'qr_code': 'PIX', 'qr_code_base64': 'B64',
                'ticket_url': 'https://www.mercadopago.com.br/payments/174599000111/ticket',
            },
        }]},
    })


@override_settings(BILLING_SETUP_FEE_ENABLED=True)
class AdesaoNaFaturaPixTest(TestCase):
    def setUp(self):
        dono = User.objects.create_user('dono_adesao', 'dono_adesao@x.com', 'x')
        self.store = Store.objects.create(name='Loja A', slug='loja-adesao', plan='pro', owner=dono)
        self.sub = StoreSubscription.objects.create(store=self.store, plan='pro')
        self.now = datetime(2027, 1, 4, tzinfo=dtz.utc)

    @patch.object(pix_billing_service.mp_orders, 'create_order')
    def test_primeira_mensalidade_vem_com_a_primeira_parcela(self, criar):
        criar.return_value = _orders_fatura()
        fatura = pix_billing_service.generate_invoice(self.sub, now=self.now)
        assert fatura.amount == Decimal('299.00')
        assert fatura.metadata['adesao_parcela'] == 1
        assert criar.call_args[0][1]['total_amount'] == '299.00'
        assert 'adesão 1/10' in criar.call_args[0][1]['description']

    @patch.object(pix_billing_service.mp_orders, 'create_order')
    def test_depois_da_decima_parcela_so_a_mensalidade(self, criar):
        criar.return_value = _orders_fatura()
        self.sub.adesao_parcelas_pagas = 10
        self.sub.save()
        fatura = pix_billing_service.generate_invoice(self.sub, now=self.now)
        assert fatura.amount == Decimal('249.00')
        assert 'adesao_parcela' not in fatura.metadata

    @patch.object(pix_billing_service.mp_orders, 'create_order')
    def test_anual_nao_tem_adesao(self, criar):
        criar.return_value = _orders_fatura()
        self.sub.billing_cycle = 'annual'
        self.sub.save()
        fatura = pix_billing_service.generate_invoice(self.sub, now=self.now)
        assert fatura.amount == Decimal('2490.00')
        assert 'adesao_parcela' not in fatura.metadata

    @patch.object(pix_billing_service.mp_orders, 'create_order')
    def test_pagar_a_fatura_conta_a_parcela_uma_vez_so(self, criar):
        criar.return_value = _orders_fatura()
        self.sub.adesao_parcelas_pagas = 3
        self.sub.save()
        fatura = pix_billing_service.generate_invoice(self.sub, now=self.now)
        assert fatura.metadata['adesao_parcela'] == 4
        pix_billing_service.apply_invoice_paid(fatura)
        pix_billing_service.apply_invoice_paid(fatura)  # webhook repetido
        self.sub.refresh_from_db()
        assert self.sub.adesao_parcelas_pagas == 4


def _sdk_cartao(charged=0, valor=299.0):
    sdk = MagicMock()
    sdk.preapproval().create.return_value = {
        'status': 201, 'response': {'id': 'PRE-1', 'init_point': 'https://mp/sub'},
    }
    sdk.preapproval().get.return_value = {
        'status': 200,
        'response': {
            'id': 'PRE-1', 'status': 'authorized',
            'auto_recurring': {'transaction_amount': valor},
            'summarized': {'charged_quantity': charged},
        },
    }
    sdk.preapproval().update.return_value = {'status': 200, 'response': {}}
    sdk.preapproval.reset_mock()
    return sdk


@override_settings(BILLING_SETUP_FEE_ENABLED=True)
class AdesaoNoCartaoTest(TestCase):
    def setUp(self):
        dono = User.objects.create_user('dono_cartao', 'dono_cartao@x.com', 'x')
        self.store = Store.objects.create(name='Loja C', slug='loja-cartao', plan='pro', owner=dono)

    @patch('apps.stores.services.subscription_service._sdk')
    def test_recorrencia_nasce_com_a_parcela_e_sem_cobranca_avulsa(self, sdk_p):
        sdk = _sdk_cartao()
        sdk_p.return_value = sdk
        out = subscription_service.create_subscription(self.store, 'pro', 'd@x.com', 'https://painel/plano')
        enviado = sdk.preapproval().create.call_args[0][0]
        assert enviado['auto_recurring']['transaction_amount'] == 299.0
        sdk.preference().create.assert_not_called()
        assert 'setup_init_point' not in out

    @override_settings(BILLING_SETUP_FEE_ENABLED=False)
    @patch('apps.stores.services.subscription_service._sdk')
    def test_chave_desligada_recorrencia_so_da_mensalidade(self, sdk_p):
        sdk = _sdk_cartao()
        sdk_p.return_value = sdk
        subscription_service.create_subscription(self.store, 'pro', 'd@x.com', 'https://painel/plano')
        assert sdk.preapproval().create.call_args[0][0]['auto_recurring']['transaction_amount'] == 249.0

    @patch('apps.stores.services.subscription_service._sdk')
    def test_quem_ja_pagou_as_10_parcelas_nao_paga_de_novo_ao_assinar(self, sdk_p):
        StoreSubscription.objects.create(store=self.store, plan='starter', adesao_parcelas_pagas=10)
        sdk = _sdk_cartao()
        sdk_p.return_value = sdk
        subscription_service.create_subscription(self.store, 'pro', 'd@x.com', 'https://painel/plano')
        assert sdk.preapproval().create.call_args[0][0]['auto_recurring']['transaction_amount'] == 249.0

    def _sub_no_cartao(self, pagas=0):
        return StoreSubscription.objects.create(
            store=self.store, plan='pro', status='active',
            mp_preapproval_id='PRE-1', adesao_parcelas_pagas=pagas,
        )

    @patch('apps.stores.services.subscription_service._sdk')
    def test_na_decima_cobranca_baixa_para_a_mensalidade(self, sdk_p):
        sub = self._sub_no_cartao()
        sdk = _sdk_cartao(charged=10, valor=299.0)
        sdk_p.return_value = sdk
        subscription_service.ajustar_mensalidade_do_cartao(sub)
        sdk.preapproval().update.assert_called_once()
        pre_id, corpo = sdk.preapproval().update.call_args[0]
        assert pre_id == 'PRE-1'
        assert corpo['auto_recurring']['transaction_amount'] == 249.0
        sub.refresh_from_db()
        assert sub.adesao_parcelas_pagas == 10

    @patch('apps.stores.services.subscription_service._sdk')
    def test_antes_da_decima_nao_mexe(self, sdk_p):
        sub = self._sub_no_cartao()
        sdk = _sdk_cartao(charged=9, valor=299.0)
        sdk_p.return_value = sdk
        subscription_service.ajustar_mensalidade_do_cartao(sub)
        sdk.preapproval().update.assert_not_called()
        sub.refresh_from_db()
        assert sub.adesao_parcelas_pagas == 0

    @patch('apps.stores.services.subscription_service._sdk')
    def test_parcelas_pagas_no_pix_contam_no_cartao(self, sdk_p):
        """Pagou 4 no PIX, passou para o cartão: na 6ª cobrança do cartão acabou."""
        sub = self._sub_no_cartao(pagas=4)
        sdk = _sdk_cartao(charged=6, valor=299.0)
        sdk_p.return_value = sdk
        subscription_service.ajustar_mensalidade_do_cartao(sub)
        assert sdk.preapproval().update.call_args[0][1]['auto_recurring']['transaction_amount'] == 249.0

    @patch('apps.stores.services.subscription_service._sdk')
    def test_trocar_de_plano_guarda_as_parcelas_ja_pagas(self, sdk_p):
        """Pagou 3 parcelas no cartão e trocou de plano: o novo cartão cobra as 7 que faltam."""
        sub = self._sub_no_cartao()
        sdk = _sdk_cartao(charged=3, valor=299.0)
        sdk_p.return_value = sdk
        subscription_service.change_plan(self.store, 'premium', 'd@x.com', 'https://painel/plano')
        sub.refresh_from_db()
        assert sub.adesao_parcelas_pagas == 3
        assert sdk.preapproval().create.call_args[0][0]['auto_recurring']['transaction_amount'] == 599.0

    @patch('apps.stores.services.subscription_service._sdk')
    def test_cancelar_guarda_as_parcelas_ja_pagas(self, sdk_p):
        sub = self._sub_no_cartao(pagas=2)
        sdk_p.return_value = _sdk_cartao(charged=5, valor=299.0)
        subscription_service.cancel_subscription(self.store)
        sub.refresh_from_db()
        assert sub.adesao_parcelas_pagas == 7

    @patch('apps.stores.services.subscription_service._sdk')
    def test_loja_isenta_nao_e_tocada(self, sdk_p):
        self.store.billing_exempt = True
        self.store.save()
        sub = self._sub_no_cartao()
        sdk = _sdk_cartao(charged=10)
        sdk_p.return_value = sdk
        subscription_service.ajustar_mensalidade_do_cartao(sub)
        sdk.preapproval().get.assert_not_called()
        sdk.preapproval().update.assert_not_called()


@override_settings(BILLING_SETUP_FEE_ENABLED=True)
class TarefaDiariaDoCartaoTest(TestCase):
    @patch('apps.stores.services.subscription_service.ajustar_mensalidade_do_cartao')
    def test_passa_so_nas_assinaturas_vivas_no_cartao_com_parcela_pendente(self, ajustar):
        from apps.stores.tasks import ajustar_mensalidades_do_cartao

        def loja(slug, **sub):
            dono = User.objects.create_user(f'd_{slug}', f'{slug}@x.com', 'x')
            st = Store.objects.create(name=slug, slug=slug, plan='pro', owner=dono)
            return StoreSubscription.objects.create(store=st, plan='pro', **sub)

        viva = loja('viva', status='active', mp_preapproval_id='P1')
        loja('quitada', status='active', mp_preapproval_id='P2', adesao_parcelas_pagas=10)
        loja('cancelada', status='canceled', mp_preapproval_id='P3')
        loja('so-pix', status='active')
        ajustar_mensalidades_do_cartao()
        assert [c.args[0].pk for c in ajustar.call_args_list] == [viva.pk]
