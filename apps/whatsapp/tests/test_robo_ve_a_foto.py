"""O robô vê a foto: produto do cardápio na foto vira texto da mensagem (14/12).

Nair, 14/12 11h28: mandou a foto da Basic Lombo e "Quero esse". O robô não via
imagem: a IA chutou o último pedido dela ("Queridinha e Tilápia Suprema?") e
depois respondeu "não consegui ver qual item você está apontando". O dono
lançou o pedido na mão. Dono: "a nair mandou foto da basic lombo, mas o robô
ficou perdidinho, melhora aí".

Como o áudio (transcrito pelo Whisper), a foto passa por um modelo de visão na
NVIDIA (Nemotron VL, medido 14/12: "Basic Lombo" em 2,1 s; comprovante e
fotos soltas → NENHUM). Só vale nome que EXISTE no cardápio da loja: o modelo
escolhe da lista e a resposta é conferida contra ela — nada inventado. Sem
produto reconhecido, a foto segue como antes (inbox, comprovante, equipe).
"""
import types
from unittest import mock

from django.test import SimpleTestCase, override_settings

from apps.whatsapp.services import leitura_de_imagem
from apps.whatsapp.services.webhook_service import WebhookService

CARDAPIO = ['Basic Lombo', 'Queridinha', 'Tilápia Suprema', 'Caldo Verde Fit']


def _resposta(texto, ok=True, status=200):
    return mock.Mock(ok=ok, status_code=status, json=lambda: {'choices': [{'message': {'content': texto}}]})


@override_settings(NVIDIA_API_KEY='chave-teste')
class ProdutoNaFotoTest(SimpleTestCase):

    def test_reconhece_o_produto_do_cardapio(self):
        with mock.patch.object(leitura_de_imagem.requests, 'post', return_value=_resposta('Basic Lombo')) as post:
            nome = leitura_de_imagem.produtos_na_foto(b'jpg', 'image/jpeg', CARDAPIO)
        self.assertEqual(nome, ['Basic Lombo'])
        corpo = post.call_args.kwargs['json']
        self.assertEqual(corpo['model'], leitura_de_imagem.MODELO_PADRAO)
        self.assertEqual(corpo['temperature'], 0)
        self.assertFalse(corpo['chat_template_kwargs']['enable_thinking'])
        partes = corpo['messages'][0]['content']
        texto = next(p['text'] for p in partes if p['type'] == 'text')
        for produto in CARDAPIO:
            self.assertIn(produto, texto)
        imagem = next(p['image_url']['url'] for p in partes if p['type'] == 'image_url')
        self.assertTrue(imagem.startswith('data:image/jpeg;base64,'))
        self.assertEqual(post.call_args.kwargs['timeout'], leitura_de_imagem.LIMITE_S)
        self.assertEqual(post.call_args.kwargs['headers']['Authorization'], 'Bearer chave-teste')

    def test_resposta_com_enfeite_ainda_casa_com_o_nome_do_cardapio(self):
        for enfeitada in ('**basic lombo**.', '"Basic Lombo"', 'Basic  Lombo\n', 'tilapia suprema'):
            with mock.patch.object(leitura_de_imagem.requests, 'post', return_value=_resposta(enfeitada)):
                nome = leitura_de_imagem.produtos_na_foto(b'jpg', 'image/jpeg', CARDAPIO)
            self.assertIn(nome, (['Basic Lombo'], ['Tilápia Suprema']), enfeitada)

    def test_cartaz_com_dois_produtos_traz_os_dois(self):
        resposta = _resposta('- Queridinha\n- Tilápia Suprema\n- Salada Caesar')
        with mock.patch.object(leitura_de_imagem.requests, 'post', return_value=resposta):
            nomes = leitura_de_imagem.produtos_na_foto(b'jpg', 'image/jpeg', CARDAPIO)
        self.assertEqual(nomes, ['Queridinha', 'Tilápia Suprema'])

    def test_nenhum_vira_vazio(self):
        with mock.patch.object(leitura_de_imagem.requests, 'post', return_value=_resposta('NENHUM')):
            self.assertEqual(leitura_de_imagem.produtos_na_foto(b'jpg', 'image/jpeg', CARDAPIO), [])

    def test_nome_fora_do_cardapio_nao_vale(self):
        with mock.patch.object(leitura_de_imagem.requests, 'post', return_value=_resposta('Salada Caesar')):
            self.assertEqual(leitura_de_imagem.produtos_na_foto(b'jpg', 'image/jpeg', CARDAPIO), [])

    def test_falha_da_nvidia_vira_vazio(self):
        with mock.patch.object(leitura_de_imagem.requests, 'post', side_effect=TimeoutError('lento')):
            self.assertEqual(leitura_de_imagem.produtos_na_foto(b'jpg', 'image/jpeg', CARDAPIO), [])
        with mock.patch.object(leitura_de_imagem.requests, 'post', return_value=_resposta(None, ok=False, status=404)):
            self.assertEqual(leitura_de_imagem.produtos_na_foto(b'jpg', 'image/jpeg', CARDAPIO), [])

    def test_sem_foto_ou_sem_cardapio_nem_chama(self):
        with mock.patch.object(leitura_de_imagem.requests, 'post') as post:
            self.assertEqual(leitura_de_imagem.produtos_na_foto(b'', 'image/jpeg', CARDAPIO), [])
            self.assertEqual(leitura_de_imagem.produtos_na_foto(b'jpg', 'image/jpeg', []), [])
        post.assert_not_called()

    @override_settings(NVIDIA_API_KEY='')
    def test_sem_chave_nao_chama(self):
        with mock.patch.object(leitura_de_imagem.requests, 'post') as post:
            self.assertEqual(leitura_de_imagem.produtos_na_foto(b'jpg', 'image/jpeg', CARDAPIO), [])
        post.assert_not_called()


class FotoChegaComTextoTest(SimpleTestCase):
    def _montar(self, dados):
        service = WebhookService.__new__(WebhookService)
        event = types.SimpleNamespace(account=types.SimpleNamespace(store=object()))
        return service._build_message_content(event, {'image': dados}, 'image', '5563999999999')

    def _com(self, produtos, dados):
        with mock.patch.object(WebhookService, '_baixar_midia', return_value=('https://m/i.jpg', 'sha', b'jpg')), \
             mock.patch.object(leitura_de_imagem, 'nomes_do_cardapio', return_value=CARDAPIO), \
             mock.patch.object(leitura_de_imagem, 'produtos_na_foto', return_value=produtos) as ver:
            resultado = self._montar(dados)
        return resultado, ver

    def test_foto_do_produto_vira_texto_da_mensagem(self):
        (text_body, content, *_), ver = self._com(['Basic Lombo'], {'id': 'i1', 'mime_type': 'image/jpeg'})
        ver.assert_called_once_with(b'jpg', 'image/jpeg', CARDAPIO)
        self.assertEqual(text_body, '📷 Basic Lombo')
        self.assertEqual(content['image']['produtos_na_foto'], ['Basic Lombo'])

    def test_cartaz_com_dois_vira_pergunta_entre_eles(self):
        (text_body, *_), _ = self._com(['Queridinha', 'Tilápia Suprema'], {'id': 'i1', 'mime_type': 'image/jpeg'})
        self.assertEqual(text_body, '📷 Queridinha ou Tilápia Suprema')

    def test_legenda_da_cliente_fica_e_ganha_o_produto(self):
        (text_body, *_), _ = self._com(['Basic Lombo'], {'id': 'i1', 'mime_type': 'image/jpeg', 'caption': 'Quero esse'})
        self.assertEqual(text_body, 'Quero esse 📷 Basic Lombo')

    def test_foto_sem_produto_fica_como_era(self):
        (text_body, content, *_), _ = self._com([], {'id': 'i1', 'mime_type': 'image/jpeg', 'caption': 'olha'})
        self.assertEqual(text_body, 'olha')
        self.assertNotIn('produtos_na_foto', content['image'])


class FotoNaRajadaTest(SimpleTestCase):
    def test_foto_lida_entra_na_rajada_com_o_texto(self):
        # Foto + "Quero esse" logo depois = uma resposta só, que lê os dois.
        self.assertIn('image', WebhookService.TIPOS_DA_RAJADA)
