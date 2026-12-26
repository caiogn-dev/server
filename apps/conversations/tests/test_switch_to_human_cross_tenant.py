"""switch_to_human: `agent_id` só aceita usuário com acesso à conta da conversa.

Antes, qualquer ID de usuário do sistema virava o atendente da conversa e a
resposta (ConversationSerializer) expunha dados dele — cross-tenant."""
from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from apps.conversations.models import Conversation
from apps.whatsapp.models.account import WhatsAppAccount

User = get_user_model()


class SwitchToHumanCrossTenantTest(APITestCase):
    def setUp(self):
        self.dono = User.objects.create_user(username='dono-sh', email='d@sh.com', password='x')
        self.estranho = User.objects.create_user(
            username='estranho-sh', email='e@sh.com', password='x', first_name='Pessoa', last_name='OutraLoja')
        self.conta = WhatsAppAccount.objects.create(
            name='Conta', phone_number_id='PNSH', waba_id='WASH', phone_number='5563999999992',
            access_token_encrypted='x', owner=self.dono)
        self.conv = Conversation.objects.create(account=self.conta, phone_number='5563988000002')
        self.client.force_authenticate(self.dono)
        self.url = f'/api/v1/conversations/{self.conv.id}/switch_to_human/'

    def test_recusa_agente_de_outra_loja(self):
        r = self.client.post(self.url, {'agent_id': self.estranho.id}, format='json')
        self.assertEqual(r.status_code, 403, r.content)
        self.conv.refresh_from_db()
        self.assertNotEqual(self.conv.assigned_agent_id, self.estranho.id)
        self.assertNotIn('OutraLoja', r.content.decode())

    def test_aceita_agente_com_acesso(self):
        r = self.client.post(self.url, {'agent_id': self.dono.id}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
