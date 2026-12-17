"""Marcas do delivery (17/12): Santa Parmê, Escondidão… dentro da Agrião.

Cada marca guarda os CÓDIGOS com que o iFood (`merchant_id`) e o 99
(`app_shop_id`) marcam o pedido — é por eles que `services/grupo.py` decide de
que marca é cada venda. Um código pertence a UMA marca entre todas as lojas do
dono: dois donos do mesmo código partiriam o mesmo pedido em dois.
"""
import re
import uuid
from io import BytesIO

from django.core.files.base import ContentFile
from django.db.models import Q, TextField
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce, Lower

from apps.stores.models import MarcaDaLoja, Store, StoreOrder
from apps.stores.services.grupo import invalidar_cache_do_grupo

COR = re.compile(r'^#[0-9A-Fa-f]{6}$')
MAX_CODIGOS = 20
MAX_LOGO_BYTES = 2 * 1024 * 1024
EXTENSOES = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp'}


class MarcasErro(ValueError):
    pass


def validar_codigos(dono, codigos, marca_id=None) -> list:
    """Limpa (sem espaço, sem vazio, sem repetir) e recusa código de outra marca do dono."""
    limpos, vistos = [], set()
    for codigo in codigos or []:
        codigo = str(codigo or '').strip()
        if codigo and codigo.lower() not in vistos:
            vistos.add(codigo.lower())
            limpos.append(codigo)
    if len(limpos) > MAX_CODIGOS:
        raise MarcasErro(f'No máximo {MAX_CODIGOS} códigos por marca.')
    principais = _codigos_das_lojas(dono)
    da_loja = next((c for c in limpos if c.lower() in principais), None)
    if da_loja:
        raise MarcasErro(f'Esse é o código da própria loja {principais[da_loja.lower()]}, não de uma marca')
    outras = MarcaDaLoja.objects.filter(store__owner=dono).exclude(pk=marca_id)
    for outra in outras:
        dela = {str(c).strip().lower() for c in outra.codigos or []}
        repetido = next((c for c in limpos if c.lower() in dela), None)
        if repetido:
            raise MarcasErro(f'Esse código já é da marca {outra.nome}')
    return limpos


def _codigos_das_lojas(dono) -> dict:
    """Código principal de cada loja do dono (merchant do iFood, shop do 99) → nome da loja."""
    from apps.stores.services.pedidos_da_99 import app_shop_id

    codigos = {}
    for loja in Store.objects.filter(owner=dono).select_related('ifood'):
        codigos[app_shop_id(loja).lower()] = loja.name
        integracao = getattr(loja, 'ifood', None)
        if integracao and integracao.merchant_id:
            codigos[integracao.merchant_id.strip().lower()] = loja.name
    return codigos


def validar_cor(cor) -> str:
    cor = str(cor or '').strip()
    if not COR.match(cor):
        raise MarcasErro('Cor no formato #RRGGBB.')
    return cor.upper()


def salvar_logo(marca: MarcaDaLoja, arquivo) -> None:
    """Imagem de verdade, ≤ 2 MB, PNG/JPG/WEBP; troca a anterior."""
    from PIL import Image, UnidentifiedImageError

    if arquivo.size > MAX_LOGO_BYTES:
        raise MarcasErro('Logo com no máximo 2 MB.')
    conteudo = arquivo.read()
    try:
        with Image.open(BytesIO(conteudo)) as img:
            img.verify()
            formato = (img.format or '').upper()
    except (UnidentifiedImageError, OSError, SyntaxError):
        raise MarcasErro('Arquivo não é uma imagem válida.')
    extensao = EXTENSOES.get(formato)
    if not extensao:
        raise MarcasErro('Use PNG, JPG ou WEBP.')
    antiga = marca.logo.name if marca.logo else ''
    marca.logo.save(f'{uuid.uuid4().hex}.{extensao}', ContentFile(conteudo), save=False)
    if antiga:
        marca.logo.storage.delete(antiga)


def aplicar(marca: MarcaDaLoja, dados, arquivo=None) -> MarcaDaLoja:
    """Grava nome/cor/códigos/ordem/logo que vieram; o resto fica como está."""
    if 'nome' in dados or not marca.pk:
        nome = str(dados.get('nome') or '').strip()[:80]
        if not nome:
            raise MarcasErro('Dê um nome para a marca.')
        marca.nome = nome
    if 'cor' in dados:
        marca.cor = validar_cor(dados.get('cor'))
    if 'codigos' in dados:
        marca.codigos = validar_codigos(marca.store.owner, dados['codigos'], marca.pk)
    if 'ordem' in dados:
        try:
            marca.ordem = max(0, int(dados.get('ordem') or 0))
        except (TypeError, ValueError):
            raise MarcasErro('Ordem inválida.')
    if arquivo is not None:
        salvar_logo(marca, arquivo)
    marca.save()
    invalidar_cache_do_grupo(marca.store.owner_id)
    return marca


def apagar(marca: MarcaDaLoja) -> None:
    dono_id = marca.store.owner_id
    if marca.logo:
        marca.logo.storage.delete(marca.logo.name)
    marca.delete()
    invalidar_cache_do_grupo(dono_id)


def _ids_do_ifood(loja: Store) -> dict:
    """{id minúsculo: nome} do iFood da loja (principal com nome '')."""
    integracao = getattr(loja, 'ifood', None)
    if integracao is None:
        return {}
    return {i: integracao.marca(i) for i in integracao.todos_os_merchants()}


def _ids_do_99(loja: Store) -> list:
    return [str(i).strip() for i in (loja.metadata or {}).get('rede_99') or [] if str(i).strip()]


def nomes_vistos(loja: Store, codigos) -> dict:
    """{código minúsculo: nome da marca no último pedido com aquele código} — uma consulta."""
    alvo = {str(c).strip().lower() for c in codigos if str(c).strip()}
    if not alvo:
        return {}
    linhas = (
        StoreOrder.objects.filter(store=loja)
        .filter(Q(metadata__ifood__has_key='merchant_id') | Q(metadata__99food__has_key='app_shop_id'))
        .annotate(
            codigo=Lower(Coalesce(KT('metadata__ifood__merchant_id'), KT('metadata__99food__app_shop_id'),
                                  output_field=TextField())),
            nome=Coalesce(KT('metadata__ifood__marca'), KT('metadata__99food__marca'), output_field=TextField()),
        )
        .filter(codigo__in=alvo)
        .order_by('codigo', '-created_at')
        .distinct('codigo')
        .values_list('codigo', 'nome')
    )
    return {codigo: nome or '' for codigo, nome in linhas}


def _app(codigo: str, ifood: dict, noventa_e_nove: set) -> str:
    chave = codigo.lower()
    if chave in ifood:
        return 'ifood'
    if chave in noventa_e_nove or codigo.isdigit():
        return '99'
    return 'ifood'


def descrever(marca: MarcaDaLoja, ifood: dict, ids_99: set, vistos: dict) -> dict:
    apps = []
    for codigo in marca.codigos or []:
        chave = str(codigo).strip().lower()
        apps.append({
            'app': _app(str(codigo), ifood, ids_99),
            'codigo': codigo,
            'nome_visto': vistos.get(chave) or ifood.get(chave) or '',
        })
    return {
        'id': marca.pk, 'chave': marca.chave, 'nome': marca.nome, 'logo_url': marca.logo_url(),
        'cor': marca.cor, 'codigos': list(marca.codigos or []), 'ordem': marca.ordem, 'apps': apps,
    }


def listar(loja: Store) -> list:
    marcas = list(loja.marcas_do_delivery.all())
    ifood = _ids_do_ifood(loja)
    ids_99 = {i.lower() for i in _ids_do_99(loja)}
    vistos = nomes_vistos(loja, [c for m in marcas for c in m.codigos or []])
    return [descrever(m, ifood, ids_99, vistos) for m in marcas]


def sugestoes(loja: Store) -> list:
    """Códigos da rede (iFood + 99) que nenhuma marca do dono cadastrou ainda."""
    usados = {
        str(c).strip().lower()
        for m in MarcaDaLoja.objects.filter(store__owner_id=loja.owner_id)
        for c in m.codigos or []
    }
    integracao = getattr(loja, 'ifood', None)
    candidatos = [
        ('ifood', str(m.get('id') or '').strip(), str(m.get('nome') or ''))
        for m in (integracao.merchants_da_rede if integracao else []) or []
    ]
    candidatos += [('99', i, '') for i in _ids_do_99(loja)]
    candidatos = [(app, cod, nome) for app, cod, nome in candidatos if cod and cod.lower() not in usados]
    vistos = nomes_vistos(loja, [cod for _, cod, nome in candidatos if not nome])
    return [
        {'app': app, 'codigo': cod, 'nome': nome or vistos.get(cod.lower(), '')}
        for app, cod, nome in candidatos
    ]
