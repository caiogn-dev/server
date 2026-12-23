"""A fala do Dex soa como gente, em TODO o atendimento — não só na promoção.

23/12, dono, ouvindo a primeira nota de voz ("R$ 30,75 (de R$ 44,99)" lido como
"30 reais e 75 centavos, de 44 reais e 99 centavos"): "ficou muito
robotizado… não precisa falar desse jeito tão certinho… tipo ah hoje é nossa
promoção é almôndega ela tá saindo por 30 e 75… cria aí umas regrinhas para
fala… não é só sobre a promoção do dia, é o atendimento no geral".

Duas camadas:
- REGRAS fixas (texto_falado): dinheiro como se fala, preço antigo some, hora,
  porcentagem, abreviação, CAIXA ALTA, parênteses, quebras de linha e um
  punhado de formalidades ("deseja" → "quer", "está" → "tá", "para" → "pra").
  Valem sempre, até quando a IA falha.
- JEITO DE FALAR (IA da NVIDIA): reescreve como áudio de WhatsApp. Só vale se
  mantiver EXATAMENTE os mesmos números — preço, prazo, horário e número do
  pedido não podem sumir nem ser inventados. Senão, ficam as regras.
"""
from unittest import mock

from django.test import SimpleTestCase, override_settings

from apps.whatsapp.services import voz_do_dex

falado = voz_do_dex.texto_falado


class DinheiroComoSeFalaTest(SimpleTestCase):
    def test_preco_com_centavos_e_como_a_gente_fala(self):
        self.assertEqual(falado('Fica R$ 30,75.'), 'Fica 30 e 75.')
        self.assertEqual(falado('R$ 1,50'), '1 e 50')

    def test_preco_redondo_e_centavos_sozinhos(self):
        self.assertEqual(falado('Entrega R$\u00a08,00'), 'Entrega 8 reais')
        self.assertEqual(falado('R$ 1,00'), '1 real')
        self.assertEqual(falado('R$ 0,50'), '50 centavos')
        self.assertEqual(falado('R$ 1.234,00'), '1234 reais')
        self.assertEqual(falado('R$ 30,05'), '30 reais e 5 centavos')

    def test_preco_antigo_nao_e_falado(self):
        self.assertEqual(
            falado('Almôndega Premium em promoção: R$ 30,75 (de R$ 44,99).'),
            'Almôndega Premium em promoção, 30 e 75.',
        )
        self.assertNotIn('44', falado('De ~R$ 44,99~ por R$ 30,75'))
        self.assertEqual(falado('de R$ 44,99 por R$ 30,75'), 'por 30 e 75')


class AtendimentoNoGeralTest(SimpleTestCase):
    def test_pedido_confirmado_com_prazo(self):
        self.assertEqual(
            falado('Seu pedido #1234 foi confirmado! ✅\nPrevisão de entrega: 40-50 min.'),
            'Seu pedido número 1234 foi confirmado! Previsão de entrega, 40 a 50 minutos.',
        )

    def test_horario_de_funcionamento(self):
        self.assertEqual(
            falado('Funcionamos de segunda a sábado, das 10h às 15h.'),
            'Funcionamos de segunda a sábado, das 10 horas às 15 horas.',
        )
        self.assertEqual(falado('Sai às 18h30'), 'Sai às 18 e 30')
        self.assertEqual(falado('Abre às 11:00 e fecha 14:30'), 'Abre às 11 horas e fecha 14 e 30')
        self.assertEqual(falado('Fica pronto em 1h'), 'Fica pronto em 1 hora')

    def test_porcentagem_distancia_e_abreviacoes(self):
        self.assertEqual(falado('Cupom de 10% de desconto'), 'Cupom de 10 por cento de desconto')
        self.assertEqual(falado('Fica a 3km da loja'), 'Fica a 3 quilômetros da loja')
        self.assertEqual(falado('Caesar c/ frango s/ cebola'), 'Caesar com frango sem cebola')
        self.assertEqual(falado('vc quer p/ hoje?'), 'você quer pra hoje?')

    def test_caixa_alta_nao_e_soletrada(self):
        self.assertEqual(falado('SALADA CAESAR saindo! Paga no PIX'), 'Salada Caesar saindo! Paga no pix')

    def test_parenteses_viram_pausa(self):
        self.assertEqual(falado('Vai a Caesar (sem croutons) hoje.'), 'Vai a Caesar, sem croutons, hoje.')

    def test_quebras_de_linha_e_itens_curtos_viram_frases(self):
        self.assertEqual(falado('Oi!\n\nTudo certo por aqui'), 'Oi! Tudo certo por aqui')
        self.assertEqual(falado('Pode ser:\n- Caesar\n- Tropical'), 'Pode ser, Caesar. Tropical')

    def test_tira_o_tom_de_formulario(self):
        self.assertEqual(falado('Deseja incluir no seu pedido?'), 'Quer colocar no seu pedido?')
        self.assertEqual(falado('Você gostaria de retirar?'), 'Você quer retirar?')
        self.assertEqual(falado('Seu pedido está pronto para retirada.'), 'Seu pedido tá pronto pra retirada.')
        self.assertEqual(falado('A entrega para o seu endereço e para a Vila'), 'A entrega pro seu endereço e pra Vila')

    def test_emoji_e_marcacao_continuam_fora(self):
        self.assertEqual(
            falado('Oi! 😊 Sua *salada* fica _pronta_ já 🥗👍🏽'),
            'Oi! Sua salada fica pronta já',
        )


def _ia(conteudo=None, status=200, erro=None):
    resposta = mock.Mock(ok=status < 400, status_code=status)
    resposta.json.return_value = {'choices': [{'message': {'content': conteudo}}]}
    if erro:
        return mock.patch.object(voz_do_dex.requests, 'post', side_effect=erro)
    return mock.patch.object(voz_do_dex.requests, 'post', return_value=resposta)


@override_settings(NVIDIA_API_KEY='chave-nvidia')
class JeitoDeFalarTest(SimpleTestCase):
    PROMO = 'Hoje tem Almôndega Premium em promoção: R$ 30,75 (de R$ 44,99). Quer incluir no seu pedido?'

    def test_a_ia_reescreve_como_audio_de_whatsapp(self):
        natural = 'Ah, hoje a promoção é a Almôndega Premium, tá saindo por 30 e 75! Quer que eu coloque no pedido?'
        with _ia(natural) as post:
            self.assertEqual(voz_do_dex.jeito_de_falar(self.PROMO), natural)
        corpo = post.call_args.kwargs['json']
        regras = corpo['messages'][0]['content']
        self.assertEqual(corpo['messages'][0]['role'], 'system')
        # As regras são do atendimento inteiro, não da promoção.
        for situacao in ('pedido', 'endereço', 'horário'):
            self.assertIn(situacao, regras)
        # A IA recebe o texto já limpo: sem o preço antigo para ler por engano.
        self.assertNotIn('44', corpo['messages'][1]['content'])
        # Sem pergunta inventada e sem bordão repetido (medido no ar, 23/12).
        self.assertIn('Não acrescente pergunta', regras)
        self.assertIn('evite "Opa"', regras)
        self.assertEqual(corpo['chat_template_kwargs'], {'enable_thinking': False})
        self.assertTrue(post.call_args.kwargs['timeout'])

    def test_fala_da_ia_passa_pelas_regras_e_perde_as_aspas(self):
        with _ia('"Opa! Fica R$ 30,75, beleza? 😄"'):
            self.assertEqual(voz_do_dex.jeito_de_falar('O total fica R$ 30,75.'), 'Opa! Fica 30 e 75, beleza?')

    def test_numero_inventado_ou_sumido_fica_com_as_regras(self):
        original = 'Seu pedido #1234 sai em 40 min.'
        with _ia('Seu pedido sai rapidinho, em uns 30 minutos!'):
            self.assertEqual(voz_do_dex.jeito_de_falar(original), 'Seu pedido número 1234 sai em 40 minutos.')
        with _ia('Opa, o pedido 1234 sai em uns 40 minutos, tá? Total 25 reais.'):
            self.assertEqual(voz_do_dex.jeito_de_falar(original), 'Seu pedido número 1234 sai em 40 minutos.')

    def test_link_ou_textao_da_ia_ficam_com_as_regras(self):
        with _ia('Olha o cardápio em cardapidex.com.br/ce-saladas!'):
            self.assertEqual(voz_do_dex.jeito_de_falar('Oi! Tudo bem?'), 'Oi! Tudo bem?')
        with _ia('Oi! ' + 'bla ' * 100):
            self.assertEqual(voz_do_dex.jeito_de_falar('Oi! Tudo bem?'), 'Oi! Tudo bem?')

    def test_ia_fora_lenta_ou_vazia_fica_com_as_regras(self):
        for contexto in (_ia(erro=TimeoutError('lenta')), _ia(status=503), _ia('')):
            with contexto:
                self.assertEqual(voz_do_dex.jeito_de_falar('Fica R$ 8,00.'), 'Fica 8 reais.')

    @override_settings(NVIDIA_API_KEY='')
    def test_sem_chave_nem_chama_a_ia(self):
        with _ia('x') as post:
            self.assertEqual(voz_do_dex.jeito_de_falar('Fica R$ 8,00.'), 'Fica 8 reais.')
        post.assert_not_called()


class VozMaisSoltaTest(SimpleTestCase):
    def _falar(self, loja=None, **kw):
        resposta = mock.Mock(status_code=200, content=b'OggS-voz')
        resposta.raise_for_status = mock.Mock()
        with override_settings(ELEVENLABS_API_KEY='k', ELEVENLABS_VOZ_DO_DEX='voz-1',
                               ELEVENLABS_MODELO='eleven_flash_v2_5'), \
                mock.patch.object(voz_do_dex.requests, 'post', return_value=resposta) as post:
            voz_do_dex.falar('Oi', modelo=voz_do_dex.modelo_da_loja(loja), **kw)
        return post.call_args.kwargs['json']

    def test_manda_ajuste_de_voz_menos_engessado(self):
        ajuste = self._falar()['voice_settings']
        self.assertLess(ajuste['stability'], 0.5)
        self.assertGreater(ajuste['style'], 0)
        self.assertTrue(ajuste['use_speaker_boost'])

    def test_modelo_por_loja_sem_recriar_container(self):
        loja = mock.Mock(metadata={'atendimento': {'voz': 'ligado', 'voz_modelo': 'eleven_multilingual_v2'}})
        corpo = self._falar(loja)
        self.assertEqual(corpo['model_id'], 'eleven_multilingual_v2')
        self.assertNotIn('language_code', corpo)
        self.assertEqual(self._falar()['model_id'], 'eleven_flash_v2_5')

    def test_v3_so_aceita_estabilidade_em_degraus(self):
        loja = mock.Mock(metadata={'atendimento': {'voz_modelo': 'eleven_v3'}})
        self.assertIn(self._falar(loja)['voice_settings']['stability'], (0.0, 0.5, 1.0))


class RespostaUsaOJeitoDeFalarTest(SimpleTestCase):
    def test_whatsapp_fala_e_guarda_no_inbox_o_texto_falado(self):
        from apps.whatsapp.models import Message
        loja = mock.Mock(metadata={'atendimento': {'voz': 'ligado', 'voz_modelo': 'eleven_multilingual_v2'}})
        conta = mock.Mock(spec=['company_profile'], company_profile=mock.Mock(store=loja))
        entrada = mock.Mock(message_type='audio', account=conta)
        filtro = mock.Mock()
        filtro.select_related.return_value.first.return_value = entrada
        with mock.patch.object(Message.objects, 'filter', return_value=filtro), \
                mock.patch.object(voz_do_dex, 'jeito_de_falar', return_value='Opa, sai em 30 minutos!') as jeito, \
                mock.patch.object(voz_do_dex, 'falar', return_value=b'OggS') as fala, \
                mock.patch.object(voz_do_dex, 'WhatsAppAPIService') as api, \
                mock.patch.object(voz_do_dex, 'MessageService') as servico, \
                mock.patch.object(voz_do_dex, '_guardar_para_o_inbox'):
            api.return_value.upload_media.return_value = {'id': 'mid'}
            servico.return_value.send_audio.return_value = mock.Mock()
            self.assertTrue(voz_do_dex.responder_em_voz('acc', '+55', 'Sai em 30 min.', 'wamid.1', {}))
        jeito.assert_called_once_with('Sai em 30 min.')
        self.assertEqual(fala.call_args.args[0], 'Opa, sai em 30 minutos!')
        self.assertEqual(fala.call_args.kwargs['modelo'], 'eleven_multilingual_v2')
        self.assertEqual(servico.return_value.send_audio.call_args.kwargs['text_body'], 'Opa, sai em 30 minutos!')

    def test_instagram_tambem_fala_natural(self):
        loja = mock.Mock(metadata={'atendimento': {'voz': 'ligado'}})
        direct = mock.Mock()
        with mock.patch.object(voz_do_dex, 'loja_do_instagram', return_value=loja), \
                mock.patch.object(voz_do_dex, 'jeito_de_falar', return_value='Opa!') as jeito, \
                mock.patch.object(voz_do_dex, 'falar', return_value=b'RIFF') as fala, \
                mock.patch.object(voz_do_dex, '_publicar', return_value='https://x/a.wav'):
            self.assertTrue(voz_do_dex.responder_em_voz_no_instagram(direct, 'c1', mock.Mock(), 'Oi.'))
        jeito.assert_called_once_with('Oi.')
        self.assertEqual(fala.call_args.args[0], 'Opa!')
