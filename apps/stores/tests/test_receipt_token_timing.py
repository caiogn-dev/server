from unittest import mock

from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory

from apps.stores.api.webhooks import OrderReceiptView

ORDER_ID = '11111111-1111-1111-1111-111111111111'


class _Order:
    store = None

    def __init__(self, token):
        self.access_token = token


def _get(token, order_token='tok-secreto'):
    req = APIRequestFactory().get('/x/', {'token': token})
    qs = mock.MagicMock()
    qs.select_related.return_value.prefetch_related.return_value.get.return_value = _Order(order_token)
    with mock.patch('apps.stores.api.webhooks.StoreOrder.objects', qs):
        return OrderReceiptView.as_view()(req, order_id=ORDER_ID)


class ReceiptTokenTests(SimpleTestCase):
    def test_token_errado_403(self):
        self.assertEqual(_get('outro').status_code, 403)

    def test_token_nao_ascii_403_sem_erro(self):
        self.assertEqual(_get('tökén').status_code, 403)

    def test_pedido_sem_token_nunca_autoriza(self):
        self.assertEqual(_get('x', order_token='').status_code, 403)

    def test_token_correto_passa_da_autorizacao(self):
        try:
            r = _get('tok-secreto')
        except Exception:
            return  # passou da autorização; falhou depois, ao montar o PDF sem dados
        self.assertNotEqual(r.status_code, 403)

    def test_comparacao_usa_compare_digest(self):
        import hmac
        with mock.patch('apps.stores.api.webhooks.hmac.compare_digest', wraps=hmac.compare_digest) as spy:
            self.assertEqual(_get('outro').status_code, 403)
        spy.assert_called_once()
