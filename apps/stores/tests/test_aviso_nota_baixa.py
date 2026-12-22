"""Aviso de nota baixa para o dono (T10, 21/12).

Nota de 1 a 3 entrava no banco e ninguém ficava sabendo: a nota 3 de 21/12
está lá sem motivo e sem aviso. Agora a loja com vigia ligado recebe, uma vez
por avaliação, "Nota 2 no pedido #X" com o motivo e o link do pedido no
painel — no painel e por e-mail. Pelo WhatsApp NÃO (dono, 22/12: "WhatsApp
não quero gastar dinheiro com isso"; a Meta cobra até a mensagem na janela).

O aviso espera alguns minutos: o robô pede o motivo logo depois do voto, e o
motivo é o que o dono precisa ler.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from apps.stores.models import Store, StoreOrder, StoreReview, VigiaAviso, VigiaConfig
from apps.stores.vigias import nota_baixa

User = get_user_model()


class AgendaDoAvisoTests(TestCase):
    """O sinal só agenda; quem decide e envia é a tarefa."""

    def setUp(self):
        dono = User.objects.create_user(username='dono-nb', email='dono-nb@t.com', password='x')
        self.loja = Store.objects.create(name='Loja NB', slug='loja-nb', owner=dono, status='active')
        self.pedido = StoreOrder.objects.create(
            store=self.loja, status='delivered', subtotal=40, total=40, customer_name='Marina',
        )

    @patch('apps.stores.tasks.avisar_nota_baixa.apply_async')
    def test_nota_3_agenda_o_aviso_com_espera(self, agendar):
        with self.captureOnCommitCallbacks(execute=True):
            av = StoreReview.objects.create(store=self.loja, order=self.pedido, rating=3, customer_name='Marina')
        agendar.assert_called_once()
        self.assertEqual(agendar.call_args.kwargs['args'], [str(av.id)])
        self.assertEqual(agendar.call_args.kwargs['countdown'], nota_baixa.ESPERA_EM_SEGUNDOS)

    @patch('apps.stores.tasks.avisar_nota_baixa.apply_async', side_effect=ConnectionError('broker fora'))
    def test_fila_fora_do_ar_nao_derruba_quem_avaliou(self, _agendar):
        # O aviso é extra: a avaliação do cliente não pode virar erro 500 por causa dele.
        with self.captureOnCommitCallbacks(execute=True):
            StoreReview.objects.create(store=self.loja, order=self.pedido, rating=1, customer_name='Marina')
        self.assertTrue(StoreReview.objects.filter(order=self.pedido, rating=1).exists())

    @patch('apps.stores.tasks.avisar_nota_baixa.apply_async')
    def test_nota_4_e_5_nao_agendam(self, agendar):
        with self.captureOnCommitCallbacks(execute=True):
            StoreReview.objects.create(store=self.loja, order=self.pedido, rating=5, customer_name='Marina')
        agendar.assert_not_called()


@override_settings(BILLING_PANEL_URL='https://painel.exemplo.com')
class AvisoDeNotaBaixaTests(TestCase):
    def setUp(self):
        dono = User.objects.create_user(username='dono-nb2', email='dono-nb2@t.com', password='x')
        self.loja = Store.objects.create(name='Loja NB2', slug='loja-nb2', owner=dono, status='active')
        self.pedido = StoreOrder.objects.create(
            store=self.loja, status='delivered', subtotal=40, total=40, customer_name='Marina',
        )
        self.config = VigiaConfig.objects.create(
            store=self.loja, ativo=True, telefone='5563999112233', email='dono@loja.com',
        )
        with patch('apps.stores.tasks.avisar_nota_baixa.apply_async'):
            self.av = StoreReview.objects.create(
                store=self.loja, order=self.pedido, rating=2, customer_name='Marina',
                comment='Atrasou · Veio frio — chegou 40 min depois', rating_entrega=1,
            )

    def _avisar(self):
        with patch('apps.stores.vigias.canal_do_dono.entregar') as whatsapp, \
             patch('apps.stores.vigias.por_email.enviar', return_value=True) as email:
            resultado = nota_baixa.avisar(str(self.av.id))
        self.whatsapp = whatsapp
        return resultado, email

    def test_avisa_o_dono_no_painel_e_por_email_com_numero_motivo_e_link(self):
        resultado, email = self._avisar()

        self.assertIsNotNone(resultado)
        aviso = VigiaAviso.objects.get(store=self.loja, tipo='nota_baixa')
        self.assertEqual(aviso.chave, f'nota_baixa:{self.av.id}')
        self.assertEqual(aviso.titulo, f'Nota 2 no pedido #{self.pedido.order_number}')
        self.assertIn('Marina', aviso.texto)
        self.assertIn('Atrasou · Veio frio — chegou 40 min depois', aviso.texto)
        self.assertEqual(aviso.dados['nota'], 2)
        self.assertEqual(aviso.dados['link'], f'https://painel.exemplo.com/orders/{self.pedido.id}')

        email.assert_called_once()
        loja, para, turno, _dia, avisos = email.call_args.args
        self.assertEqual((loja, para, turno), (self.loja, 'dono@loja.com', 'alerta'))
        self.assertEqual(avisos, [aviso])

    def test_nao_usa_o_whatsapp(self):
        self._avisar()
        self.whatsapp.assert_not_called()

    def test_sem_email_fica_so_no_painel(self):
        VigiaConfig.objects.filter(pk=self.config.pk).update(email='')
        resultado, email = self._avisar()
        self.assertIsNotNone(resultado)
        email.assert_not_called()
        self.whatsapp.assert_not_called()

    def test_sem_motivo_diz_que_o_cliente_nao_explicou(self):
        StoreReview.objects.filter(pk=self.av.pk).update(comment='')
        self._avisar()
        self.assertIn('sem dizer o motivo', VigiaAviso.objects.get(tipo='nota_baixa').texto)

    def test_uma_vez_so_por_avaliacao(self):
        self._avisar()
        segundo, email = self._avisar()
        self.assertIsNone(segundo)
        email.assert_not_called()
        self.assertEqual(VigiaAviso.objects.filter(tipo='nota_baixa').count(), 1)

    def test_nota_que_subiu_antes_do_aviso_nao_avisa(self):
        StoreReview.objects.filter(pk=self.av.pk).update(rating=5)
        resultado, email = self._avisar()
        self.assertIsNone(resultado)
        email.assert_not_called()

    def test_vigia_desligado_pausado_ou_tipo_desligado_nao_avisa(self):
        from django.utils import timezone

        for mudanca in ({'ativo': False}, {'pausado_em': timezone.now()}, {'desligados': ['nota_baixa']}):
            VigiaConfig.objects.filter(pk=self.config.pk).update(
                **{'ativo': True, 'pausado_em': None, 'desligados': [], **mudanca},
            )
            resultado, email = self._avisar()
            self.assertIsNone(resultado, mudanca)
            email.assert_not_called()
        self.assertFalse(VigiaAviso.objects.filter(tipo='nota_baixa').exists())

    def test_loja_sem_vigia_nao_avisa(self):
        self.config.delete()
        resultado, email = self._avisar()
        self.assertIsNone(resultado)
        email.assert_not_called()

    def test_avaliacao_apagada_nao_quebra(self):
        av_id = str(self.av.id)
        self.av.delete()
        with patch('apps.stores.vigias.por_email.enviar') as email:
            self.assertIsNone(nota_baixa.avisar(av_id))
        email.assert_not_called()

    def test_tipo_aparece_no_catalogo_dos_vigias(self):
        from apps.stores.vigias.catalogo import TIPOS

        self.assertIn('nota_baixa', TIPOS)
