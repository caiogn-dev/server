"""O bot atende como o dono e só passa a conversa quando precisa (11/12).

Dono: "tirar essa saudação com botão de conversar com atendente", "quero que
o bot seja um atendente", "apenas se o cliente ficar muito puto mesmo".

- Saudação e "não entendi" sem botão de Atendente; botão só de cardápio.
- Cliente muito bravo → pede perdão no jeito do dono e passa para ele.
- "É robô?" → não mente: atendimento automático, e chama a equipe.
- Nenhuma resposta diz "Transferindo para atendimento humano".
"""
from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.automation.models import CompanyProfile
from apps.automation.services.unified_service import UnifiedService
from apps.conversations.models import Conversation
from apps.stores.models import Store
from apps.whatsapp.models import WhatsAppAccount

User = get_user_model()
PHONE = '5511975370000'


def _ids(resposta):
    botoes = (resposta.interactive_data or {}).get('buttons') or resposta.buttons or []
    return [b.get('id') for b in botoes]


class BotFalaComoODonoTest(TestCase):
    def setUp(self):
        owner = User.objects.create_user(username='dono-jeito', password='x')
        self.store = Store.objects.create(billing_exempt=True, name='Cê Saladas', slug='ce-jeito', owner=owner)
        self.account = WhatsAppAccount.objects.create(name='CeJeito', phone_number_id='PHJEITO', waba_id='WJEITO')
        self.store.whatsapp_account = self.account
        self.store.save(update_fields=['whatsapp_account'])
        profile = CompanyProfile.objects.get(store=self.store)
        profile.account = self.account
        CompanyProfile.objects.filter(account=self.account).exclude(pk=profile.pk).delete()
        profile.save()
        self.conversation = Conversation.objects.create(account=self.account, phone_number=PHONE, contact_name='Ana Paula')

    def _texto(self, texto, use_llm=False):
        self.conversation.refresh_from_db()
        return UnifiedService(self.account, self.conversation, use_llm=use_llm).process_message(texto)

    def _modo(self):
        self.conversation.refresh_from_db()
        return self.conversation.mode

    def test_saudacao_sem_botao_de_atendente(self):
        resposta = self._texto('boa tarde')
        self.assertNotIn('contact_support', _ids(resposta))
        self.assertNotIn('Bem-vindo', resposta.content)
        self.assertIn('Oi', resposta.content)

    def test_nao_entendeu_sem_botao_de_atendente(self):
        resposta = self._texto('xpto qwerty zzz')
        self.assertNotIn('contact_support', _ids(resposta))
        self.assertNotIn('👇', resposta.content or '')

    def test_muito_bravo_passa_para_o_dono_pedindo_perdao(self):
        from apps.handover.models import ConversationHandover
        resposta = self._texto('que absurdo, 2 horas esperando e nada!!! quero meu dinheiro de volta')
        self.assertEqual(self._modo(), Conversation.ConversationMode.HUMAN)
        self.assertIn('perdão', resposta.content.lower())
        self.assertNotIn('Transferindo', resposta.content)
        self.assertIn('bravo', ConversationHandover.objects.get(conversation=self.conversation).transfer_reason.lower())

    def test_so_demorando_fica_com_o_bot(self):
        self._texto('ta demorando?')
        self.assertEqual(self._modo(), Conversation.ConversationMode.AUTO)

    def test_pergunta_se_e_robo_nao_mente_e_chama_a_equipe(self):
        resposta = self._texto('é robô?')
        self.assertIn('automático', resposta.content)
        self.assertNotIn('sou humano', resposta.content.lower())
        self.assertEqual(self._modo(), Conversation.ConversationMode.HUMAN)

    def test_pediu_atendente_sem_transferindo(self):
        resposta = self._texto('quero falar com atendente')
        self.assertEqual(self._modo(), Conversation.ConversationMode.HUMAN)
        self.assertNotIn('Transferindo', resposta.content)
        self.assertNotIn('atendimento humano', resposta.content)


def test_motivos_novos_tem_codigo_na_fila():
    from apps.conversations.services import operacao_humana as op
    from apps.conversations.services.atendimento_humano import MOTIVOS
    assert op._codigo_pelo_texto(MOTIVOS['cliente_bravo']) == 'cliente_bravo'
    assert op._codigo_pelo_texto(MOTIVOS['perguntou_se_e_robo']) == 'perguntou_se_e_robo'


def test_muito_bravo_fura_a_fila_antes_da_reclamacao():
    from apps.conversations.services.fila_humana import ordenar_esperando
    fila = [
        {'id': 'reclamou', 'esperando_ha_segundos': 900, 'motivo': {'codigo': 'reclamacao'}},
        {'id': 'bravo', 'esperando_ha_segundos': 10, 'motivo': {'codigo': 'cliente_bravo'}},
    ]
    assert [i['id'] for i in ordenar_esperando(fila)] == ['bravo', 'reclamou']
