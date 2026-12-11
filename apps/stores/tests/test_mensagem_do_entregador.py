"""Mensagem pronta para o entregador (22/10).

O dono mandava à mão no WhatsApp: cliente + telefone, endereço, CEP, link do
mapa — e, se for cobrar, quanto e como (maquininha, dinheiro e troco).
"""
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import pytest
from rest_framework.test import APIClient

from apps.stores.models import Entregador, StoreOrder
from apps.stores.services.mensagem_do_entregador import texto_para_entregador
from apps.stores.tests.factories import make_store

pytestmark = pytest.mark.django_db

ENDERECO = {
    'street': 'Quadra 505 Sul, Alameda 18', 'number': '8', 'complement': '',
    'neighborhood': 'Plano Diretor Sul', 'city': 'Palmas', 'state': 'TO',
    'zip_code': '77016458', 'lat': -10.2, 'lng': -48.33,
}


@pytest.fixture
def loja():
    return make_store(name='Cê Saladas')


def _pedido(loja, **campos):
    dados = {
        'order_number': 'CE-2610227062', 'customer_name': 'ALINE NASCHE', 'customer_phone': '5511975373744',
        'total': Decimal('80.91'), 'subtotal': Decimal('70.91'), 'delivery_fee': Decimal('10'),
        'status': 'confirmed', 'payment_status': 'pending', 'delivery_method': 'delivery',
        'payment_method': 'card_on_delivery', 'delivery_address': ENDERECO,
        'delivery_lat': Decimal('-10.200000'), 'delivery_lng': Decimal('-48.330000'),
        **campos,
    }
    return StoreOrder.objects.create(store=loja, **dados)


def test_cliente_endereco_cep_e_mapa(loja):
    texto = texto_para_entregador(_pedido(loja))
    assert 'ALINE NASCHE - +55 (11) 97537-3744' in texto
    assert 'Quadra 505 Sul, Alameda 18' in texto
    assert '77016458' in texto
    assert 'https://maps.google.com/?q=-10.2,-48.33' in texto


def test_maquininha_diz_quanto_cobrar(loja):
    texto = texto_para_entregador(_pedido(loja))
    assert 'COBRAR R$ 80,91' in texto
    assert 'levar maquininha' in texto.lower()


def test_dinheiro_com_troco(loja):
    texto = texto_para_entregador(_pedido(loja, payment_method='cash', change_for=Decimal('100')))
    assert 'COBRAR R$ 80,91' in texto
    assert 'Dinheiro' in texto
    assert 'Troco para R$ 100,00' in texto
    assert 'levar R$ 19,09' in texto


def test_pago_nao_cobra(loja):
    texto = texto_para_entregador(_pedido(loja, payment_method='pix', payment_status='paid'))
    assert 'COBRAR' not in texto
    assert 'Pago' in texto


def test_sem_coordenada_usa_o_endereco_no_mapa(loja):
    texto = texto_para_entregador(_pedido(loja, delivery_lat=None, delivery_lng=None,
                                          delivery_address={**ENDERECO, 'lat': None, 'lng': None}))
    assert 'https://maps.google.com/?q=' in texto
    assert 'Palmas' in texto.split('?q=')[1].replace('+', ' ').replace('%20', ' ')


def test_referencia_entra(loja):
    texto = texto_para_entregador(_pedido(loja, delivery_notes='Portão azul'))
    assert 'Ref: Portão azul' in texto


# 11/12: a rota do iFood levava a observação inteira — "PIX PIX (pago online)
# R$ 49,90 | Cupom R$ 3,99 (loja R$ 3,99)", CEP 00000000 e o número interno
# repetido embaixo da sacola. O entregador só precisa achar a sacola, a casa,
# ligar para o cliente e saber se cobra.

NOTAS_DO_IFOOD = (
    'Ligar para 0800 711 8080 código 50965170 | Código de coleta: 6958 | '
    'PIX PIX (pago online) R$ 49,90 | Cupom R$ 3,99 (loja R$ 3,99) | CPF/CNPJ na nota: 12345678900'
)


def _do_ifood(loja, **campos):
    return _pedido(loja, **{
        'source': 'ifood', 'order_number': 'AGR2612111234', 'payment_status': 'paid',
        'payment_method': 'ifood', 'customer_phone': '', 'delivery_notes': NOTAS_DO_IFOOD,
        'metadata': {'ifood': {'numero': '1567'}}, **campos,
    })


def test_ifood_abre_com_a_sacola_e_sem_o_numero_interno(loja):
    texto = texto_para_entregador(_do_ifood(loja))
    assert texto.splitlines()[0] == '*Cê Saladas · iFood #1567*'
    assert 'AGR2612111234' not in texto


def test_ifood_sem_preco_cupom_cpf_nem_codigo_de_coleta(loja):
    texto = texto_para_entregador(_do_ifood(loja))
    for lixo in ('R$', 'Cupom', 'pago online', 'CPF', 'coleta'):
        assert lixo not in texto, lixo
    assert 'Ligar para 0800 711 8080 código 50965170' in texto
    assert 'não cobrar' in texto


def test_codigo_de_entrega_e_texto_do_cliente_ficam(loja):
    texto = texto_para_entregador(_do_ifood(
        loja, delivery_notes='Código de entrega: 4321 | Casa de esquina, portão preto | Crédito VISA (pago online) R$ 61,90'))
    assert 'Código de entrega: 4321' in texto
    assert 'Ref: Casa de esquina, portão preto' in texto
    assert 'VISA' not in texto


def test_cep_zerado_nao_aparece(loja):
    texto = texto_para_entregador(_pedido(loja, delivery_address={**ENDERECO, 'zip_code': '00000000'}))
    assert '00000000' not in texto


def test_pedido_da_loja_numa_linha_so_e_sem_linha_em_branco(loja):
    texto = texto_para_entregador(_pedido(loja))
    assert texto.splitlines()[0] == '*Cê Saladas · Pedido CE-2610227062*'
    assert '\n\n' not in texto


def test_a_cobrar_e_o_unico_preco(loja):
    texto = texto_para_entregador(_pedido(loja, payment_method='cash', change_for=Decimal('100')))
    precos = [linha for linha in texto.splitlines() if 'R$' in linha]
    assert len(precos) == 2 and 'COBRAR R$ 80,91' in precos[0] and 'Troco para R$ 100,00' in precos[1]


def test_api_devolve_texto_e_link_do_whatsapp_do_entregador(loja):
    joao = Entregador.objects.create(store=loja, nome='João', telefone='63 99999-0000')
    pedido = _pedido(loja, entregador=joao)
    api = APIClient()
    api.force_authenticate(user=loja.owner)
    r = api.get(f'/api/v1/stores/{loja.slug}/pedidos/{pedido.id}/entregador/')
    assert r.status_code == 200, r.content
    corpo = r.json()
    assert 'COBRAR R$ 80,91' in corpo['texto']
    link = urlparse(corpo['whatsapp'])
    assert link.netloc == 'wa.me' and link.path == '/5563999990000'
    assert parse_qs(link.query)['text'][0] == corpo['texto']


def test_api_sem_entregador_abre_whatsapp_para_escolher_contato(loja):
    pedido = _pedido(loja)
    api = APIClient()
    api.force_authenticate(user=loja.owner)
    corpo = api.get(f'/api/v1/stores/{loja.slug}/pedidos/{pedido.id}/entregador/').json()
    assert urlparse(corpo['whatsapp']).path == '/'


def test_api_outra_loja_nao_ve(loja):
    pedido = _pedido(loja)
    vizinha = make_store()
    api = APIClient()
    api.force_authenticate(user=vizinha.owner)
    assert api.get(f'/api/v1/stores/{loja.slug}/pedidos/{pedido.id}/entregador/').status_code in (403, 404)


class TestEnviarPeloWhatsAppDaLoja:
    """POST …/entregador/enviar/: mensagem normal pela API, só na janela de 24 h."""

    def _url(self, loja, pedido):
        return f'/api/v1/stores/{loja.slug}/pedidos/{pedido.id}/entregador/enviar/'

    def _api(self, loja):
        api = APIClient()
        api.force_authenticate(user=loja.owner)
        return api

    @pytest.fixture(autouse=True)
    def _loja_com_whatsapp(self):
        from unittest.mock import MagicMock, PropertyMock, patch

        from apps.stores.models import Store
        with patch.object(Store, 'whatsapp_account', new_callable=PropertyMock,
                          return_value=MagicMock(id='conta-1')):
            yield

    def test_janela_aberta_manda_o_texto(self, loja):
        from unittest.mock import MagicMock, patch
        joao = Entregador.objects.create(store=loja, nome='João', telefone='63 99999-0000')
        pedido = _pedido(loja, entregador=joao)
        enviado = MagicMock(status='sent', whatsapp_message_id='wamid.1')
        with patch('apps.automation.mensageiro.janela.aberta', return_value=True), \
                patch('apps.whatsapp.services.message_service.MessageService.send_text_message',
                      return_value=enviado) as envio:
            r = self._api(loja).post(self._url(loja, pedido))
        assert r.status_code == 200, r.content
        kwargs = envio.call_args.kwargs
        assert kwargs['to'] == '5563999990000'
        assert 'COBRAR R$ 80,91' in kwargs['text']

    def test_janela_fechada_explica_e_nao_tenta(self, loja):
        from unittest.mock import patch
        joao = Entregador.objects.create(store=loja, nome='João', telefone='63 99999-0000')
        pedido = _pedido(loja, entregador=joao)
        with patch('apps.automation.mensageiro.janela.aberta', return_value=False), \
                patch('apps.whatsapp.services.message_service.MessageService.send_text_message') as envio:
            r = self._api(loja).post(self._url(loja, pedido))
        assert r.status_code == 409
        assert '24 h' in r.json()['detail']
        envio.assert_not_called()

    def test_sem_entregador_ou_sem_telefone(self, loja):
        pedido = _pedido(loja)
        assert self._api(loja).post(self._url(loja, pedido)).status_code == 409
        semfone = Entregador.objects.create(store=loja, nome='Zé', telefone='')
        pedido2 = _pedido(loja, order_number='CE-2', entregador=semfone)
        r = self._api(loja).post(self._url(loja, pedido2))
        assert r.status_code == 409 and 'WhatsApp' in r.json()['detail']
