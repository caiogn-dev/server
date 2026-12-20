"""Performance: a listagem de contas WhatsApp lia `default_agent` (para
`default_agent_name`) uma conta por vez. A contagem de queries não pode crescer
com o número de contas.
"""
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from apps.agents.models import Agent
from apps.whatsapp.models import WhatsAppAccount

User = get_user_model()


class AccountListNoNPlus1Test(APITestCase):
    def setUp(self):
        self.dono = User.objects.create_user(username='d-acc', password='x', email='d-acc@real.com')
        self.client.force_authenticate(self.dono)
        self.n = 0

    def _conta(self):
        self.n += 1
        agente = Agent.objects.create(name=f'ag{self.n}', provider='openai', model_name='x')
        conta = WhatsAppAccount.objects.create(
            name=f'c{self.n}', phone_number_id=f'pn-acc-{self.n}', waba_id=f'w-acc{self.n}',
            phone_number='5511999990000', owner=self.dono,
        )
        # update(): o sinal do CompanyProfile zera default_agent no post_save.
        WhatsAppAccount.objects.filter(pk=conta.pk).update(default_agent=agente)
        return conta

    def _queries(self):
        with CaptureQueriesContext(connection) as ctx:
            r = self.client.get('/api/v1/whatsapp/accounts/')
        self.assertEqual(r.status_code, 200, r.content)
        results = r.data['results'] if isinstance(r.data, dict) else r.data
        return len(ctx), results

    def test_queries_nao_escalam_com_numero_de_contas(self):
        self._conta()
        self._queries()
        q1, r1 = self._queries()
        for _ in range(4):
            self._conta()
        q5, r5 = self._queries()
        self.assertEqual((len(r1), len(r5)), (1, 5))
        self.assertTrue(all(c['default_agent_name'] for c in r5), [(c['default_agent'], c['default_agent_name']) for c in r5])
        self.assertEqual(q5, q1, f'{q1} queries com 1 conta, {q5} com 5')
