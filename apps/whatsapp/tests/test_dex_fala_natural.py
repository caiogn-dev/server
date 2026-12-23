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
        self.assertIn('nem pergunta que não estava lá', regras)
        self.assertIn('Opa', regras)
        self.assertEqual(corpo['chat_template_kwargs'], {'enable_thinking': False})
        self.assertTrue(post.call_args.kwargs['timeout'])

    def test_fala_da_ia_passa_pelas_regras_e_perde_as_aspas(self):
        with _ia('"Opa! Fica R$ 30,75, beleza? 😄"'):
            self.assertEqual(voz_do_dex.jeito_de_falar('O total fica R$ 30,75.'), 'Fica 30 e 75, beleza?')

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


@override_settings(NVIDIA_API_KEY='nvapi-teste')
class ViciosDaIANoTesteDaWannyTest(SimpleTestCase):
    """23/12, primeiros áudios da fala nova pra Wanny: a IA abriu com "Tá,
    então," e pôs no fim "Quer que eu coloque alguma no seu pedido?" — pergunta
    que a resposta escrita não fazia. E "350ml" saiu lido como está escrito."""

    BEBIDAS = ('Temos Coca-Cola 350ml e Schweppes 350ml, todas a R$ 10,00 '
               '(menos o Guaraná, que sai R$ 9,00).')

    def test_mililitro_e_litro_por_extenso(self):
        self.assertEqual(falado('Coca 350ml'), 'Coca 350 mililitros')
        self.assertEqual(falado('Suco 500 ml'), 'Suco 500 mililitros')
        self.assertEqual(falado('Guaraná 2L'), 'Guaraná 2 litros')
        self.assertEqual(falado('Água 1 litro'), 'Água 1 litro')

    def test_pergunta_inventada_no_fim_sai_e_o_resto_fica(self):
        ia = ('Tá, então, a gente tem Coca-Cola 350ml e Schweppes 350ml, todas a 10 reais, '
              'menos o Guaraná, que sai 9 reais. Quer que eu coloque alguma no seu pedido?')
        with _ia(ia):
            fala = voz_do_dex.jeito_de_falar(self.BEBIDAS)
        self.assertNotIn('?', fala)
        self.assertIn('a gente tem Coca-Cola 350 mililitros', fala)
        self.assertTrue(fala.endswith('sai 9 reais.'), fala)

    def test_nao_abre_com_ta(self):
        with _ia('Tá, então, a gente tem Coca-Cola 350ml e Schweppes 350ml, todas a 10 reais, '
                 'menos o Guaraná, que sai 9 reais.'):
            fala = voz_do_dex.jeito_de_falar(self.BEBIDAS)
        self.assertTrue(fala.startswith('Então, a gente tem'), fala)

    def test_tá_no_fim_nao_conta_como_pergunta_inventada(self):
        with _ia('Oba, pagamento recebido! Seu pedido já foi pra cozinha, tá?'):
            fala = voz_do_dex.jeito_de_falar('Recebemos seu pagamento! Seu pedido já foi para a cozinha.')
        self.assertEqual(fala, 'Oba, pagamento recebido! Seu pedido já foi pra cozinha, tá?')

    def test_pergunta_que_ja_existia_continua(self):
        with _ia('Ah, hoje a promoção é a Almôndega Premium, tá saindo por 30 e 75! Quer que eu coloque no seu pedido?'):
            fala = voz_do_dex.jeito_de_falar(
                'Hoje tem Almôndega Premium em promoção: R$ 30,75 (de R$ 44,99). Quer incluir no seu pedido?')
        self.assertTrue(fala.endswith('Quer que eu coloque no seu pedido?'), fala)

    def test_pergunta_inventada_no_meio_fica_com_as_regras(self):
        with _ia('Quer saber? A gente tem Coca-Cola 350ml e Schweppes 350ml, todas a 10 reais, '
                 'menos o Guaraná, que sai 9 reais.'):
            fala = voz_do_dex.jeito_de_falar(self.BEBIDAS)
        self.assertEqual(fala, falado(self.BEBIDAS))

    def test_regras_pedem_o_mesmo_cumprimento(self):
        self.assertIn('Bom dia', voz_do_dex.REGRAS_DE_FALA)
        self.assertNotIn('completinho?', voz_do_dex.REGRAS_DE_FALA)


@override_settings(NVIDIA_API_KEY='nvapi-teste')
class AudioCurtoTest(SimpleTestCase):
    """23/12, dono, ouvindo os áudios de teste: "muito texto… não precisa falar
    Coca-Cola Zero 350ml… é só falar temos refrigerante lata, coca, coca zero" e
    "FICA LONGO DEMAIS, FALANDO OS PREÇOS DE TODAS AS SALADAS".

    Lista pode perder os preços (nunca ganhar número). Total, número do pedido e
    prazo não somem. E fala longa demais não vira áudio: vai escrita."""

    SALADAS = ('Temos a Queridinha por R$ 24,99, a Especial Filé de Frango por R$ 39,99, '
               'a Almôndega Premium por R$ 44,99 e a Tilápia Suprema por R$ 46,99. Qual você prefere?')

    def test_lista_de_saladas_pode_sair_sem_os_precos(self):
        with _ia('Tem Queridinha, Frango, Almôndega e Tilápia, a partir de 24 e 99. Qual vai ser?'):
            fala = voz_do_dex.jeito_de_falar(self.SALADAS)
        self.assertEqual(fala, 'Tem Queridinha, Frango, Almôndega e Tilápia, a partir de 24 e 99. Qual vai ser?')

    def test_lista_nunca_ganha_numero(self):
        with _ia('Tem Queridinha e Frango, a partir de 19 e 99. Qual vai ser?'):
            fala = voz_do_dex.jeito_de_falar(self.SALADAS)
        self.assertEqual(fala, voz_do_dex.texto_falado(self.SALADAS))

    def test_total_e_numero_do_pedido_nao_somem(self):
        escrito = ('Pedido #4521: Queridinha R$ 24,99, Coca R$ 10,00, entrega R$ 8,00. '
                   'Total: R$ 42,99. Previsão 40 min.')
        with _ia('Pedido confirmado! Chega em uns 40 minutos.'):
            self.assertEqual(voz_do_dex.jeito_de_falar(escrito), voz_do_dex.texto_falado(escrito))
        with _ia('Pedido 4521 confirmado! Deu 42 e 99, chega em uns 40 minutos.'):
            self.assertEqual(voz_do_dex.jeito_de_falar(escrito),
                             'Pedido 4521 confirmado! Deu 42 e 99, chega em uns 40 minutos.')

    def test_preco_de_um_item_so_continua_obrigatorio(self):
        escrito = 'Hoje tem Almôndega Premium em promoção: R$ 30,75. Quer incluir no seu pedido?'
        with _ia('Hoje a promoção é a Almôndega Premium! Quer que eu coloque pra você?'):
            self.assertEqual(voz_do_dex.jeito_de_falar(escrito), voz_do_dex.texto_falado(escrito))

    def test_regras_mandam_resumir_lista_sem_preco_de_cada(self):
        regras = voz_do_dex.REGRAS_DE_FALA
        self.assertIn('a partir de', regras)
        self.assertNotIn('Caesar, 32 e 90', regras)

    def test_fala_longa_demais_vai_escrita(self):
        from apps.whatsapp.models import Message
        entrada = mock.Mock(message_type='audio')
        filtro = mock.Mock()
        filtro.select_related.return_value.first.return_value = entrada
        longa = 'Tem ' + ', '.join(f'salada {n}' for n in range(30)) + '.'
        with mock.patch.object(Message.objects, 'filter', return_value=filtro), \
                mock.patch.object(voz_do_dex, '_loja_da_conta', return_value=mock.Mock()), \
                mock.patch.object(voz_do_dex, 'loja_fala', return_value=True), \
                mock.patch.object(voz_do_dex, 'jeito_de_falar', return_value=longa), \
                mock.patch.object(voz_do_dex, 'falar') as fala:
            saiu = voz_do_dex.responder_em_voz('acc', '5563', 'texto curto', 'wamid.X', {})
        self.assertFalse(saiu)
        fala.assert_not_called()

    def test_fala_longa_no_instagram_tambem_vai_escrita(self):
        longa = 'Tem ' + ', '.join(f'salada {n}' for n in range(30)) + '.'
        with mock.patch.object(voz_do_dex, 'loja_do_instagram', return_value=mock.Mock()), \
                mock.patch.object(voz_do_dex, 'loja_fala', return_value=True), \
                mock.patch.object(voz_do_dex, 'jeito_de_falar', return_value=longa), \
                mock.patch.object(voz_do_dex, 'falar') as fala:
            self.assertFalse(voz_do_dex.responder_em_voz_no_instagram(mock.Mock(), 'c1', mock.Mock(), 'texto curto'))
        fala.assert_not_called()

    def test_voz_um_pouco_mais_rapida(self):
        self.assertEqual(voz_do_dex._ajuste_da_voz('eleven_flash_v2_5')['speed'], 1.08)
        self.assertEqual(voz_do_dex._ajuste_da_voz('eleven_v3_conversational'),
                         {'stability': 0.5, 'similarity_boost': 0.8, 'use_speaker_boost': True, 'speed': 1.08})


class ListaFaladaCurtaTest(SimpleTestCase):
    """A IA não obedece "lista grande, fale uns 3": cita as 7 saladas (23/12)."""

    def test_lista_longa_vira_tres_e_mais_no_cardapio(self):
        fala = ('Tem Queridinha, Basic Lombo, Especial Frango, Almôndega Premium, Tilápia Suprema, '
                'Magnífico Camarão e Salmão Sublime, a partir de 24 e 99.')
        self.assertEqual(
            voz_do_dex._lista_curta(fala),
            'Tem Queridinha, Basic Lombo, Especial Frango e mais umas no cardápio, a partir de 24 e 99.',
        )

    def test_quatro_itens_ficam(self):
        fala = 'Tem refri lata, Coca, Coca Zero, Schweppes e Guaraná Zero. Tudo 10 reais, só o Guaraná que é 9.'
        self.assertEqual(voz_do_dex._lista_curta(fala), fala)

    def test_frase_normal_com_virgulas_fica(self):
        fala = 'Pedido 4521 confirmado! Queridinha, Coca e entrega, total 42 e 99. Chega em 40 a 50 minutos.'
        self.assertEqual(voz_do_dex._lista_curta(fala), fala)

    @override_settings(NVIDIA_API_KEY='nvapi-teste')
    def test_jeito_de_falar_corta_a_lista(self):
        escrito = ('Nossas saladas: Queridinha R$ 24,99, Basic Lombo R$ 40,99, Especial Filé de Frango R$ 39,99, '
                   'Almôndega Premium R$ 44,99, Tilápia Suprema R$ 46,99 e Salmão Sublime R$ 54,99.')
        with _ia('Tem Queridinha, Basic Lombo, Especial Frango, Almôndega, Tilápia e Salmão, a partir de 24 e 99.'):
            fala = voz_do_dex.jeito_de_falar(escrito)
        self.assertEqual(fala, 'Tem Queridinha, Basic Lombo, Especial Frango e mais umas no cardápio, a partir de 24 e 99.')
