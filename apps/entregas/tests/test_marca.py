import pytest

from apps.entregas.regras import COR_NEUTRA
from apps.entregas.services.marca import marca_do_pedido, sigla_de
from apps.entregas.tests.util import _pedido

pytestmark = pytest.mark.django_db


def test_submarca_do_ifood_configurada(agriao):
    agriao.metadata = {**agriao.metadata, 'marcas_do_ifood': {'Santa Parmê': {'sigla': 'SP', 'cor': '#B91C1C'}}}
    agriao.save()
    p = _pedido(agriao, source='ifood', metadata={'ifood': {'marca': 'Santa Parmê', 'numero': '7657'}})
    assert marca_do_pedido(p) == {
        'nome': 'Santa Parmê', 'sigla': 'SP', 'cor': '#B91C1C', 'canal': 'ifood', 'numero_no_canal': '7657',
    }


def test_submarca_sem_configuracao_usa_iniciais_e_cor_neutra(agriao):
    p = _pedido(agriao, source='ifood', metadata={'ifood': {'marca': 'Santa Parmê', 'numero': '1'}})
    m = marca_do_pedido(p)
    assert (m['sigla'], m['cor']) == ('SP', COR_NEUTRA)


def test_ifood_sem_submarca_e_a_loja(agriao):
    p = _pedido(agriao, source='ifood', metadata={'ifood': {'marca': '', 'numero': '9'}})
    m = marca_do_pedido(p)
    assert (m['nome'], m['numero_no_canal'], m['canal']) == ('Agrião Comida Saudável', '9', 'ifood')


def test_pedido_do_site(ce):
    m = marca_do_pedido(_pedido(ce, source='web', order_number='CE-1'))
    assert m == {'nome': 'Cê Saladas', 'sigla': 'CS', 'cor': '#16A34A', 'canal': 'proprio', 'numero_no_canal': 'CE-1'}


def test_pedido_da_99_usa_o_numero_da_99(ce):
    m = marca_do_pedido(_pedido(ce, source='99food', metadata={'99food': {'numero': 199004}}))
    assert (m['canal'], m['numero_no_canal']) == ('99food', '199004')


def test_cor_preta_padrao_vira_neutra(ce):
    ce.primary_color = '#000000'
    ce.save()
    assert marca_do_pedido(_pedido(ce))['cor'] == COR_NEUTRA


@pytest.mark.parametrize('nome,sigla', [
    ('Escondidão', 'ES'), ('Agrião Comida Saudável', 'AC'), ('Casa da Massa', 'CM'), ('Cê Saladas', 'CS'),
])
def test_sigla(nome, sigla):
    assert sigla_de(nome) == sigla
