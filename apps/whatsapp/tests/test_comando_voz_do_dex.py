"""`manage.py voz_do_dex`: liga/desliga a voz do Dex por loja, sem shell.

Nasce desligado (22/12). O dono liga quando quiser ouvir: a chave da
ElevenLabs fica no .env, o interruptor na loja.
"""
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from apps.stores.models import Store


class ComandoVozDoDexTests(TestCase):
    def setUp(self):
        dono = get_user_model().objects.create_user(username='dono-voz', email='d@v.com', password='x')
        self.loja = Store.objects.create(
            name='Loja', slug='loja-voz', owner=dono, metadata={'roleta': {'ligada': True}},
        )

    def _rodar(self, *args):
        saida = StringIO()
        call_command('voz_do_dex', *args, stdout=saida)
        self.loja.refresh_from_db()
        return saida.getvalue()

    def test_liga_sem_apagar_o_resto_da_metadata(self):
        self._rodar('loja-voz', 'ligar')
        self.assertEqual(self.loja.metadata['atendimento']['voz'], 'ligado')
        self.assertEqual(self.loja.metadata['roleta'], {'ligada': True})

    def test_desliga(self):
        self._rodar('loja-voz', 'ligar')
        self._rodar('loja-voz', 'desligar')
        self.assertEqual(self.loja.metadata['atendimento']['voz'], 'desligado')

    def test_troca_a_voz_da_loja(self):
        self._rodar('loja-voz', 'ligar', '--voz', 'abc123')
        self.assertEqual(self.loja.metadata['atendimento']['voz_id'], 'abc123')

    def test_troca_o_modelo_da_loja_sem_recriar_container(self):
        self._rodar('loja-voz', 'ligar', '--modelo', 'eleven_multilingual_v2')
        self.assertEqual(self.loja.metadata['atendimento']['voz_modelo'], 'eleven_multilingual_v2')

    def test_sem_argumento_lista_quem_fala(self):
        self._rodar('loja-voz', 'ligar')
        self.assertIn('loja-voz', self._rodar())

    def test_loja_que_nao_existe_avisa(self):
        with self.assertRaises(CommandError):
            call_command('voz_do_dex', 'nao-existe', 'ligar', stdout=StringIO())
