"""A casa: lojas do mesmo dono e do mesmo grupo de marcas, a loja-base e os entregadores.

Grupo = mesma regra de `outras_marcas`/`sacola_da_casa`: lojas ativas com o mesmo
`owner_id` e o mesmo `metadata['grupo_de_marcas']`. Sem grupo, a loja sozinha.
"""
from apps.core.utils import normalize_phone_number
from apps.stores.models import Entregador, Store


def lojas_do_grupo(loja: Store) -> list[Store]:
    grupo = (loja.metadata or {}).get('grupo_de_marcas')
    if not grupo or not loja.owner_id:
        return [loja]
    irmas = list(Store.objects.filter(owner_id=loja.owner_id, status='active', metadata__grupo_de_marcas=grupo))
    if all(s.pk != loja.pk for s in irmas):
        irmas.append(loja)
    return sorted(irmas, key=lambda s: s.name)


def loja_base(loja: Store) -> Store:
    """De onde as rotas saem: `metadata['entregas']['loja_base']` se for do grupo; senão a própria."""
    slug = ((loja.metadata or {}).get('entregas') or {}).get('loja_base')
    if slug and slug != loja.slug:
        for s in lojas_do_grupo(loja):
            if s.slug == slug:
                return s
    return loja


def _chave(telefone: str) -> str:
    try:
        return normalize_phone_number(telefone or '') or ''
    except Exception:
        return ''


def entregadores_do_grupo(base: Store) -> list[Entregador]:
    """Ativos do grupo, um por telefone (o registro da base primeiro)."""
    todos = Entregador.objects.filter(store__in=lojas_do_grupo(base), is_active=True)
    todos = sorted(todos, key=lambda e: (e.store_id != base.pk, e.nome, str(e.pk)))
    vistos, escolhidos = set(), []
    for e in todos:
        chave = _chave(e.telefone)
        if chave and chave in vistos:
            continue
        vistos.add(chave) if chave else None
        escolhidos.append(e)
    return sorted(escolhidos, key=lambda e: (e.nome, str(e.pk)))


def registros_do_entregador(entregador: Entregador) -> list[Entregador]:
    """O mesmo motoboy cadastrado em várias lojas do grupo (mesmo telefone)."""
    chave = _chave(entregador.telefone)
    if not chave:
        return [entregador]
    candidatos = Entregador.objects.filter(store__in=lojas_do_grupo(entregador.store), is_active=True)
    mesmos = [e for e in candidatos if _chave(e.telefone) == chave]
    if all(e.pk != entregador.pk for e in mesmos):
        mesmos.append(entregador)
    return mesmos
