from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory

from apps.whatsapp.services.webhook_service import WebhookService
from apps.core.exceptions import WebhookValidationError
from apps.whatsapp.webhooks.views import WhatsAppWebhookView

URL = '/webhooks/v1/whatsapp'


def _get(params):
    req = APIRequestFactory().get(URL, params)
    return WhatsAppWebhookView.as_view()(req)


class VerifyViewTests(SimpleTestCase):
    @override_settings(WHATSAPP_WEBHOOK_VERIFY_TOKEN='segredo')
    def test_token_correto_devolve_challenge(self):
        r = _get({'hub.mode': 'subscribe', 'hub.verify_token': 'segredo', 'hub.challenge': '123'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b'123')

    @override_settings(WHATSAPP_WEBHOOK_VERIFY_TOKEN='segredo')
    def test_token_errado_403(self):
        r = _get({'hub.mode': 'subscribe', 'hub.verify_token': 'x', 'hub.challenge': '123'})
        self.assertEqual(r.status_code, 403)

    @override_settings(WHATSAPP_WEBHOOK_VERIFY_TOKEN=None)
    def test_env_ausente_nao_aceita_token_ausente(self):
        r = _get({'hub.mode': 'subscribe', 'hub.challenge': '123'})
        self.assertEqual(r.status_code, 403)

    @override_settings(WHATSAPP_WEBHOOK_VERIFY_TOKEN='')
    def test_env_vazia_nao_aceita_token_vazio(self):
        r = _get({'hub.mode': 'subscribe', 'hub.verify_token': '', 'hub.challenge': '123'})
        self.assertEqual(r.status_code, 403)


class VerifyServiceTests(SimpleTestCase):
    def _svc(self):
        svc = WebhookService.__new__(WebhookService)
        return svc

    @override_settings(WHATSAPP_WEBHOOK_VERIFY_TOKEN='segredo')
    def test_ok(self):
        self.assertEqual(self._svc().verify_webhook('subscribe', 'segredo', 'c'), 'c')

    @override_settings(WHATSAPP_WEBHOOK_VERIFY_TOKEN=None)
    def test_none_none_recusado(self):
        with self.assertRaises(WebhookValidationError):
            self._svc().verify_webhook('subscribe', None, 'c')

    @override_settings(WHATSAPP_WEBHOOK_VERIFY_TOKEN='segredo')
    def test_errado_recusado(self):
        with self.assertRaises(WebhookValidationError):
            self._svc().verify_webhook('subscribe', 'outro', 'c')
