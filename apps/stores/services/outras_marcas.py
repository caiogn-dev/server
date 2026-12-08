"""Marcas do mesmo grupo, para a faixa "Conheça nossas outras marcas" do cardápio.

Configuração no metadata da loja:
- `grupo_de_marcas`: chave do grupo (mesma chave = mesma família);
- `ordem_no_grupo`: posição na faixa;
- `link_da_marca`: opcional, troca o cardápio por um link externo
  (ex.: Agrião aponta para o Prefiro enquanto o cardápio dela não está pronto).

Só entram lojas ativas do MESMO dono: a chave sozinha não pode puxar loja alheia.
"""
import re

from apps.stores.models import Store


def _link_externo(loja):
    link = str((loja.metadata or {}).get('link_da_marca') or '').strip()
    return link if link.startswith(('https://', 'http://')) else ''


def _chamada(loja):
    """Frase do card: a do topo do cardápio dela; sem frase, a descrição.

    08/12: o card virou "Conheça nossas marcas" com descrição da loja — a
    Ivoneth não tem slogan, mas tem descrição, e o card dela ficava mudo.
    """
    pitch = str((loja.metadata or {}).get('catalog_pitch') or '').strip()
    frase = pitch or (loja.tagline or '').strip()
    if not frase:
        frase = ' '.join(str(loja.description or '').split())
    return frase[:120]


def _cor(loja):
    """Cor da marca para o card (08/12). Só hex #RRGGBB entra no CSS da vitrine."""
    cor = str(loja.primary_color or '').strip()
    return cor if re.fullmatch(r'#[0-9a-fA-F]{6}', cor) else ''


def outras_marcas(loja):
    grupo = (loja.metadata or {}).get('grupo_de_marcas')
    if not grupo or not loja.owner_id:
        return []
    irmas = (
        Store.objects
        .filter(owner_id=loja.owner_id, status='active', metadata__grupo_de_marcas=grupo)
        .exclude(pk=loja.pk)
    )
    irmas = sorted(irmas, key=lambda s: ((s.metadata or {}).get('ordem_no_grupo') or 0, s.name))
    return [
        {
            'slug': s.slug,
            'nome': s.name,
            'logo_url': s.get_logo_url() or '',
            'url': _link_externo(s) or f'/{s.slug}',
            # Legenda do cartão (07/12): a mesma frase do topo do cardápio
            # dela — "Cardápio no Cardapidex" em toda marca não dizia nada.
            'chamada': _chamada(s),
            'cor': _cor(s),
        }
        for s in irmas
    ]
