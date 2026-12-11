"""Link do Google Maps: o PINO (!3d!4d) é o lugar; o @lat,lng é o centro da tela.

11/12, pedido da Milla (Colégio Adventista de Palmas): o link curto resolvia
para uma URL com os dois, e o parser lia primeiro o `@` — 4 km a oeste do
colégio. Cotar ou gravar esse ponto manda o entregador para outro bairro.
O painel (parseCoords.ts) já testa o pino primeiro; o servidor ficou para trás.
"""
from unittest import mock

from apps.stores.api.views.storefront_views import _coords_from_maps_url

URL_DO_COLEGIO = (
    'https://www.google.com/maps/place/Col%C3%A9gio+Adventista+de+Palmas/'
    '@-10.1949773,-48.3494539,14z/data=!4m6!3m5!1s0x0:0x0!8m2!3d-10.1949773!4d-48.3113451'
)


def test_pino_vence_o_centro_da_tela():
    assert _coords_from_maps_url(URL_DO_COLEGIO) == (-10.1949773, -48.3113451)


def test_link_curto_resolvido_tambem_usa_o_pino():
    resposta = mock.Mock(text='')
    with mock.patch('apps.stores.services.nome_do_lugar.seguir_link_do_maps',
                    return_value=(URL_DO_COLEGIO, resposta)):
        assert _coords_from_maps_url('https://maps.app.goo.gl/LaJr4qZTMQ1XVXtB6') == (-10.1949773, -48.3113451)


def test_sem_pino_ainda_le_query_e_depois_o_centro():
    assert _coords_from_maps_url('https://maps.google.com/?q=-10.2,-48.3') == (-10.2, -48.3)
    assert _coords_from_maps_url('https://www.google.com/maps/@-10.25,-48.33,15z') == (-10.25, -48.33)
