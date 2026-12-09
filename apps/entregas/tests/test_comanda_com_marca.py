import pytest

from apps.entregas.tests.util import _pedido
from apps.stores.services.print_service import payload_do_pedido

pytestmark = pytest.mark.django_db


def test_comanda_do_ifood_sai_com_a_submarca(agriao):
    p = _pedido(agriao, source='ifood', metadata={'ifood': {'marca': 'Santa Parmê', 'numero': '7657'}})
    payload = payload_do_pedido(p, template='padrao')
    assert payload['store']['name'] == 'Santa Parmê' and payload['store']['slug'] == agriao.slug


def test_comanda_do_site_continua_com_a_loja(ce):
    assert payload_do_pedido(_pedido(ce, source='web'), template='padrao')['store']['name'] == 'Cê Saladas'


def test_ifood_sem_marca_continua_com_a_loja(agriao):
    p = _pedido(agriao, source='ifood', metadata={'ifood': {'numero': '1'}})
    assert payload_do_pedido(p, template='padrao')['store']['name'] == 'Agrião Comida Saudável'
