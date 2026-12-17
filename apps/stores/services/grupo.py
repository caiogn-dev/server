"""Lojas juntas (17/12): os números de várias lojas do dono, por loja e por marca.

Tudo sai da régua única (`apps/stores/metrics`): pago, não cancelado, não
teste, venda = total − frete + desconto do app, no dia do pedido. Assim o
número do grupo bate com o de cada loja sozinha.

A marca é decidida pelo CÓDIGO que o pedido guarda — `metadata.ifood.merchant_id`
ou `metadata.99food.app_shop_id` —, nunca pelo nome, que muda de um app para
o outro. Pedido sem código, com o restaurante principal do iFood ou com código
que nenhuma marca cadastrou cai na própria loja: chave `loja:<slug>`. Assim a
pizza por marca sempre soma o total da loja.

Uma consulta agrega por (loja, código) — poucas linhas — e o Python mapeia.
"""
import calendar
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Count, Q, Sum, TextField, Value
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce

from apps.stores.metrics import (
    Janela,
    agora_local,
    inicio_do_dia,
    mes_corrente,
    pedidos_de_receita,
    valor_de_venda,
)
from apps.stores.models import MarcaDaLoja, MetaDoMes, Store

CENTAVO = Decimal('0.01')
COR_PADRAO = '#7D6225'


def _dinheiro(valor) -> str:
    return str(Decimal(valor or 0).quantize(CENTAVO, rounding=ROUND_HALF_UP))


def _ticket(faturamento: Decimal, pedidos: int):
    return _dinheiro(faturamento / pedidos) if pedidos else None


def _cor_da_loja(loja: Store) -> str:
    cor = (loja.primary_color or '').strip()
    return cor if cor and cor.lower() != '#000000' else COR_PADRAO


def chave_da_loja(loja: Store) -> str:
    return f'loja:{loja.slug}'


def _sou_dono(user_id) -> Q:
    """Dono = o `owner` do cadastro ou quem a equipe marca como Dono (ativo).

    A conta do dia a dia do dono costuma não ser o `owner` do cadastro (17/12:
    graccius opera, graco é o owner). Gerente, operador e staff legado não entram.
    """
    return Q(owner_id=user_id) | Q(
        storeteammember_set__user_id=user_id,
        storeteammember_set__role='owner',
        storeteammember_set__is_active=True,
    )


def lojas_do_grupo(user):
    """Lojas ativas de que o usuário é DONO (cadastro ou equipe)."""
    return Store.objects.filter(_sou_dono(user.id), status='active').distinct().order_by('name')


def e_dono_da_loja(user, loja: Store) -> bool:
    if not getattr(user, 'is_authenticated', False):
        return False
    return loja.owner_id == user.id or Store.objects.filter(_sou_dono(user.id), pk=loja.pk).exists()


def donos_da_loja(loja: Store) -> set:
    """Ids de todos os donos da loja: quem tem a soma do grupo para renovar."""
    from apps.stores.models import StoreTeamMember

    ids = set(StoreTeamMember.objects.filter(tenant=loja, role='owner', is_active=True)
              .values_list('user_id', flat=True))
    if loja.owner_id:
        ids.add(loja.owner_id)
    return ids


def mapa_de_codigos(marcas) -> dict:
    """código (minúsculo) → chave da marca, por loja: {store_id: {codigo: chave}}."""
    mapa = {}
    for marca in marcas:
        por_loja = mapa.setdefault(marca.store_id, {})
        for codigo in marca.codigos or []:
            codigo = str(codigo or '').strip().lower()
            if codigo:
                por_loja[codigo] = marca.chave
    return mapa


def chave_do_pedido(loja: Store, codigo: str, mapa: dict) -> str:
    """De que marca é o pedido: a do código, ou a própria loja."""
    return mapa.get(str(codigo or '').strip().lower()) or chave_da_loja(loja)


def _dias_decorridos(janela: Janela, agora: datetime) -> float:
    return (agora - inicio_do_dia(janela.inicio)).total_seconds() / 86400


def _janela_do_mes_corrente(janela: Janela, agora: datetime) -> bool:
    hoje = agora.date()
    return janela.inicio == hoje.replace(day=1) and janela.fim == hoje


def ritmo(valor, janela: Janela, agora: datetime):
    """Quanto o mês fecha se seguir no passo de hoje.

    Só existe na janela do mês corrente e depois de 1 dia inteiro: no dia 1 às
    00h30 a conta multiplicaria meia hora por 31 dias.
    """
    if not _janela_do_mes_corrente(janela, agora):
        return None
    dias = _dias_decorridos(janela, agora)
    if dias < 1:
        return None
    total_do_mes = calendar.monthrange(janela.inicio.year, janela.inicio.month)[1]
    return (Decimal(valor or 0) / Decimal(str(dias)) * total_do_mes).quantize(CENTAVO, rounding=ROUND_HALF_UP)


def _agregado(lojas, janela: Janela, mapa: dict) -> dict:
    """{(store_id, chave): [faturamento, pedidos]} da régua única."""
    codigo = Coalesce(
        KT('metadata__ifood__merchant_id'),
        KT('metadata__99food__app_shop_id'),
        Value(''),
        output_field=TextField(),
    )
    linhas = (
        pedidos_de_receita(inicio=janela.inicio, fim=janela.fim)
        .filter(store__in=lojas)
        .annotate(_venda=valor_de_venda(), _codigo=codigo)
        .values('store_id', '_codigo')
        .annotate(fat=Sum('_venda'), n=Count('id'))
    )
    por_id = {loja.id: loja for loja in lojas}
    soma = {}
    for linha in linhas:
        loja = por_id[linha['store_id']]
        chave = chave_do_pedido(loja, linha['_codigo'], mapa.get(loja.id, {}))
        atual = soma.setdefault((loja.id, chave), [Decimal('0'), 0])
        atual[0] += Decimal(linha['fat'] or 0)
        atual[1] += linha['n']
    return soma


def _descricao_das_marcas(loja: Store, marcas: list) -> list:
    """Marcas de uma loja na ordem do seletor; a principal (a loja) vem primeiro."""
    principal = {'chave': chave_da_loja(loja), 'nome': loja.name, 'logo_url': loja.get_logo_url() or '',
                 'cor': _cor_da_loja(loja), 'principal': True}
    return [principal] + [
        {'chave': m.chave, 'nome': m.nome, 'logo_url': m.logo_url(), 'cor': m.cor, 'principal': False}
        for m in marcas
    ]


def _metas(user, todas: list, escolhidas: list, marcas_por_loja: dict, agora: datetime,
           janela: Janela | None = None) -> dict:
    """Metas do MÊS CORRENTE (ou do mês da `janela`), qualquer que seja a janela do painel.

    O feito do mês ignora `marcas_fora`: a meta é do negócio, não da tela.
    """
    janela = janela or mes_corrente()
    mes = janela.inicio
    mapa = mapa_de_codigos([m for ms in marcas_por_loja.values() for m in ms])
    feito = _agregado(escolhidas, janela, mapa)
    salvas = {
        (meta.store_id, meta.marca_id): meta
        for meta in MetaDoMes.objects.filter(dono=user, mes=mes)
    }

    def escopo(meta, fat: Decimal, ped: int, propria=True) -> dict:
        return {
            'faturamento': _dinheiro(meta.faturamento) if meta and meta.faturamento is not None else None,
            'pedidos': meta.pedidos if meta else None,
            'ticket_medio': _dinheiro(meta.ticket_medio) if meta and meta.ticket_medio is not None else None,
            'objetivo': meta.objetivo if meta else '',
            'feito_faturamento': _dinheiro(fat),
            'feito_pedidos': ped,
            'feito_ticket': _ticket(fat, ped),
            'ritmo_faturamento': _texto(ritmo(fat, janela, agora)),
            'ritmo_pedidos': _inteiro(ritmo(ped, janela, agora)),
            'propria': propria,
        }

    lojas, marcas = {}, {}
    fat_grupo, ped_grupo = Decimal('0'), 0
    for loja in escolhidas:
        fat = sum((v[0] for (sid, _), v in feito.items() if sid == loja.id), Decimal('0'))
        ped = sum(v[1] for (sid, _), v in feito.items() if sid == loja.id)
        fat_grupo += fat
        ped_grupo += ped
        lojas[loja.slug] = escopo(salvas.get((loja.id, None)), fat, ped)
        for marca in marcas_por_loja.get(loja.id, []):
            f, p = feito.get((loja.id, marca.chave), [Decimal('0'), 0])
            marcas[marca.chave] = escopo(salvas.get((loja.id, marca.id)), f, p)

    # A meta do grupo vale campo a campo: o que o dono escreveu no grupo manda;
    # o que ele não escreveu é a soma das lojas. Escrever só o objetivo não
    # apaga a soma (revisão 17/12). Com parte das lojas na tela, só a soma.
    salva = salvas.get((None, None))
    grupo_inteiro = {loja.id for loja in escolhidas} == {loja.id for loja in todas}
    propria = salva if grupo_inteiro else None
    grupo = escopo(propria, fat_grupo, ped_grupo, propria=propria is not None)
    proprios = [c for c in ('faturamento', 'pedidos', 'ticket_medio') if propria and getattr(propria, c) is not None]
    if 'faturamento' not in proprios:
        fats = [Decimal(m['faturamento']) for m in lojas.values() if m['faturamento']]
        grupo['faturamento'] = _dinheiro(sum(fats)) if fats else None
    if 'pedidos' not in proprios:
        peds = [m['pedidos'] for m in lojas.values() if m['pedidos']]
        grupo['pedidos'] = sum(peds) if peds else None
    if 'ticket_medio' not in proprios:
        fat_meta, ped_meta = grupo['faturamento'], grupo['pedidos']
        grupo['ticket_medio'] = _dinheiro(Decimal(fat_meta) / ped_meta) if fat_meta and ped_meta else None
    grupo['proprios'] = proprios
    if salva:
        grupo['objetivo'] = salva.objetivo
    return {'mes': mes.isoformat(), 'grupo': grupo, 'lojas': lojas, 'marcas': marcas}


def _texto(valor):
    return str(valor) if valor is not None else None


def _inteiro(valor):
    return int(valor.quantize(Decimal('1'), rounding=ROUND_HALF_UP)) if valor is not None else None


def numeros_do_grupo(user, slugs, janela: Janela, marcas_fora=None, agora=None) -> dict:
    """Os números das lojas escolhidas do dono, por loja e por marca.

    `slugs` vazio/None = todas as lojas do dono; slug que não é dele é
    ignorado. `marcas_fora` são chaves (`marca:<id>` ou `loja:<slug>`) que a
    tela tirou da conta.
    """
    agora = agora or agora_local()
    todas = list(lojas_do_grupo(user))
    if len(todas) < 2:
        return {'grupo': False}
    pedidas = set(slugs or [])
    escolhidas = [loja for loja in todas if loja.slug in pedidas] or todas
    fora = set(marcas_fora or [])

    marcas_por_loja = _marcas_por_loja(todas)
    mapa = mapa_de_codigos([m for ms in marcas_por_loja.values() for m in ms])
    soma = _agregado(escolhidas, janela, mapa)

    por_loja, por_marca = [], []
    total_fat, total_ped = Decimal('0'), 0
    for loja in escolhidas:
        fat_loja, ped_loja = Decimal('0'), 0
        for desc in _descricao_das_marcas(loja, marcas_por_loja.get(loja.id, [])):
            if desc['chave'] in fora:
                continue
            fat, ped = soma.get((loja.id, desc['chave']), [Decimal('0'), 0])
            fat_loja += fat
            ped_loja += ped
            por_marca.append({
                'chave': desc['chave'], 'loja': loja.slug, 'nome': desc['nome'],
                'logo_url': desc['logo_url'], 'cor': desc['cor'],
                'faturamento': _dinheiro(fat), 'pedidos': ped, 'ticket_medio': _ticket(fat, ped),
            })
        total_fat += fat_loja
        total_ped += ped_loja
        por_loja.append({
            'slug': loja.slug, 'nome': loja.name, 'logo_url': loja.get_logo_url() or '',
            'cor': _cor_da_loja(loja), 'faturamento': _dinheiro(fat_loja), 'pedidos': ped_loja,
            'ticket_medio': _ticket(fat_loja, ped_loja),
        })

    def pelo_faturamento(linha):
        return -Decimal(linha['faturamento'])

    return {
        'grupo': True,
        'janela': {
            'inicio': janela.inicio.isoformat(), 'fim': janela.fim.isoformat(),
            'mes_corrente': _janela_do_mes_corrente(janela, agora),
        },
        'lojas_disponiveis': [
            {'slug': loja.slug, 'nome': loja.name, 'logo_url': loja.get_logo_url() or '',
             'cor': _cor_da_loja(loja),
             'marcas': _descricao_das_marcas(loja, marcas_por_loja.get(loja.id, []))
             if marcas_por_loja.get(loja.id) else []}
            for loja in todas
        ],
        'lojas': [loja.slug for loja in escolhidas],
        'totais': {
            'faturamento': _dinheiro(total_fat), 'pedidos': total_ped, 'ticket_medio': _ticket(total_fat, total_ped),
            'ritmo_faturamento': _texto(ritmo(total_fat, janela, agora)),
            'ritmo_pedidos': _inteiro(ritmo(total_ped, janela, agora)),
        },
        'por_loja': sorted(por_loja, key=pelo_faturamento),
        'por_marca': sorted(por_marca, key=pelo_faturamento),
        'metas': _metas(user, todas, escolhidas, marcas_por_loja, agora),
    }


# ── Cache por dono ─────────────────────────────────────────────────────────
# A consulta é barata, mas o Início abre o dia todo. 60 s por (dono, seleção,
# janela); salvar marca ou meta sobe a versão do dono e vence tudo de uma vez.

CACHE_SEGUNDOS = 60


def _versao(user_id) -> int:
    from django.core.cache import cache

    return cache.get_or_set(f'grupo:versao:{user_id}', 1, None)


def chave_do_cache(user_id, *partes) -> str:
    return ':'.join(['grupo', str(user_id), str(_versao(user_id))] + [str(p) for p in partes])


def invalidar_cache_do_grupo(user_id) -> None:
    from django.core.cache import cache

    chave = f'grupo:versao:{user_id}'
    try:
        cache.incr(chave)
    except ValueError:
        cache.set(chave, 2, None)


def invalidar_cache_da_loja(loja: Store) -> None:
    """Mudou algo da loja (marca, código): renova a soma de cada dono dela."""
    for user_id in donos_da_loja(loja):
        invalidar_cache_do_grupo(user_id)


# ── Metas do mês ───────────────────────────────────────────────────────────
# O dono escreve a meta no próprio número; cada campo salva sozinho. Uma linha
# por (dono, loja, marca, mês); loja e marca vazias = a meta do grupo.

CAMPOS_DE_META = ('faturamento', 'pedidos', 'ticket_medio', 'objetivo')


class MetaInvalida(ValueError):
    pass


def janela_do_mes(mes, agora=None):
    """O mês inteiro — ou, se for o corrente, do dia 1 até hoje (para ter ritmo)."""
    from datetime import date

    hoje = (agora or agora_local()).date()
    mes = date(mes.year, mes.month, 1)
    if mes == hoje.replace(day=1):
        return mes_corrente()
    ultimo = calendar.monthrange(mes.year, mes.month)[1]
    return Janela(inicio=mes, fim=mes.replace(day=ultimo), rotulo='mês')


def _marcas_por_loja(lojas) -> dict:
    marcas = {}
    for marca in MarcaDaLoja.objects.filter(store__in=lojas).order_by('ordem', 'nome'):
        marcas.setdefault(marca.store_id, []).append(marca)
    return marcas


def metas_do_mes(user, mes=None, agora=None) -> dict:
    """Todas as metas do dono num mês: grupo, cada loja e cada marca, com o feito."""
    agora = agora or agora_local()
    todas = list(lojas_do_grupo(user))
    marcas = _marcas_por_loja(todas)
    janela = janela_do_mes(mes or agora.date(), agora)
    dados = _metas(user, todas, todas, marcas, agora, janela=janela)
    dados['lojas_disponiveis'] = [
        {'slug': loja.slug, 'nome': loja.name, 'logo_url': loja.get_logo_url() or '',
         'cor': _cor_da_loja(loja), 'marcas': _descricao_das_marcas(loja, marcas[loja.id])
         if marcas.get(loja.id) else []}
        for loja in todas
    ]
    return dados


def _valor_de_meta(campo: str, valor):
    if campo == 'objetivo':
        return str(valor or '').strip()[:140]
    if valor is None or valor == '':
        return None
    texto = str(valor).strip()
    if ',' in texto:
        texto = texto.replace('.', '').replace(',', '.')
    try:
        numero = Decimal(texto)
    except ArithmeticError:
        raise MetaInvalida('Número inválido.')
    if not numero.is_finite() or numero <= 0:
        raise MetaInvalida('A meta precisa ser maior que zero.')
    if campo == 'pedidos':
        return int(numero.to_integral_value(rounding=ROUND_HALF_UP))
    if numero >= Decimal('1e10'):
        raise MetaInvalida('Número grande demais.')
    return numero.quantize(CENTAVO, rounding=ROUND_HALF_UP)


def _escopo_da_meta(user, slug, chave_marca):
    """(loja, marca) do dono para o escopo pedido; grupo = (None, None)."""
    loja = marca = None
    if slug:
        loja = lojas_do_grupo(user).filter(slug=slug).first()
        if loja is None:
            raise MetaInvalida('Loja não encontrada.')
    if chave_marca:
        try:
            marca_id = int(str(chave_marca).split(':', 1)[1])
        except (IndexError, ValueError):
            raise MetaInvalida('Marca inválida.')
        marca = MarcaDaLoja.objects.filter(pk=marca_id, store=loja).first() if loja else None
        if marca is None:
            raise MetaInvalida('Essa marca não é dessa loja.')
    return loja, marca


def salvar_meta(user, escopo: dict, campo: str, valor):
    """Grava UM campo da meta do escopo; linha sem nada é apagada. Devolve a meta ou None."""
    if campo not in CAMPOS_DE_META:
        raise MetaInvalida('Campo inválido.')
    loja, marca = _escopo_da_meta(user, escopo.get('loja'), escopo.get('marca'))
    novo = _valor_de_meta(campo, valor)
    mes = escopo['mes'].replace(day=1)
    meta = MetaDoMes.objects.filter(dono=user, store=loja, marca=marca, mes=mes).first()
    if meta is None:
        if novo in (None, ''):
            return None
        meta = MetaDoMes(dono=user, store=loja, marca=marca, mes=mes)
    setattr(meta, campo, novo)
    vazia = all(getattr(meta, c) is None for c in ('faturamento', 'pedidos', 'ticket_medio')) and not meta.objetivo
    if vazia:
        if meta.pk:
            meta.delete()
        meta = None
    else:
        meta.save()
    invalidar_cache_do_grupo(user.id)
    return meta
