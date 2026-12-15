"""Link que o sistema não gerou não sai para o cliente.

15/12 12:29, Cê Saladas. O Yuri pediu para pagar o plano com LeCard (que a loja
não aceita) e o robô mandou "👉 https://lecard.app/ce-saladas/plano-mensal" —
endereço inventado, que não existe. Até aqui a resposta do modelo ia direto
para o cliente com qualquer URL dentro.

Medido nas mensagens enviadas dos últimos 60 dias: os links legítimos são do
Cardapidex, do Google Maps, do Mercado Pago, da Vólus e dos domínios próprios
das lojas. `lecard.app` apareceu uma vez — nesta conversa.

Resposta com link fora da lista vira falha da IA (o mesmo caminho do
raciocínio vazado): não sai, e a conversa fica com o atendente.
"""
import pytest

from apps.agents.services.resposta_do_modelo import (
    RespostaDoModeloInvalida,
    links_fora_da_lista,
    texto_para_o_cliente,
)
from apps.stores.tests.factories import make_store

LINK_DO_YURI = (
    'O link do lecard pra assinar o plano **Mensal** é este:\n'
    '👉 https://lecard.app/ce-saladas/plano-mensal\n'
    'Você abre, escolhe a forma de pagamento e finaliza por lá.'
)


@pytest.mark.django_db
def test_o_link_inventado_do_yuri_nao_sai():
    with pytest.raises(RespostaDoModeloInvalida) as erro:
        texto_para_o_cliente(LINK_DO_YURI, 'stop')
    assert erro.value.motivo == 'link_fora_da_lista'


@pytest.mark.django_db
def test_lista_o_link_de_fora():
    assert links_fora_da_lista(LINK_DO_YURI) == ['https://lecard.app/ce-saladas/plano-mensal']


@pytest.mark.parametrize('texto', [
    'Assina por aqui: https://cardapidex.com.br/ce-saladas/assinar',
    'Cardápio: https://cardapidex.com.br/ce-saladas.',
    'Pague aqui (https://www.mercadopago.com.br/checkout/v1/redirect?pref_id=1)',
    'Link curto: https://mpago.la/2abc e https://mpago.li/x',
    'Estamos aqui: https://maps.app.goo.gl/i1Vcfc5fDj45Ja9U7',
    'Rota: https://www.google.com/maps/dir/?api=1&destination=-10.2,-48.3',
    'Avalie: https://g.page/r/abc/review',
    'Vale: https://empresa.volus.com/pagar/123',
    'Fale no zap: https://wa.me/5563991386719',
    'Sem link nenhum, só texto.',
])
def test_links_que_o_sistema_manda_passam(texto):
    # Sem banco: link da plataforma não precisa consultar loja nenhuma.
    assert links_fora_da_lista(texto) == []
    assert texto_para_o_cliente(texto, 'stop')


@pytest.mark.django_db
def test_dominio_proprio_da_loja_passa():
    make_store(slug='ce-dominio', custom_domain='cesaladas.com.br')
    assert links_fora_da_lista('Site: https://cesaladas.com.br e https://www.cesaladas.com.br/cardapio') == []


@pytest.mark.django_db
def test_site_cadastrado_da_loja_passa():
    make_store(slug='ivo-site', website_url='https://conecta.ivonethbanqueteria.com.br/')
    assert links_fora_da_lista('Veja: https://conecta.ivonethbanqueteria.com.br/menu') == []


@pytest.mark.django_db
def test_dominio_parecido_nao_engana():
    """`cardapidex.com.br.golpe.io` termina em outra coisa — não é nosso."""
    assert links_fora_da_lista('https://cardapidex.com.br.golpe.io/pix') == [
        'https://cardapidex.com.br.golpe.io/pix'
    ]
    assert links_fora_da_lista('https://fakecardapidex.com.br/x') == ['https://fakecardapidex.com.br/x']


@pytest.mark.django_db
def test_link_sem_https_tambem_conta():
    assert links_fora_da_lista('acessa www.lecard.app/plano') == ['www.lecard.app/plano']
