"""Liga/desliga a voz do Dex por loja (22/12).

    manage.py voz_do_dex                         # quem fala hoje
    manage.py voz_do_dex ce-saladas ligar        # áudio recebe áudio
    manage.py voz_do_dex ce-saladas desligar
    manage.py voz_do_dex ce-saladas ligar --voz <voice_id da ElevenLabs>
    manage.py voz_do_dex ce-saladas ligar --modelo eleven_multilingual_v2

Sem ELEVENLABS_API_KEY no .env o robô segue escrevendo, mesmo ligado.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.stores.models import Store


class Command(BaseCommand):
    help = 'Liga/desliga a voz do Dex (resposta em áudio) de uma loja.'

    def add_arguments(self, parser):
        parser.add_argument('slug', nargs='?')
        parser.add_argument('acao', nargs='?', choices=['ligar', 'desligar'])
        parser.add_argument('--voz', default='', help='voice_id da ElevenLabs só desta loja')
        parser.add_argument('--modelo', default='', help='modelo da ElevenLabs só desta loja')

    def handle(self, *args, slug=None, acao=None, voz='', modelo='', **opcoes):
        if not slug:
            return self._listar()
        if not acao:
            raise CommandError('Diga "ligar" ou "desligar".')
        loja = Store.objects.filter(slug=slug).first()
        if loja is None:
            raise CommandError(f'Loja "{slug}" não existe.')

        metadata = dict(loja.metadata or {})
        atendimento = dict(metadata.get('atendimento') or {})
        atendimento['voz'] = 'ligado' if acao == 'ligar' else 'desligado'
        if voz:
            atendimento['voz_id'] = voz
        if modelo:
            atendimento['voz_modelo'] = modelo
        metadata['atendimento'] = atendimento
        loja.metadata = metadata
        loja.save(update_fields=['metadata'])

        self.stdout.write(f'{slug}: voz {atendimento["voz"]}')
        if acao == 'ligar' and not getattr(settings, 'ELEVENLABS_API_KEY', ''):
            self.stdout.write('Falta ELEVENLABS_API_KEY no .env: até lá a resposta sai escrita.')

    def _listar(self):
        falam = [
            loja.slug for loja in Store.objects.only('slug', 'metadata')
            if ((loja.metadata or {}).get('atendimento') or {}).get('voz') == 'ligado'
        ]
        self.stdout.write('Falam: ' + (', '.join(falam) if falam else 'nenhuma loja'))
