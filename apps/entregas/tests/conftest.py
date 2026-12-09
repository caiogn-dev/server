from decimal import Decimal
from unittest.mock import Mock

import pytest

from apps.stores.models import Entregador, Store
from apps.stores.services.geo.google_provider import GoogleMapsProvider
from apps.stores.tests.factories import make_store

SEDE = {'latitude': Decimal('-10.1852683'), 'longitude': Decimal('-48.3036368')}


@pytest.fixture(autouse=True)
def sem_google(monkeypatch):
    """O .env traz a chave real do Maps: teste nenhum chama o Google."""
    monkeypatch.setattr(GoogleMapsProvider, 'route_with_stops', lambda *a, **k: None, raising=False)


@pytest.fixture(autouse=True)
def cache_limpo():
    """Recomendação e traçado ficam no cache: um teste não herda o do outro."""
    from django.core.cache import cache
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def sem_whatsapp(monkeypatch):
    try:
        from apps.entregas.services import fluxo
    except ImportError:
        yield None
        return
    envio = Mock(return_value='wamid')
    monkeypatch.setattr(fluxo, 'enviar_texto_ao_entregador', envio)
    yield envio


@pytest.fixture
def ce(db):
    return make_store(name='Cê Saladas', primary_color='#16A34A', metadata={'grupo_de_marcas': 'g'}, **SEDE)


@pytest.fixture
def agriao(ce):
    return Store.objects.create(
        name='Agrião Comida Saudável', slug='agriao-teste', owner=ce.owner, status='active',
        metadata={'grupo_de_marcas': 'g', 'entregas': {'loja_base': ce.slug}}, **SEDE,
    )


@pytest.fixture
def vizinha(db):
    return make_store(name='Vizinha', metadata={'grupo_de_marcas': 'g'}, **SEDE)


@pytest.fixture
def felipe(ce):
    return Entregador.objects.create(store=ce, nome='Felipe', telefone='63988880000', no_turno=True)


@pytest.fixture
def guilhermy(ce):
    return Entregador.objects.create(store=ce, nome='Guilhermy', telefone='63999990000', no_turno=True)


@pytest.fixture
def rota_com_parada(ce, felipe):
    """Fábrica: põe o pedido numa parada de uma rota criada direto pelos modelos."""
    from apps.entregas.models import Parada, Rota
    from apps.entregas.tests.util import HOJE

    def fazer(pedido, *, status_parada='pendente', status_rota='enviada', entregador=None):
        numero = (Rota.objects.filter(loja=ce, dia=HOJE).count() or 0) + 1
        rota = Rota.objects.create(loja=ce, entregador=entregador or felipe, dia=HOJE, numero=numero, status=status_rota)
        parada = Parada.objects.create(rota=rota, ordem=1, status=status_parada,
                                       lat=pedido.delivery_lat, lng=pedido.delivery_lng)
        parada.pedidos.add(pedido)
        return rota, parada
    return fazer
