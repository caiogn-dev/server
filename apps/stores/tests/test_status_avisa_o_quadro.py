"""Status mudou → o quadro de pedidos fica sabendo, venha de onde vier (01/12/2026).

O aviso ao painel (WebSocket) era chamado à mão em cada lugar que muda o
status. Vários esqueciam: status vindo do iFood/99, entregador do iFood,
comando "entregue"/"cancelar" pelo WhatsApp, edição do pedido. O cartão do
quadro ficava parado no status velho até o F5.
"""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.stores.models import Store, StoreOrder

User = get_user_model()
AVISO = 'apps.stores.services.realtime_service.broadcast_order_event'


class StatusAvisaOQuadroTest(TestCase):
    def setUp(self):
        dono = User.objects.create_user(username='dono-quadro', password='x')
        self.loja = Store.objects.create(name='Loja', slug='loja-quadro', owner=dono, status='active')
        self.pedido = StoreOrder.objects.create(
            store=self.loja, customer_name='Ana', customer_phone='63999990000',
            subtotal=Decimal('10'), total=Decimal('10'),
        )

    def _avisos(self, acao):
        with mock.patch(AVISO) as aviso:
            with self.captureOnCommitCallbacks(execute=True):
                acao()
        return [(c.args[0].status, c.kwargs.get('event_type')) for c in aviso.call_args_list]

    def test_mudar_status_por_qualquer_caminho_avisa_o_quadro(self):
        # update_status com notify=False é o caminho do iFood/99 e dos comandos.
        avisos = self._avisos(lambda: self.pedido.update_status('preparing', notify=False))
        assert ('preparing', 'order.updated') in avisos

    def test_cancelar_avisa_como_cancelado(self):
        avisos = self._avisos(lambda: self.pedido.update_status('cancelled', notify=False))
        assert ('cancelled', 'order.cancelled') in avisos

    def test_salvar_sem_mudar_status_nao_avisa(self):
        def mexer_no_nome():
            self.pedido.customer_name = 'Ana Maria'
            self.pedido.save()
        assert self._avisos(mexer_no_nome) == []
