"""Performance: a listagem de lojas do painel (`GET /stores/stores/`) fazia
queries por loja — `banners`, `whatsapp_account` e `automation_profile` eram
lidos um a um pelo StoreSerializer. A contagem de queries não pode crescer com
o número de lojas.
"""
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from apps.stores.models import Store, StoreBanner
from apps.whatsapp.models import WhatsAppAccount

User = get_user_model()


class StoreListNoNPlus1Test(APITestCase):
    def setUp(self):
        self.dono = User.objects.create_user(username='d-lst', password='x', email='d-lst@real.com')
        self.client.force_authenticate(self.dono)
        self.n = 0

    def _loja(self):
        self.n += 1
        conta = WhatsAppAccount.objects.create(
            name=f'c{self.n}', phone_number_id=f'pn-lst-{self.n}', waba_id=f'w{self.n}',
            phone_number='5511999990000',
        )
        loja = Store.objects.create(
            name=f'Loja {self.n}', slug=f'loja-lst-{self.n}', owner=self.dono,
            status='active', whatsapp_account=conta,
        )
        for i in range(2):
            b = StoreBanner(store=loja, position=i)
            b.image.save(f'b{self.n}{i}.png', ContentFile(b'x'), save=True)
        return loja

    def _queries(self):
        with CaptureQueriesContext(connection) as ctx:
            r = self.client.get('/api/v1/stores/stores/')
        self.assertEqual(r.status_code, 200, r.content)
        results = r.data['results'] if isinstance(r.data, dict) else r.data
        return len(ctx), len(results)

    def test_queries_nao_escalam_com_numero_de_lojas(self):
        self._loja()
        self._queries()  # aquece caches de processo (ContentType etc.)
        q1, n1 = self._queries()
        for _ in range(4):
            self._loja()
        q5, n5 = self._queries()
        self.assertEqual((n1, n5), (1, 5))
        self.assertEqual(q5, q1, f'{q1} queries com 1 loja, {q5} com 5')
