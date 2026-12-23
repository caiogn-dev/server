"""Voz do Dex no Direct do Instagram (22/12).

Antes: o áudio chegava com `content=''` e o agente era chamado com texto vazio
— respondia qualquer coisa a uma pergunta que ninguém leu. Agora:
- o áudio é transcrito (ElevenLabs Scribe) e o agente recebe o que foi dito;
- sem transcrição, o agente NÃO é chamado: a conversa fica pendente para o
  atendente ouvir;
- quem mandou áudio ouve a resposta, se a loja do dono da conta ligou a voz
  (`metadata.atendimento.voz = 'ligado'`); qualquer falha → resposta escrita.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.agents.models import Agent
from apps.instagram.models import (
    InstagramAccount, InstagramConversation, InstagramMessage,
)
from apps.stores.models import Store

VOZ = 'apps.whatsapp.services.voz_do_dex'
DIRECT = 'apps.instagram.services.instagram_direct_service.InstagramDirectService'


class DexFalaNoDirectTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='ig-voz', email='ig-voz@example.com', password='pass',
        )
        self.loja = Store.objects.create(
            name='Loja Voz', slug='loja-voz', owner=self.user,
            metadata={'atendimento': {'voz': 'ligado'}},
        )
        agente = Agent.objects.create(name='Dex', status=Agent.AgentStatus.ACTIVE)
        self.conta = InstagramAccount.objects.create(
            user=self.user, username='loja', instagram_business_id='ig-voz-1',
            access_token='token', is_active=True, auto_response_enabled=True,
            default_agent=agente,
        )
        self.conversa = InstagramConversation.objects.create(
            account=self.conta, participant_id='ig-cli-1',
            participant_username='cliente', unread_count=0,
        )

    def _mensagem(self, tipo='AUDIO', texto=''):
        return InstagramMessage.objects.create(
            conversation=self.conversa, message_type=tipo, content=texto,
            media_url='https://lookaside.fbsbx.com/ig_messaging_cdn/?asset_id=1' if tipo == 'AUDIO' else None,
            is_from_business=False,
        )

    def _rodar(self, msg, transcricao='quero uma caesar', resposta='Sai em 30 minutos!',
               audio=b'RIFF-wav', voz_falha=None):
        from apps.instagram.tasks import process_instagram_dm

        with patch(f'{VOZ}._baixar', return_value=b'mp4') as baixar, \
                patch(f'{VOZ}.ouvir', return_value=transcricao) as ouvir, \
                patch(f'{VOZ}.jeito_de_falar', side_effect=lambda t: t), \
                patch(f'{VOZ}.falar', return_value=audio) as falar, \
                patch(f'{VOZ}._publicar', return_value='https://api.pastita.com.br/media/instagram/dex/a.wav') as publicar, \
                patch('apps.agents.services.AgentService.get_agent_response',
                      return_value={'response': resposta}) as agente, \
                patch(f'{DIRECT}.send_text_message') as escrito, \
                patch(f'{DIRECT}.send_voice_message', side_effect=voz_falha) as voz:
            process_instagram_dm(str(msg.id))
        return {'baixar': baixar, 'ouvir': ouvir, 'falar': falar, 'publicar': publicar,
                'agente': agente, 'escrito': escrito, 'voz': voz}

    def test_audio_transcrito_vai_para_o_agente(self):
        msg = self._mensagem()
        r = self._rodar(msg)
        self.assertEqual(r['agente'].call_args.kwargs['message'], 'quero uma caesar')
        msg.refresh_from_db()
        self.assertEqual(msg.content, 'quero uma caesar', 'o atendente lê o que foi dito no inbox')

    def test_sem_transcricao_nao_chama_o_agente_e_fica_pendente(self):
        r = self._rodar(self._mensagem(), transcricao='')
        r['agente'].assert_not_called()
        r['escrito'].assert_not_called()
        r['voz'].assert_not_called()
        self.conversa.refresh_from_db()
        self.assertGreater(self.conversa.unread_count, 0)

    def test_loja_ligada_responde_audio_com_audio(self):
        r = self._rodar(self._mensagem())
        r['falar'].assert_called_once()
        self.assertEqual(r['falar'].call_args.kwargs.get('formato'), 'wav')
        r['voz'].assert_called_once_with(
            str(self.conversa.id), 'https://api.pastita.com.br/media/instagram/dex/a.wav',
        )
        r['escrito'].assert_not_called()

    def test_loja_desligada_responde_escrito(self):
        self.loja.metadata = {}
        self.loja.save(update_fields=['metadata'])
        r = self._rodar(self._mensagem())
        r['falar'].assert_not_called()
        r['escrito'].assert_called_once()

    def test_texto_recebe_texto_mesmo_com_a_loja_ligada(self):
        r = self._rodar(self._mensagem(tipo='TEXT', texto='oi, tem salada?'))
        r['ouvir'].assert_not_called()
        r['falar'].assert_not_called()
        self.assertEqual(r['agente'].call_args.kwargs['message'], 'oi, tem salada?')
        r['escrito'].assert_called_once()

    def test_falha_na_voz_responde_escrito(self):
        r = self._rodar(self._mensagem(), voz_falha=RuntimeError('Meta recusou'))
        r['escrito'].assert_called_once()
        self.assertIn('Sai em 30 minutos!', r['escrito'].call_args[0])

    def test_link_vai_escrito(self):
        r = self._rodar(self._mensagem(), resposta='Peça aqui: https://cardapidex.com.br/ce-saladas')
        r['falar'].assert_not_called()
        r['escrito'].assert_called_once()
