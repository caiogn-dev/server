"""Busca do inbox: quem tem o NOME procurado vem primeiro, e sem depender de acento.

16/12: o dono buscava "ana" e a lista parecia não funcionar. A busca também casa
o texto das mensagens ("semana", "banana"), e a lista ia por última mensagem:
na Cê, 238 conversas para "ana", só 33 delas de Anas, e 26 dessas nem cabiam
na primeira página. E "joao" não achava "João".
"""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.conversations.models import Conversation
from apps.whatsapp.models import Message, WhatsAppAccount

User = get_user_model()


class InboxBuscaTests(TestCase):
    def setUp(self):
        self.dono = User.objects.create_superuser(
            username='dono-busca', password='x', email='dono-busca@real.com',
        )
        self.conta = WhatsAppAccount.objects.create(
            name='Conta Busca', phone_number_id='7771', waba_id='7772',
            access_token='t', phone_number='5563000007771', owner=self.dono,
        )
        self.api = APIClient()
        self.api.force_authenticate(self.dono)
        agora = timezone.now()
        self._n = 0
        # Quem só ESCREVEU "semana" falou por último; a Ana falou há dias.
        self.falou_semana = self._conversa('Roberto', agora, 'te pego semana que vem')
        self.banana = self._conversa('Clóvis', agora - timedelta(minutes=5), 'tem banana?')
        self.ana = self._conversa('Ana Paula', agora - timedelta(days=3), 'oi')
        self.joao = self._conversa('João Pedro', agora - timedelta(days=1), 'bom dia')

    def _conversa(self, nome, quando, texto):
        self._n += 1
        conversa = Conversation.objects.create(
            account=self.conta, phone_number=f'5563900077{self._n:02d}',
            contact_name=nome, last_message_at=quando,
        )
        Message.objects.create(
            account=self.conta, conversation=conversa,
            whatsapp_message_id=f'wamid.busca.{self._n}',
            direction='inbound', message_type='text', text_body=texto,
            from_number=conversa.phone_number, to_number=self.conta.phone_number,
        )
        return conversa

    def _buscar(self, termo):
        resposta = self.api.get('/api/v1/conversations/', {'search': termo, 'page_size': 50})
        self.assertEqual(resposta.status_code, 200, resposta.content[:300])
        corpo = resposta.json()
        linhas = corpo.get('results', corpo)
        contas = {str(self.conta.pk)}
        return [c['contact_name'] for c in linhas if str(c.get('account')) in contas]

    def test_nome_vem_antes_de_quem_so_escreveu_o_termo(self):
        nomes = self._buscar('ana')
        self.assertEqual(nomes[0], 'Ana Paula', nomes)
        # A mensagem continua achando — só vem depois.
        self.assertIn('Roberto', nomes)
        self.assertIn('Clóvis', nomes)

    def test_sem_acento_acha_com_acento(self):
        self.assertEqual(self._buscar('joao'), ['João Pedro'])

    def test_com_acento_acha_sem_acento(self):
        Conversation.objects.filter(pk=self.joao.pk).update(contact_name='Joao Pedro')
        self.assertEqual(self._buscar('joão'), ['Joao Pedro'])

    def test_duas_palavras_casam_o_nome_inteiro(self):
        self.assertEqual(self._buscar('ana paula')[0], 'Ana Paula')

    def test_varias_mensagens_com_o_termo_nao_duplicam_a_conversa(self):
        for i in range(3):
            Message.objects.create(
                account=self.conta, conversation=self.falou_semana,
                whatsapp_message_id=f'wamid.busca.dup.{i}',
                direction='inbound', message_type='text', text_body='semana boa',
                from_number=self.falou_semana.phone_number, to_number=self.conta.phone_number,
            )
        self.assertEqual(self._buscar('semana').count('Roberto'), 1)

    def test_telefone_acha(self):
        self.assertEqual(self._buscar(self.ana.phone_number[-6:]), ['Ana Paula'])
