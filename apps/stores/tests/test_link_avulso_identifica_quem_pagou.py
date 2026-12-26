"""Link avulso: sabe quem pagou e não devolve um link velho.

26/12, CE-2612260588. A Rozania pagou R$ 100 por um link avulso criado em
12/ago sem nome nem descrição. O pedido nasceu "Cliente", sem e-mail, e o dono
não teve como saber de quem era o dinheiro — embora o Mercado Pago tivesse
devolvido nome e e-mail no mesmo payload em que lemos o status.

Na mesma análise apareceu o reuso: `create_payment(None, 'link')` devolvia
qualquer cobrança avulsa pendente de mesmo valor, de qualquer época e de
qualquer cliente, descartando calado o nome e a descrição recém-digitados.
"""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from apps.stores.models import StoreOrder, StorePayment
from apps.stores.services import mp_orders
from apps.stores.services.checkout_service import CheckoutService
from apps.stores.tests.factories import make_store

PAGAMENTO_NO_CARTAO = {
    'id': 197538993208,
    'status': 'approved',
    'payment_type_id': 'credit_card',
    'external_reference': 'splink:abc123',
    'payer': {'email': 'pagadora@exemplo.com', 'first_name': None, 'last_name': None},
    'card': {'cardholder': {'name': 'Rozania F S G Machado'}},
}


@pytest.fixture
def loja(db):
    return make_store(name='Cê Saladas')


def _cobranca(loja, **extra):
    dados = dict(
        store=loja, order=None, amount=Decimal('100.00'),
        status=StorePayment.PaymentStatus.PENDING, payment_method='other',
        external_id='PREF1', external_reference='splink:abc123', payer_name='Cliente',
    )
    dados.update(extra)
    return StorePayment.objects.create(**dados)


def _pagar(referencia='splink:abc123', pagador=None, status='approved'):
    return CheckoutService.process_payment_webhook(
        '197538993208', status, external_reference=referencia,
        payment_method='credit_card',
        pagador=pagador or mp_orders.quem_pagou(PAGAMENTO_NO_CARTAO),
    )


class TestQuemPagou:
    def test_no_cartao_o_nome_e_o_do_titular(self):
        assert mp_orders.quem_pagou(PAGAMENTO_NO_CARTAO) == {
            'nome': 'Rozania F S G Machado', 'email': 'pagadora@exemplo.com',
        }

    def test_nome_do_pagador_vence_o_do_cartao(self):
        pagamento = {
            **PAGAMENTO_NO_CARTAO,
            'payer': {'first_name': 'Rozania', 'last_name': 'Machado', 'email': None},
        }
        assert mp_orders.quem_pagou(pagamento) == {'nome': 'Rozania Machado', 'email': ''}

    def test_email_mascarado_pelo_mp_nao_e_email(self):
        pagamento = {'payer': {'email': 'XXXXXXXXXXX'}}
        assert mp_orders.quem_pagou(pagamento) == {'nome': '', 'email': ''}

    @pytest.mark.parametrize('vazio', [None, {}, {'payer': None, 'card': None}])
    def test_payload_sem_dados_nao_quebra(self, vazio):
        assert mp_orders.quem_pagou(vazio) == {'nome': '', 'email': ''}


@pytest.mark.django_db
class TestPedidoDoLinkTemDono:
    def test_link_sem_nome_vira_pedido_com_nome_e_email(self, loja):
        cobranca = _cobranca(loja)

        pedido = _pagar()

        assert pedido.customer_name == 'Rozania F S G Machado'
        assert pedido.customer_email == 'pagadora@exemplo.com'
        cobranca.refresh_from_db()
        assert cobranca.payer_name == 'Rozania F S G Machado'

    def test_o_que_a_loja_digitou_nao_e_trocado(self, loja):
        """O cartão pode ser do marido; quem comprou é quem a loja anotou."""
        _cobranca(loja, payer_name='Dyana', payer_email='dyana@exemplo.com')

        pedido = _pagar()

        assert pedido.customer_name == 'Dyana'
        assert pedido.customer_email == 'dyana@exemplo.com'

    def test_pagamento_recusado_nao_batiza_a_cobranca(self, loja):
        cobranca = _cobranca(loja)

        _pagar(status='rejected')

        cobranca.refresh_from_db()
        assert cobranca.payer_name == 'Cliente'

    def test_link_de_pedido_nao_mexe_no_cliente_do_pedido(self, loja):
        pedido = StoreOrder.objects.create(
            store=loja, customer_name='Neury', total=Decimal('100.00'),
            subtotal=Decimal('100.00'), status='pending', payment_status='pending',
        )
        cobranca = _cobranca(loja, order=pedido)

        _pagar()

        pedido.refresh_from_db()
        cobranca.refresh_from_db()
        assert pedido.customer_name == 'Neury'
        assert cobranca.payer_name == 'Cliente'

    def test_sem_pagador_continua_funcionando(self, loja):
        _cobranca(loja)

        pedido = CheckoutService.process_payment_webhook(
            '1', 'approved', external_reference='splink:abc123',
        )

        assert pedido.customer_name == 'Cliente'

    def test_o_webhook_entrega_o_pagador(self, loja, client):
        _cobranca(loja)
        sdk = MagicMock()
        sdk.payment().get.return_value = {'status': 200, 'response': PAGAMENTO_NO_CARTAO}
        with patch('mercadopago.SDK', return_value=sdk), patch(
            'apps.stores.api.webhooks.checkout_service.get_payment_credentials',
            return_value={'access_token': 'T'},
        ):
            from apps.stores.api.webhooks import MercadoPagoWebhookView

            pedido_http = MagicMock(data={'data': {'id': '197538993208'}}, query_params={})
            MercadoPagoWebhookView()._handle_payment(pedido_http, loja.slug)

        assert StoreOrder.objects.get(store=loja).customer_name == 'Rozania F S G Machado'


@pytest.mark.django_db
class TestLinkNovoNaoVoltaVelho:
    @pytest.fixture(autouse=True)
    def _mercado_pago(self):
        contador = iter(range(1, 50))

        def cria(_dados):
            n = next(contador)
            return {'status': 201, 'response': {'id': f'NOVA{n}', 'init_point': f'https://mp/{n}'}}

        sdk = MagicMock()
        sdk.preference().create.side_effect = cria
        with patch('mercadopago.SDK', return_value=sdk), patch.object(
            CheckoutService, 'get_payment_credentials', return_value={'access_token': 'T'},
        ):
            yield

    def _gerar(self, loja, nome='', descricao='', order=None, **extra):
        return CheckoutService.create_payment(
            order, 'link', {'payer_name': nome, **extra}, amount=Decimal('100.00'),
            store=loja, description=descricao,
        )

    def test_link_de_meses_atras_nao_volta(self, loja):
        velho = self._gerar(loja)
        StorePayment.objects.filter(id=velho['payment_db_id']).update(
            created_at=timezone.now() - timedelta(days=136),
        )

        assert self._gerar(loja)['payment_url'] != velho['payment_url']

    def test_outro_cliente_mesmo_valor_ganha_link_proprio(self, loja):
        primeiro = self._gerar(loja, nome='Dyana')
        segundo = self._gerar(loja, nome='Rozania')

        assert segundo['payment_url'] != primeiro['payment_url']
        assert StorePayment.objects.get(id=segundo['payment_db_id']).payer_name == 'Rozania'

    def test_outra_descricao_mesmo_valor_ganha_link_proprio(self, loja):
        primeiro = self._gerar(loja, descricao='Encomenda de sexta')

        assert self._gerar(loja, descricao='Sinal')['payment_url'] != primeiro['payment_url']

    def test_clique_duplo_ainda_devolve_o_mesmo(self, loja):
        primeiro = self._gerar(loja, nome='Dyana', descricao='Almoço')
        segundo = self._gerar(loja, nome='Dyana', descricao='Almoço')

        assert segundo['reused'] is True
        assert segundo['payment_url'] == primeiro['payment_url']

    def test_cobranca_da_carteira_nunca_e_reaproveitada_por_outra(self, loja):
        """A referência diz de quem é o saldo: trocar o link troca o dono."""
        da_ana = self._gerar(loja, external_reference='carteira:ana')
        da_bia = self._gerar(loja, external_reference='carteira:bia')

        assert da_bia['payment_url'] != da_ana['payment_url']

    def test_link_de_pedido_continua_reaproveitado(self, loja):
        pedido = StoreOrder.objects.create(
            store=loja, customer_name='Flavia', total=Decimal('100.00'),
            subtotal=Decimal('100.00'),
        )
        primeiro = self._gerar(loja, order=pedido)
        StorePayment.objects.filter(id=primeiro['payment_db_id']).update(
            created_at=timezone.now() - timedelta(hours=3),
        )

        assert self._gerar(loja, order=pedido)['payment_url'] == primeiro['payment_url']
