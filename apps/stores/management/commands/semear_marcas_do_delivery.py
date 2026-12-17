"""Carga inicial das marcas do delivery da Agrião (17/12).

    python manage.py semear_marcas_do_delivery --loja agriao-comida-saudavel [--dry-run]

As 8 marcas que vendem pela cozinha da Agrião no iFood e no 99, com logo (as
que o dono mandou) e cor. Códigos: o id do iFood vem de `merchants_da_rede`
casado pelo nome ("Mk Salgados" = "MK Salgados"); o do 99 é fixo, lido do
painel do 99 em 16/12.

Idempotente por (loja, nome): marca que já existe só ganha o que falta (logo
vazio, lista de códigos vazia). Cor, logo e código que o dono editou ficam.
"""
import unicodedata
from pathlib import Path

from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError

from apps.stores.models import MarcaDaLoja, Store
from apps.stores.services.grupo import invalidar_cache_do_grupo

PASTA = Path(__file__).resolve().parent / 'marcas_do_delivery'

#: (nome, arquivo do logo, cor, app_shop_id do 99)
MARCAS = [
    ('Santa Parmê', 'santa-parme.jpg', '#8E1111', '5764616521264138598'),
    ('Escondidão', 'escondidao.jpg', '#1C1917', '5764616371909166230'),
    ('Estro Delivery', 'estro-delivery.jpg', '#E07B39', '5764616372601227629'),
    ('Pasta 2 Go', 'pasta-2-go.jpg', '#1E4D2B', '5764616356784507278'),
    ('GoPoke', 'gopoke.jpg', '#FF5C6A', '5764616574519216512'),
    ('MK Salgados', 'mk-salgados.jpg', '#4A2511', '5764616419778758979'),
    ('Leve com Sabor', 'leve-com-sabor.jpg', '#0F3D1C', '5764616500506528115'),
    ('Las Quecas', 'las-quecas.jpg', '#F4D90B', ''),
]


def normalizar(nome: str) -> str:
    sem_acento = unicodedata.normalize('NFKD', str(nome or '')).encode('ascii', 'ignore').decode()
    return ''.join(ch for ch in sem_acento.lower() if ch.isalnum())


class Command(BaseCommand):
    help = 'Cadastra as marcas do delivery da Agrião (logo, cor, códigos do iFood e do 99).'

    def add_arguments(self, parser):
        parser.add_argument('--loja', required=True, help='slug da loja (Agrião)')
        parser.add_argument('--dry-run', action='store_true', help='só mostra, não grava')

    def handle(self, *args, **opts):
        loja = Store.objects.filter(slug=opts['loja']).first()
        if loja is None:
            raise CommandError(f"Loja {opts['loja']!r} não existe.")
        seco = opts['dry_run']
        integracao = getattr(loja, 'ifood', None)
        ifood = {
            normalizar(m.get('nome')): str(m.get('id') or '').strip()
            for m in (integracao.merchants_da_rede if integracao else []) or []
        }
        usados = {
            str(c).strip().lower()
            for m in MarcaDaLoja.objects.filter(store__owner_id=loja.owner_id)
            for c in m.codigos or []
        }
        existentes = {normalizar(m.nome): m for m in MarcaDaLoja.objects.filter(store=loja)}

        for ordem, (nome, arquivo, cor, id_99) in enumerate(MARCAS, start=1):
            codigos = [c for c in (ifood.get(normalizar(nome)), id_99) if c and c.lower() not in usados]
            marca = existentes.get(normalizar(nome))
            if marca is None:
                marca = MarcaDaLoja(store=loja, nome=nome, cor=cor, ordem=ordem, codigos=codigos)
                acao = 'cria'
            else:
                acao = 'mantém'
                if not marca.codigos and codigos:
                    marca.codigos = codigos
                    acao = 'completa'
            sem_logo = not marca.logo
            if sem_logo and acao == 'mantém':
                acao = 'completa'
            self.stdout.write(f'{acao:9} {nome:16} códigos={marca.codigos} logo={"novo" if sem_logo else "tem"}')
            if seco or acao == 'mantém':
                continue
            if sem_logo and (PASTA / arquivo).exists():
                marca.logo.save(arquivo, ContentFile((PASTA / arquivo).read_bytes()), save=False)
            marca.save()
            usados.update(c.lower() for c in marca.codigos or [])

        if not seco:
            invalidar_cache_do_grupo(loja.owner_id)
        self.stdout.write(self.style.SUCCESS('ensaio — nada gravado' if seco else 'pronto'))
