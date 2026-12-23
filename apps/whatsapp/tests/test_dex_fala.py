"""O Dex fala: quem manda ÁUDIO recebe a resposta em nota de voz (ElevenLabs).

22/12, dono: "vamos usar o atendimento de áudio do Dex, via Instagram e
WhatsApp… deixe pronto por enquanto". O robô já OUVE (Whisper na NVIDIA, 23/11);
faltava FALAR. Nasce desligado: só fala a loja com `metadata.atendimento.voz =
'ligado'` e com a chave da ElevenLabs no .env.

Regras:
- espelha o cliente: só responde em voz quando a mensagem respondida é áudio;
- só o que cabe em voz: link, PIX copia-e-cola, lista e texto longo vão
  escritos (ninguém copia um link de um áudio);
- nunca perde a resposta: qualquer falha (sem chave, ElevenLabs fora, upload
  recusado) devolve False e o texto sai como antes.
"""
import wave
import io
from unittest import mock

from django.test import SimpleTestCase, override_settings

from apps.whatsapp.services import voz_do_dex


class _Resposta:
    def __init__(self, status=200, conteudo=b'', json=None):
        self.status_code = status
        self.content = conteudo
        self._json = json or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f'HTTP {self.status_code}')

    def json(self):
        return self._json


class TextoFaladoTest(SimpleTestCase):
    def test_reais_viram_palavras(self):
        # 23/12: "30 e 75", como a gente fala (ver test_dex_fala_natural).
        self.assertEqual(voz_do_dex.texto_falado('Fica R$ 32,90.'), 'Fica 32 e 90.')
        self.assertEqual(voz_do_dex.texto_falado('Entrega R$\u00a08,00'), 'Entrega 8 reais')
        self.assertEqual(voz_do_dex.texto_falado('R$ 1,50'), '1 e 50')
        self.assertEqual(voz_do_dex.texto_falado('R$ 0,50'), '50 centavos')
        self.assertEqual(voz_do_dex.texto_falado('R$ 1.234,00'), '1234 reais')

    def test_tira_emoji_e_marcacao_do_whatsapp(self):
        self.assertEqual(
            voz_do_dex.texto_falado('Oi! 😊 Sua *salada* fica _pronta_ já 🥗👍🏽'),
            'Oi! Sua salada fica pronta já',
        )


class CabeEmVozTest(SimpleTestCase):
    def test_conversa_curta_cabe(self):
        self.assertTrue(voz_do_dex.cabe_em_voz('Claro! Sua salada sai em 30 minutos, tá?'))

    def test_link_pix_lista_e_texto_longo_vao_escritos(self):
        self.assertFalse(voz_do_dex.cabe_em_voz('Peça aqui: https://cardapidex.com.br/ce-saladas'))
        self.assertFalse(voz_do_dex.cabe_em_voz('PIX: 00020126580014br.gov.bcb.pix0136abc'))
        self.assertFalse(voz_do_dex.cabe_em_voz('Temos:\n- Caesar\n- Grega\n- Tropical'))
        self.assertFalse(voz_do_dex.cabe_em_voz('a' * 601))
        self.assertFalse(voz_do_dex.cabe_em_voz(''))


class LojaFalaTest(SimpleTestCase):
    def test_nasce_desligado(self):
        loja = mock.Mock(metadata={})
        self.assertFalse(voz_do_dex.loja_fala(loja))
        self.assertFalse(voz_do_dex.loja_fala(None))

    def test_liga_pela_metadata(self):
        self.assertTrue(voz_do_dex.loja_fala(mock.Mock(metadata={'atendimento': {'voz': 'ligado'}})))
        self.assertFalse(voz_do_dex.loja_fala(mock.Mock(metadata={'atendimento': {'voz': 'sim'}})))

    @override_settings(ELEVENLABS_VOZ_DO_DEX='voz-padrao')
    def test_voz_da_loja_ou_a_padrao(self):
        self.assertEqual(voz_do_dex.voz_da_loja(mock.Mock(metadata={})), 'voz-padrao')
        self.assertEqual(
            voz_do_dex.voz_da_loja(mock.Mock(metadata={'atendimento': {'voz_id': 'outra'}})), 'outra',
        )


@override_settings(ELEVENLABS_API_KEY='chave-teste', ELEVENLABS_VOZ_DO_DEX='voz-1',
                   ELEVENLABS_MODELO='eleven_flash_v2_5')
class FalarTest(SimpleTestCase):
    def test_pede_ogg_opus_com_o_texto_falado(self):
        with mock.patch.object(voz_do_dex.requests, 'post', return_value=_Resposta(conteudo=b'OggS...')) as post:
            audio = voz_do_dex.falar('Fica R$ 8,00 😊')
        self.assertEqual(audio, b'OggS...')
        url = post.call_args.args[0]
        self.assertIn('/text-to-speech/voz-1', url)
        self.assertEqual(post.call_args.kwargs['params'], {'output_format': 'opus_48000_64'})
        self.assertEqual(post.call_args.kwargs['headers']['xi-api-key'], 'chave-teste')
        corpo = post.call_args.kwargs['json']
        self.assertEqual(corpo['text'], 'Fica 8 reais')
        self.assertEqual(corpo['model_id'], 'eleven_flash_v2_5')
        self.assertEqual(corpo['language_code'], 'pt')
        self.assertTrue(post.call_args.kwargs['timeout'])

    def test_modelo_sem_idioma_forcado_nao_manda_language_code(self):
        with override_settings(ELEVENLABS_MODELO='eleven_multilingual_v2'), \
                mock.patch.object(voz_do_dex.requests, 'post', return_value=_Resposta(conteudo=b'OggS')) as post:
            voz_do_dex.falar('Oi')
        self.assertNotIn('language_code', post.call_args.kwargs['json'])

    def test_sem_chave_nao_chama_ninguem(self):
        with override_settings(ELEVENLABS_API_KEY=''), mock.patch.object(voz_do_dex.requests, 'post') as post:
            self.assertEqual(voz_do_dex.falar('Oi'), b'')
        post.assert_not_called()

    def test_falha_ou_formato_errado_devolvem_vazio(self):
        with mock.patch.object(voz_do_dex.requests, 'post', side_effect=TimeoutError('lento')):
            self.assertEqual(voz_do_dex.falar('Oi'), b'')
        with mock.patch.object(voz_do_dex.requests, 'post', return_value=_Resposta(status=401)):
            self.assertEqual(voz_do_dex.falar('Oi'), b'')
        # O WhatsApp só aceita nota de voz em OGG/Opus: MP3 por engano não sai.
        with mock.patch.object(voz_do_dex.requests, 'post', return_value=_Resposta(conteudo=b'ID3mp3')):
            self.assertEqual(voz_do_dex.falar('Oi'), b'')

    def test_wav_para_o_instagram(self):
        pcm = b'\x00\x01' * 2400
        with mock.patch.object(voz_do_dex.requests, 'post', return_value=_Resposta(conteudo=pcm)) as post:
            audio = voz_do_dex.falar('Oi', formato='wav')
        self.assertEqual(post.call_args.kwargs['params'], {'output_format': 'pcm_24000'})
        with wave.open(io.BytesIO(audio)) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 24000))
            self.assertEqual(w.readframes(w.getnframes()), pcm)


@override_settings(ELEVENLABS_API_KEY='chave-teste', ELEVENLABS_MODELO_STT='scribe_v1')
class OuvirTest(SimpleTestCase):
    def test_transcreve_pelo_scribe(self):
        with mock.patch.object(voz_do_dex.requests, 'post',
                               return_value=_Resposta(json={'text': ' Quero uma Caesar '})) as post:
            self.assertEqual(voz_do_dex.ouvir(b'mp4', 'audio.mp4'), 'Quero uma Caesar')
        self.assertIn('/speech-to-text', post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs['data']['model_id'], 'scribe_v1')
        self.assertEqual(post.call_args.kwargs['files']['file'][0], 'audio.mp4')

    def test_falha_vira_vazio(self):
        with mock.patch.object(voz_do_dex.requests, 'post', side_effect=OSError('rede')):
            self.assertEqual(voz_do_dex.ouvir(b'x'), '')
        with override_settings(ELEVENLABS_API_KEY=''):
            self.assertEqual(voz_do_dex.ouvir(b'x'), '')


class ResponderEmVozTest(SimpleTestCase):
    """O gancho do WhatsApp: decide, gera, sobe e manda — ou devolve False."""

    def _entrada(self, tipo='audio', voz='ligado'):
        # Igual à conta de verdade: NÃO tem `.store`; a loja fica no perfil.
        # Com `mock.Mock(store=loja)` o teste passava e, no ar (23/12), a voz
        # nunca achava a loja: a Wanny mandou áudio e a resposta saiu escrita.
        loja = mock.Mock(metadata={'atendimento': {'voz': voz}})
        conta = mock.Mock(spec=['company_profile'], company_profile=mock.Mock(store=loja))
        return mock.Mock(message_type=tipo, account=conta)

    def test_conta_de_verdade_chega_na_loja_pelo_perfil(self):
        from apps.automation.models import CompanyProfile
        from apps.whatsapp.models import WhatsAppAccount
        self.assertFalse(hasattr(WhatsAppAccount, 'store'))
        WhatsAppAccount._meta.get_field('company_profile')
        CompanyProfile._meta.get_field('store')

    def test_conta_sem_perfil_vai_escrito(self):
        entrada = mock.Mock(message_type='audio', account=mock.Mock(spec=[]))
        ok, falar, _, _ = self._rodar(entrada)
        self.assertFalse(ok)
        falar.assert_not_called()

    def _rodar(self, entrada, texto='Sai em 30 minutos!', audio=b'OggS-voz', upload={'id': 'mid-1'}):
        from apps.whatsapp.models import Message
        filtro = mock.Mock()
        filtro.select_related.return_value.first.return_value = entrada
        enviado = mock.Mock(content={}, id='m1')
        with mock.patch.object(Message.objects, 'filter', return_value=filtro), \
                mock.patch.object(voz_do_dex, 'jeito_de_falar', side_effect=lambda t: t), \
                mock.patch.object(voz_do_dex, 'falar', return_value=audio) as falar, \
                mock.patch.object(voz_do_dex, 'WhatsAppAPIService') as api, \
                mock.patch.object(voz_do_dex, 'MessageService') as servico, \
                mock.patch.object(voz_do_dex, '_guardar_para_o_inbox'):
            api.return_value.upload_media.return_value = upload
            servico.return_value.send_audio.return_value = enviado
            ok = voz_do_dex.responder_em_voz('acc', '+5563999', texto, 'wamid.1', {'source': 'x'})
        return ok, falar, api, servico

    def test_cliente_mandou_audio_e_loja_ligada_sai_nota_de_voz(self):
        ok, falar, api, servico = self._rodar(self._entrada())
        self.assertTrue(ok)
        api.return_value.upload_media.assert_called_once_with(b'OggS-voz', 'audio/ogg', 'dex.ogg')
        kw = servico.return_value.send_audio.call_args.kwargs
        self.assertEqual(kw['audio_id'], 'mid-1')
        self.assertEqual(kw['reply_to'], 'wamid.1')
        self.assertTrue(kw['voice'])
        self.assertEqual(kw['text_body'], 'Sai em 30 minutos!')

    def test_cliente_escreveu_resposta_escrita(self):
        ok, falar, *_ = self._rodar(self._entrada(tipo='text'))
        self.assertFalse(ok)
        falar.assert_not_called()

    def test_loja_desligada_resposta_escrita(self):
        ok, falar, *_ = self._rodar(self._entrada(voz='desligado'))
        self.assertFalse(ok)
        falar.assert_not_called()

    def test_link_vai_escrito_mesmo_para_audio(self):
        ok, falar, *_ = self._rodar(self._entrada(), texto='Pague aqui: https://mpago.la/x')
        self.assertFalse(ok)
        falar.assert_not_called()

    def test_elevenlabs_fora_ou_upload_recusado_resposta_escrita(self):
        self.assertFalse(self._rodar(self._entrada(), audio=b'')[0])
        self.assertFalse(self._rodar(self._entrada(), upload={})[0])

    def test_envio_recusado_pela_meta_resposta_escrita(self):
        from apps.whatsapp.models import Message
        filtro = mock.Mock()
        filtro.select_related.return_value.first.return_value = self._entrada()
        with mock.patch.object(Message.objects, 'filter', return_value=filtro), \
                mock.patch.object(voz_do_dex, 'jeito_de_falar', side_effect=lambda t: t), \
                mock.patch.object(voz_do_dex, 'falar', return_value=b'OggS'), \
                mock.patch.object(voz_do_dex, 'WhatsAppAPIService') as api, \
                mock.patch.object(voz_do_dex, 'MessageService') as servico:
            api.return_value.upload_media.return_value = {'id': 'm'}
            servico.return_value.send_audio.side_effect = RuntimeError('131053')
            self.assertFalse(voz_do_dex.responder_em_voz('acc', '+55', 'Oi!', 'wamid.1', {}))


class EnvioDaNotaDeVozTest(SimpleTestCase):
    def test_api_marca_voice_true(self):
        from apps.whatsapp.services.whatsapp_api_service import WhatsAppAPIService
        api = WhatsAppAPIService.__new__(WhatsAppAPIService)
        api.phone_number_id = '123'
        with mock.patch.object(WhatsAppAPIService, '_make_request', return_value={}) as req:
            api.send_audio(to='+55', audio_id='mid', voice=True)
        self.assertEqual(req.call_args.kwargs['data']['audio'], {'id': 'mid', 'voice': True})

    def test_sem_voice_o_payload_fica_como_era(self):
        from apps.whatsapp.services.whatsapp_api_service import WhatsAppAPIService
        api = WhatsAppAPIService.__new__(WhatsAppAPIService)
        api.phone_number_id = '123'
        with mock.patch.object(WhatsAppAPIService, '_make_request', return_value={}) as req:
            api.send_audio(to='+55', audio_id='mid')
        self.assertEqual(req.call_args.kwargs['data']['audio'], {'id': 'mid'})


# ── O gancho no envio do robô ─────────────────────────────────────────────

import pytest  # noqa: E402

CONTA = '00000000-0000-0000-0000-000000000000'


def _enviar(voz_saiu):
    from apps.whatsapp import tasks
    with mock.patch('apps.whatsapp.services.MessageService') as servico, \
            mock.patch('time.sleep'), \
            mock.patch('apps.whatsapp.services.voz_do_dex.responder_em_voz', return_value=voz_saiu) as voz, \
            mock.patch.object(tasks, '_atendente_assumiu_depois_da_mensagem', return_value=False), \
            mock.patch.object(tasks, 'acquire_lock', return_value=True):
        tasks.send_agent_response(
            account_id=CONTA, to='5563999999999', response_text='Oii!\n\nSai em 30 minutos 🫶',
            reply_to='wamid.AUDIO', response_source='unified_llm',
        )
    return voz, servico.return_value.send_text_message


@pytest.mark.django_db
def test_resposta_saiu_em_voz_nao_repete_escrita():
    voz, texto = _enviar(voz_saiu=True)
    voz.assert_called_once_with(
        CONTA, '+5563999999999', 'Oii!\n\nSai em 30 minutos 🫶', 'wamid.AUDIO', {'source': 'unified_llm'},
    )
    texto.assert_not_called()


@pytest.mark.django_db
def test_sem_voz_sai_escrita_em_baloes_como_antes():
    voz, texto = _enviar(voz_saiu=False)
    voz.assert_called_once()
    assert [c.kwargs['text'] for c in texto.call_args_list] == ['Oii!', 'Sai em 30 minutos 🫶']
