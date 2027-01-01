"""preview não devolve nome/site de loja que o usuário não acessa."""
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient, APITestCase

from apps.stores.models import Store

User = get_user_model()
HTML = '<p>{{store_name}} | {{store_url}}</p>'


class PreviewLojaAlheiaTests(APITestCase):
    def setUp(self):
        self.a = User.objects.create_user('pa', 'pa@x.com', 'pw')
        self.b = User.objects.create_user('pb', 'pb@x.com', 'pw')
        self.loja_a = Store.objects.create(name='Loja Propria', slug='prop', owner=self.a)
        self.loja_b = Store.objects.create(
            name='Loja Secreta', slug='secreta', owner=self.b, website_url='https://secreta.exemplo')
        self.client = APIClient()
        self.client.force_authenticate(self.a)

    def _preview(self, loja):
        return self.client.post('/api/v1/marketing/variables/preview/', {
            'html_content': HTML, 'store': str(loja.id)}, format='json')

    def test_loja_propria_resolve_nome(self):
        r = self._preview(self.loja_a)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn('Loja Propria', r.json()['preview_html'])

    def test_loja_alheia_nao_vaza_nome_nem_site(self):
        r = self._preview(self.loja_b)
        self.assertEqual(r.status_code, 200, r.content)
        html = r.json()['preview_html']
        self.assertNotIn('Loja Secreta', html)
        self.assertNotIn('secreta.exemplo', html)
