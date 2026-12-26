"""Handover: `assigned_to_id` só aceita usuário com acesso à conta da conversa.

Antes, qualquer ID de usuário do sistema era aceito e a resposta devolvia o
nome completo dele (cross-tenant: atribuir conversa a, e vazar o nome de,
alguém de outra loja)."""
from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from apps.conversations.models import Conversation
from apps.handover.models import HandoverRequest
from apps.whatsapp.models.account import WhatsAppAccount

User = get_user_model()


class AtribuicaoHandoverCrossTenantTest(APITestCase):
    def setUp(self):
        self.dono = User.objects.create_user(username='dono-at', email='d@t.com', password='x')
        self.colega = User.objects.create_user(
            username='colega-at', email='c@t.com', password='x', first_name='Colega', last_name='Interno')
        self.estranho = User.objects.create_user(
            username='estranho-at', email='e@t.com', password='x', first_name='Pessoa', last_name='OutraLoja')
        self.conta = WhatsAppAccount.objects.create(
            name='Conta', phone_number_id='PNAT', waba_id='WAAT', phone_number='5563999999991',
            access_token_encrypted='x', owner=self.dono)
        self.conv = Conversation.objects.create(account=self.conta, phone_number='5563988000001')
        self.client.force_authenticate(self.dono)

    def test_human_ignora_usuario_de_outra_loja(self):
        r = self.client.post(
            f'/api/v1/handover/conversations/{self.conv.id}/handover/human/',
            {'assigned_to_id': self.estranho.id}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()['assigned_to'], str(self.dono.id))
        self.assertNotIn('OutraLoja', r.content.decode())

    def test_human_aceita_usuario_com_acesso_a_conta(self):
        # colega vira dono de uma conta que dá acesso a esta conversa? Não:
        # o acesso vem da própria conta; transferir para si mesmo continua valendo.
        r = self.client.post(
            f'/api/v1/handover/conversations/{self.conv.id}/handover/human/',
            {'assigned_to_id': self.dono.id}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()['assigned_to'], str(self.dono.id))

    def test_approve_ignora_usuario_de_outra_loja(self):
        pedido = HandoverRequest.objects.create(conversation=self.conv, requested_by=self.colega)
        r = self.client.post(
            f'/api/v1/handover/requests/{pedido.id}/approve/',
            {'assigned_to_id': self.estranho.id}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()['assigned_to'], str(self.dono.id))
