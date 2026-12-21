"""Resposta curta a um aviso de pedido não abre conversa nova.

21/12, Cê Saladas, pedido do Bethoven (CE-2612213288), três respostas erradas
numa manhã:

    aviso "seu pedido já está sendo preparado"  → "Ok"
        robô: "Como posso te ajudar? 👇"            (menu do fallback)
    aviso "o entregador está chegando aí 🛵"      → "Beleza"
        robô: "Oii Bethoven, bom dia! Qual seria o pedido hoje? ☺️"  (saudação)
    aviso "Bom apetite! Recebeu certinho?"        → "Sim. Obrigado"
        robô (IA): "Que bom que entrou em contato… algum prato em mente?"

Nenhum caminho do pipeline olhava a última mensagem do robô: "Beleza" casava a
regra de saudação, "Ok" virava afirmativo sem pergunta pendente e "Sim. Obrigado"
ia para a IA sem o pedido no contexto. Na semana de 14–21/12 o "Ok" depois de
aviso levou o menu mais duas vezes.

Contrato: depois de um aviso de pedido (confirmado, em preparo, pronto, saiu,
chegando, entregue, pago, cancelado, pedido de opinião), resposta que é SÓ
confirmação fica sem resposta; agradecimento recebe "Eu que agradeço 🫶" (o
jeito do dono, apps/agents/jeito_do_dono.py) uma vez. Pergunta de verdade,
reclamação, aviso que pede "sim" (Pix) e aviso velho seguem o caminho de sempre.
"""
from datetime import timedelta
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.automation.models import CompanyProfile
from apps.automation.services.unified_service import ResponseSource, UnifiedService
from apps.conversations.models import Conversation
from apps.stores.models import Store
from apps.whatsapp.intents.confirmacao_de_aviso import (
    FECHO_DO_AGRADECIMENTO,
    agradece,
    eh_so_confirmacao,
)
from apps.whatsapp.models import Message, WhatsAppAccount

User = get_user_model()
PHONE = '5563981500000'

# Tiradas das conversas de 14–21/12 (respostas a aviso de pedido).
CONFIRMACOES = [
    'Ok', 'OK', 'ok!', 'Beleza', 'Sim', 'sim.', 'Sim. Obrigado', 'Ok obrigado',
    'obrigada!!', 'Valeu', 'blz', 'tá bom', 'Show', 'Recebi, obrigado',
    'Já chegou, obrigada', '👍', '🙏🏻', '❤️', 'muito obrigado viu', 'Certinho',
    'ok, obg', 'Perfeito', 'Combinado 👍',
]

# Também depois de aviso, mas pedem resposta (ou gente).
NAO_SAO_CONFIRMACAO = [
    'Já saiu para entrega?', 'Só veio um', '🥲', 'Pix', 'Qual o cardápio de hoje ?',
    'Estou aguardando', 'Não recebi ainda', 'Pra retirar aí', 'bom dia', 'não',
    'quero mais uma salada', 'ok, mas faltou o molho', 'Já está vindo ?', '',
]


@pytest.mark.parametrize('texto', CONFIRMACOES)
def test_confirmacao_e_reconhecida(texto):
    assert eh_so_confirmacao(texto), texto


@pytest.mark.parametrize('texto', NAO_SAO_CONFIRMACAO)
def test_pergunta_ou_problema_nao_e_confirmacao(texto):
    assert not eh_so_confirmacao(texto), texto


def test_agradecimento():
    assert agradece('Sim. Obrigado')
    assert agradece('Valeu')
    assert agradece('ok, obg')
    assert not agradece('Beleza')
    assert not agradece('Ok')


class RespostaAoAvisoTest(TestCase):
    def setUp(self):
        owner = User.objects.create_user(username='dona-aviso', password='x')
        self.store = Store.objects.create(billing_exempt=True, name='Cê Saladas', slug='ce-aviso', owner=owner)
        self.account = WhatsAppAccount.objects.create(name='CeAviso', phone_number_id='PHAVISO', waba_id='WAVISO')
        self.store.whatsapp_account = self.account
        self.store.save(update_fields=['whatsapp_account'])
        profile = CompanyProfile.objects.get(store=self.store)
        profile.account = self.account
        CompanyProfile.objects.filter(account=self.account).exclude(pk=profile.pk).delete()
        profile.save()
        self.conversation = Conversation.objects.create(account=self.account, phone_number=PHONE)

    def _robo(self, texto, evento=None, source='order_status_notification', ha=timedelta(minutes=1),
              message_type='text'):
        meta = {'source': source}
        if evento:
            meta['evento'] = evento
        m = Message.objects.create(
            account=self.account, conversation=self.conversation,
            whatsapp_message_id=f'wamid.{uuid.uuid4().hex}', direction='outbound',
            message_type=message_type, from_number='5563900000000', to_number=PHONE,
            text_body=texto, metadata=meta,
        )
        Message.objects.filter(pk=m.pk).update(created_at=timezone.now() - ha)
        return m

    def _cliente(self, texto):
        self.conversation.refresh_from_db()
        return UnifiedService(self.account, self.conversation, use_llm=False).process_message(texto)

    def test_caso_bethoven_ok_depois_do_em_preparo_fica_sem_resposta(self):
        self._robo('Oii Bethoven! Seu pedido já está sendo preparado 😋', 'order_preparing')
        resposta = self._cliente('Ok')
        self.assertEqual(resposta.source, ResponseSource.SUPPRESSED)
        self.assertEqual(resposta.content, '')

    def test_caso_bethoven_beleza_depois_do_chegando_nao_vira_saudacao(self):
        self._robo('Oii Bethoven! O entregador está chegando aí 🛵', 'order_arriving', source='entregador_chegando')
        resposta = self._cliente('Beleza')
        self.assertEqual(resposta.source, ResponseSource.SUPPRESSED)
        self.assertNotIn('Qual seria o pedido', resposta.content)

    def test_caso_bethoven_obrigado_depois_do_entregue_recebe_o_fecho_do_dono(self):
        self._robo('Bom apetite! 😋\nRecebeu certinho? Qualquer coisa é só me chamar aqui 🌹', 'order_delivered')
        resposta = self._cliente('Sim. Obrigado')
        self.assertEqual(resposta.content, FECHO_DO_AGRADECIMENTO)
        self.assertNotEqual(resposta.source, ResponseSource.LLM)

    def test_segundo_obrigado_depois_do_fecho_fica_sem_resposta(self):
        self._robo('Bom apetite! 😋\nRecebeu certinho?', 'order_delivered', ha=timedelta(minutes=3))
        self._robo(FECHO_DO_AGRADECIMENTO, source='unified_handler', ha=timedelta(minutes=2))
        resposta = self._cliente('🙏')
        self.assertEqual(resposta.source, ResponseSource.SUPPRESSED)

    def test_reacao_do_painel_depois_do_aviso_nao_esconde_o_aviso(self):
        self._robo('Oii! Seu pedido saiu pra entrega 🫶', 'order_out_for_delivery', ha=timedelta(minutes=2))
        self._robo('', source='', message_type='reaction')
        self.assertEqual(self._cliente('ok').source, ResponseSource.SUPPRESSED)

    def test_pergunta_depois_do_aviso_segue_o_caminho_normal(self):
        self._robo('Oii! Seu pedido já está sendo preparado 😋', 'order_preparing')
        resposta = self._cliente('Já saiu para entrega?')
        self.assertIsNotNone(resposta)
        self.assertNotEqual(resposta.source, ResponseSource.SUPPRESSED)

    def test_sim_para_aviso_que_pergunta_continua_valendo(self):
        # "Quer o código aqui?" do Pix espera "sim": não é aviso de pedido.
        self._robo('Pix de *R$ 46,34* gerado 🫶\nQuer o código aqui ou prefere gerar um novo?',
                   'pix_generated', source='unified_template')
        resposta = self._cliente('sim')
        self.assertNotEqual(getattr(resposta, 'source', None), ResponseSource.SUPPRESSED)

    def test_ok_muito_depois_do_aviso_segue_o_caminho_normal(self):
        self._robo('Oii! Seu pedido já está sendo preparado 😋', 'order_preparing', ha=timedelta(hours=13))
        resposta = self._cliente('Ok')
        self.assertNotEqual(getattr(resposta, 'source', None), ResponseSource.SUPPRESSED)

    def test_ok_sem_aviso_antes_segue_o_caminho_normal(self):
        resposta = self._cliente('Ok')
        self.assertNotEqual(getattr(resposta, 'source', None), ResponseSource.SUPPRESSED)
