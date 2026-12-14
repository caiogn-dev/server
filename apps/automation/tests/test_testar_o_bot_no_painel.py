"""Painel › Ensinar o bot › Testar: conversa com o robô de verdade, em ensaio.

Dono em 14/12: "tinha tela de teste, mas você tirou do painel". Volta, mas sem
os riscos da antiga: nada é mandado no WhatsApp, nada é cobrado, e a conversa
de teste não aparece na caixa de entrada nem vira pedido.
"""
from unittest import mock

import requests
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.automation.models import CompanyProfile
from apps.conversations.models import Conversation
from apps.stores.models import Store
from apps.whatsapp.models import WhatsAppAccount

User = get_user_model()


def _rede_proibida(*args, **kwargs):
    raise AssertionError('o teste do painel tentou sair da máquina')


class TestarOBotNoPainelTest(APITestCase):
    def setUp(self):
        self.dono = User.objects.create_user(username='dono-teste-bot', password='x', first_name='Caio')
        self.store = Store.objects.create(billing_exempt=True, name='Cê Saladas', slug='ce-testa', owner=self.dono)
        self.account = WhatsAppAccount.objects.create(
            name='CeTesta', phone_number_id='PHTESTA', waba_id='WTESTA', owner=self.dono,
        )
        self.store.whatsapp_account = self.account
        self.store.save(update_fields=['whatsapp_account'])
        profile = CompanyProfile.objects.get(store=self.store)
        profile.account = self.account
        CompanyProfile.objects.filter(account=self.account).exclude(pk=profile.pk).delete()
        profile.save()
        self.url = reverse('unified-process')
        patcher = mock.patch('requests.adapters.HTTPAdapter.send', side_effect=_rede_proibida)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _mandar(self, texto, **extra):
        self.client.force_authenticate(self.dono)
        return self.client.post(self.url, {
            'account_id': str(self.account.id), 'message': texto, 'use_llm': False, **extra,
        }, format='json')

    def test_responde_com_texto_e_botoes(self):
        r = self._mandar('boa tarde')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.data['content'])
        self.assertIsInstance(r.data['buttons'], list)

    def test_conversa_de_teste_nao_fica_gravada(self):
        antes = Conversation.objects.count()
        self._mandar('boa tarde')
        self._mandar('quero ver o cardápio')
        self.assertEqual(Conversation.objects.count(), antes)

    def test_nao_precisa_de_telefone(self):
        """A tela não pede número: quem testa é o dono, não um cliente."""
        r = self._mandar('oi')
        self.assertEqual(r.status_code, 200, r.content)

    def test_historico_e_refeito_antes_da_mensagem_nova(self):
        with mock.patch(
            'apps.automation.api.views.unified_views.LLMOrchestratorService.process_message',
            autospec=True,
        ) as processar:
            processar.return_value = mock.Mock(
                content='ok', source=mock.Mock(value='handler'), buttons=None,
                interactive_data=None, interactive_type=None, metadata={},
            )
            self._mandar('e agora?', historico=['oi', 'quero o cardápio'])
        self.assertEqual([c.args[1] for c in processar.call_args_list], ['oi', 'quero o cardápio', 'e agora?'])

    def test_conta_de_outra_loja_nao_responde(self):
        intruso = User.objects.create_user(username='intruso-teste-bot', password='x')
        self.client.force_authenticate(intruso)
        r = self.client.post(self.url, {'account_id': str(self.account.id), 'message': 'oi'}, format='json')
        self.assertEqual(r.status_code, 404)

    def test_mensagem_mandada_no_meio_aparece_na_tela(self):
        """Fluxo do Pix manda o resumo direto pelo WhatsApp antes do código: no
        ensaio ele não sai, mas aparece na conversa de teste, na ordem."""
        def responde_com_envio_no_meio(servico, texto, **kwargs):
            requests.post('https://graph.facebook.com/v21.0/PHTESTA/messages', json={
                'type': 'text', 'text': {'body': 'Pedido #1 recebido!'},
            }, timeout=5)
            return mock.Mock(content='CODIGO-PIX', source=mock.Mock(value='handler'), buttons=None,
                             interactive_data=None, interactive_type=None, metadata={})

        with mock.patch(
            'apps.automation.api.views.unified_views.LLMOrchestratorService.process_message',
            autospec=True, side_effect=responde_com_envio_no_meio,
        ):
            r = self._mandar('finalizar')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.data['enviados'], ['Pedido #1 recebido!'])
        self.assertEqual(r.data['content'], 'CODIGO-PIX')

    def test_pela_loja_acha_o_whatsapp_dela(self):
        self.client.force_authenticate(self.dono)
        r = self.client.post(self.url, {'store_id': str(self.store.id), 'message': 'oi', 'use_llm': False}, format='json')
        self.assertEqual(r.status_code, 200, r.content)

    def test_loja_de_outro_dono_nao_responde(self):
        intruso = User.objects.create_user(username='intruso-loja-bot', password='x')
        self.client.force_authenticate(intruso)
        r = self.client.post(self.url, {'store_id': str(self.store.id), 'message': 'oi'}, format='json')
        self.assertEqual(r.status_code, 404)

    def test_toque_no_botao_chega_como_no_whatsapp(self):
        with mock.patch(
            'apps.automation.api.views.unified_views.LLMOrchestratorService.process_message',
            autospec=True,
        ) as processar:
            processar.return_value = None
            r = self._mandar('📋 Cardápio', botao={'id': 'view_menu', 'title': '📋 Cardápio'},
                             historico=[{'texto': 'oi'}, {'texto': '🔁 Repetir pedido', 'botao': {'id': 'repeat_order', 'title': '🔁 Repetir pedido'}}])
        toques = [c.kwargs.get('interactive_reply') for c in processar.call_args_list]
        self.assertEqual(toques, [
            None,
            {'type': 'button_reply', 'id': 'repeat_order', 'title': '🔁 Repetir pedido'},
            {'type': 'button_reply', 'id': 'view_menu', 'title': '📋 Cardápio'},
        ])
        self.assertEqual(r.data['source'], 'silencio')
        self.assertEqual(r.data['content'], '')

    def test_catalogo_mostra_o_botao_que_o_whatsapp_desenha(self):
        with mock.patch(
            'apps.automation.api.views.unified_views.LLMOrchestratorService.process_message',
            autospec=True,
        ) as processar:
            processar.return_value = mock.Mock(
                content='Aqui está nosso cardápio', source=mock.Mock(value='handler'), buttons=None,
                interactive_type='catalog_message', interactive_data={'body': 'Aqui está nosso cardápio'}, metadata={},
            )
            r = self._mandar('cardápio')
        self.assertEqual(r.data['acao'], 'Ver catálogo')

    def test_lista_mostra_o_rotulo_dela(self):
        with mock.patch(
            'apps.automation.api.views.unified_views.LLMOrchestratorService.process_message',
            autospec=True,
        ) as processar:
            processar.return_value = mock.Mock(
                content='Escolha', source=mock.Mock(value='handler'), buttons=None,
                interactive_type='list', interactive_data={'body': 'Escolha', 'button': 'Ver categorias', 'sections': []},
                metadata={},
            )
            r = self._mandar('cardápio')
        self.assertEqual(r.data['acao'], 'Ver categorias')
