"""Sacola da casa: cartão cobrado sem pedido salvo é estornado (05/12).

O cartão da casa é cobrado DENTRO da transação que cria os pedidos — assim um
cartão recusado não deixa comanda nem esvazia a sacola. O risco era o outro
lado: o Mercado Pago aprovar e algo depois (rede caindo na resposta, erro ao
gravar, commit) desfazer os pedidos. O dinheiro saía da cliente e nenhum pedido
existia para ninguém ver.

A rede: antes de cobrar, agenda-se uma conferência para 10 min depois (bem
além do timeout do gunicorn). Se não houver pedido com aquele `casa:<id>`, toda
cobrança com a referência é estornada (aprovada) ou cancelada (pendente).
"""
from unittest.mock import MagicMock, patch

import pytest

from apps.stores import tasks
from apps.stores.models import StoreOrder, StorePayment
from apps.stores.services import mp_orders
from apps.stores.services.checkout_service import CheckoutService
from apps.stores.services.sacola_da_casa import SacolaDaCasa, SacolaInvalida
from apps.stores.tests.test_sacola_da_casa import (  # noqa: F401 (fixtures)
    CARTAO, CLIENTE, _formas_da_casa, casa, dono, sacolas,
)

APROVADO = (201, {'id': 'ORD1', 'status': 'processed', 'status_detail': 'accredited',
                  'transactions': {'payments': [{'id': 'PAY1', 'status': 'processed',
                                                 'status_detail': 'accredited'}]}})


def _fechar_no_cartao(casa, sacolas):
    return SacolaDaCasa.fechar(casa['pastita'], sacolas, customer_data=CLIENTE,
                               delivery_data={'method': 'pickup'},
                               payment_method='credit_card', payment=CARTAO)


@pytest.fixture
def mp_aprova():
    with patch.object(CheckoutService, 'get_payment_credentials', return_value={'access_token': 'x'}), \
            patch.object(mp_orders, 'cobra_comissao', return_value=False), \
            patch.object(mp_orders, 'create_order', return_value=APROVADO) as mp:
        yield mp


def _sdk(resultados):
    sdk = MagicMock()
    sdk.payment.return_value.search.return_value = {
        'status': 200, 'response': {'results': resultados}}
    sdk.refund.return_value.create.return_value = {'status': 201, 'response': {}}
    sdk.payment.return_value.update.return_value = {'status': 200, 'response': {}}
    return sdk


class TestRedeAgendadaAntesDeCobrar:
    def test_conferencia_agendada_com_folga_antes_do_cartao(self, casa, sacolas, mp_aprova):
        with patch.object(tasks.conferir_cobranca_da_casa, 'apply_async') as agenda:
            r = _fechar_no_cartao(casa, sacolas)
        kwargs = agenda.call_args.kwargs
        assert kwargs['args'] == [str(casa['agriao'].id), r['casa_id']]
        assert kwargs['countdown'] >= 600

    def test_sem_como_agendar_a_rede_o_cartao_nao_e_cobrado(self, casa, sacolas, mp_aprova):
        with patch.object(tasks.conferir_cobranca_da_casa, 'apply_async',
                          side_effect=ConnectionError('redis fora')):
            with pytest.raises(SacolaInvalida):
                _fechar_no_cartao(casa, sacolas)
        mp_aprova.assert_not_called()
        assert not StoreOrder.objects.exists()

    def test_aprovado_e_falha_depois_a_rede_fica_com_o_casa_id(self, casa, sacolas, mp_aprova):
        with patch.object(tasks.conferir_cobranca_da_casa, 'apply_async') as agenda, \
                patch.object(StorePayment.objects, 'create', side_effect=RuntimeError('db')):
            with pytest.raises(RuntimeError):
                _fechar_no_cartao(casa, sacolas)
        assert not StoreOrder.objects.exists()  # pedidos desfeitos
        recebe_id, casa_id = agenda.call_args.kwargs['args']
        assert recebe_id == str(casa['agriao'].id) and casa_id


class TestConferencia:
    def test_pedidos_salvos_nao_mexe_em_nada(self, casa, sacolas, mp_aprova):
        with patch.object(tasks.conferir_cobranca_da_casa, 'apply_async'):
            r = _fechar_no_cartao(casa, sacolas)
        sdk = _sdk([{'id': 1, 'status': 'approved'}])
        with patch('mercadopago.SDK', return_value=sdk):
            assert tasks.conferir_cobranca_da_casa(str(casa['agriao'].id), r['casa_id']) == 'ok'
        sdk.refund.return_value.create.assert_not_called()

    def test_sem_pedido_estorna_aprovado_e_cancela_pendente(self, casa):
        sdk = _sdk([{'id': 11, 'status': 'approved'}, {'id': 12, 'status': 'in_process'},
                    {'id': 13, 'status': 'rejected'}])
        with patch.object(CheckoutService, 'get_payment_credentials', return_value={'access_token': 'x'}), \
                patch('mercadopago.SDK', return_value=sdk):
            r = tasks.conferir_cobranca_da_casa(str(casa['agriao'].id), 'abc123')
        sdk.payment.return_value.search.assert_called_once_with({'external_reference': 'casa:abc123'})
        sdk.refund.return_value.create.assert_called_once_with(11)
        sdk.payment.return_value.update.assert_called_once_with(12, {'status': 'cancelled'})
        assert r == 'estornado'

    def test_sem_pedido_e_sem_cobranca_nada_a_fazer(self, casa):
        sdk = _sdk([])
        with patch.object(CheckoutService, 'get_payment_credentials', return_value={'access_token': 'x'}), \
                patch('mercadopago.SDK', return_value=sdk):
            assert tasks.conferir_cobranca_da_casa(str(casa['agriao'].id), 'abc123') == 'ok'
        sdk.refund.return_value.create.assert_not_called()


class TestAvisoNoPainel:
    """12/12: o estorno acontecia calado — só no log do servidor. O dono pediu
    para ficar sabendo: o dinheiro voltou para a cliente, mas ela pagou, não
    recebeu nada e talvez esteja esperando a comida."""

    def _conferir(self, casa, resultados, **extra):
        sdk = _sdk(resultados)
        with patch.object(CheckoutService, 'get_payment_credentials', return_value={'access_token': 'x'}), \
                patch('mercadopago.SDK', return_value=sdk):
            return tasks.conferir_cobranca_da_casa(str(casa['agriao'].id), 'abc123'), sdk

    def test_estorno_avisa_o_dono_no_painel_com_valor_e_contato(self, casa, dono):
        from apps.notifications.models import Notification
        r, _ = self._conferir(casa, [{'id': 11, 'status': 'approved', 'transaction_amount': 84.9,
                                      'payer': {'email': 'cliente@exemplo.com'}}])
        assert r == 'estornado'
        aviso = Notification.objects.get(user=dono)
        assert aviso.notification_type == Notification.NotificationType.PAYMENT
        assert aviso.priority == Notification.Priority.HIGH
        assert 'devolvid' in aviso.title.lower()
        assert 'R$ 84,90' in aviso.message
        assert 'cliente@exemplo.com' in aviso.message
        assert aviso.data['casa_id'] == 'abc123'

    def test_so_cancelar_pendente_nao_avisa(self, casa, dono):
        from apps.notifications.models import Notification
        r, _ = self._conferir(casa, [{'id': 12, 'status': 'in_process'}])
        assert r == 'estornado'
        assert not Notification.objects.exists()

    def test_aviso_que_falha_nao_repete_nem_desfaz_o_estorno(self, casa, dono):
        from apps.notifications.services import NotificationService
        with patch.object(NotificationService, 'create_notification', side_effect=RuntimeError('ws fora')):
            r, sdk = self._conferir(casa, [{'id': 11, 'status': 'approved', 'transaction_amount': 10}])
        assert r == 'estornado'
        sdk.refund.return_value.create.assert_called_once_with(11)
