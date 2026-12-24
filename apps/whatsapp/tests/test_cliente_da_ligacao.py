"""Quem está ligando? (dono, 24/12: "ele não puxa contexto de cliente").

No teste real o Dex gastou ~25 s pedindo e soletrando o WhatsApp de quem
ligava, e tratou um cliente da casa como desconhecido. Agora, antes de
atender, a ElevenLabs chama `POST /ligacao/<loja>/inicio/` com o número de quem
liga (`caller_id`) e recebe variáveis para o roteiro:

- `saudacao` / `cliente_nome`: "Oi, Maria!" — só o primeiro nome;
- `ultimo_pedido`: o que a pessoa pediu da última vez, nesta loja;
- `endereco_salvo`: só a QUADRA ("307 Norte"). O endereço completo nunca vai
  para o agente: quem disser "o mesmo de sempre" manda `usar_endereco_salvo`
  e o servidor usa o endereço e o PINO do último pedido;
- `cliente_ref`: o telefone ASSINADO por esta loja. A ElevenLabs devolve nas
  ferramentas sozinha (variável dinâmica, não o modelo); com ela o pedido sai
  para o WhatsApp de quem ligou sem perguntar o número.

Se a consulta falhar, a ligação NÃO pode cair: a ElevenLabs não atende quando
o webhook de início dá erro. Toda falha volta 200 com as variáveis vazias.
"""
import hashlib
from decimal import Decimal
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from apps.stores.models import StoreOrder, StoreOrderItem
from apps.stores.tests.factories import make_product, make_store
from apps.whatsapp.models import WhatsAppAccount
from apps.whatsapp.services import cliente_da_ligacao

CHAVE = 'chave-de-teste-da-ligacao-0123456789abcdef'
TELEFONE = '5563981110001'
ENDERECO = 'Quadra 307 Norte, Alameda 5, Lote 10, Palmas - TO'
VARIAVEIS = {
    'saudacao', 'cliente_nome', 'cliente_final', 'cliente_ref',
    'ultimo_pedido', 'endereco_salvo', 'pedidos_na_loja',
}

COTAR = 'apps.stores.services.unified_delivery_service.UnifiedDeliveryService.calculate_delivery_fee'
GERAR_PIX = 'apps.whatsapp.services.order_service.WhatsAppOrderService._generate_pix'
TEXTO = 'apps.whatsapp.services.message_service.MessageService.send_text_message'
MODELO = 'apps.whatsapp.services.message_service.MessageService.send_template_message'
PIX_OK = {'success': True, 'pix_code': '000201pix', 'payment_id': 'mp-1'}
COTACAO_OK = {
    'success': True, 'fee': Decimal('8.00'), 'distance_km': 3.2, 'duration_minutes': 25,
    'lat': -10.181, 'lng': -48.331, 'raw_address': ENDERECO,
    'address_components': {'street': 'Alameda 5', 'city': 'Palmas'},
    'coordinate_source': 'pin', 'zone_name': 'Raio', 'reason': '',
}


def _com_chave(loja):
    loja.metadata = {'atendimento': {'ligacao_chave_sha256': hashlib.sha256(CHAVE.encode()).hexdigest()}}
    loja.save(update_fields=['metadata'])
    return loja


@pytest.fixture
def loja(db):
    conta = WhatsAppAccount.objects.create(name='Cê', phone_number_id='PH-CLI', waba_id='WABA-CLI')
    return _com_chave(make_store(name='Cê Teste', city='Palmas', whatsapp_account=conta))


@pytest.fixture
def api():
    cliente = APIClient()
    cliente.credentials(HTTP_X_DEX_CHAVE=CHAVE)
    return cliente


def _url(loja, o_que):
    return f'/api/v1/whatsapp/ligacao/{loja.slug}/{o_que}/'


def _pedido_antigo(loja, *, nome='Maria Souza', telefone=TELEFONE, itens=('Queridinha',),
                   entrega=True, status=StoreOrder.OrderStatus.DELIVERED, lat=-10.181, lng=-48.331):
    pedido = StoreOrder.objects.create(
        store=loja, customer_name=nome, customer_phone=telefone,
        subtotal=Decimal('30'), total=Decimal('38'), status=status,
        delivery_method='delivery' if entrega else 'pickup',
        delivery_address={'raw_address': ENDERECO, 'lat': lat, 'lng': lng} if entrega else {},
        delivery_lat=lat if entrega else None, delivery_lng=lng if entrega else None,
    )
    for nome_do_item in itens:
        StoreOrderItem.objects.create(
            order=pedido, product_name=nome_do_item, unit_price=Decimal('30'), quantity=1, subtotal=Decimal('30'),
        )
    return pedido


def _inicio(loja, api, caller_id=TELEFONE):
    resposta = api.post(
        _url(loja, 'inicio'),
        {'caller_id': caller_id, 'agent_id': 'agent_x', 'called_number': '+15554044637', 'call_sid': 'c1'},
        format='json',
    )
    assert resposta.status_code == 200, resposta.content
    corpo = resposta.json()
    assert corpo['type'] == 'conversation_initiation_client_data'
    # A ElevenLabs exige TODAS as variáveis do roteiro, sempre.
    assert set(corpo['dynamic_variables']) == VARIAVEIS
    return corpo


@pytest.mark.django_db
class TestInicioDaLigacao:
    def test_sem_chave_nao_entra(self, loja):
        assert APIClient().post(_url(loja, 'inicio'), {'caller_id': TELEFONE}, format='json').status_code == 403

    def test_cliente_da_casa_chega_com_nome_ultimo_pedido_e_quadra(self, loja, api):
        _pedido_antigo(loja, itens=('Salada Frango',))
        _pedido_antigo(loja, itens=('Queridinha', 'Coca Zero'))

        corpo = _inicio(loja, api, caller_id='+5563981110001')
        dados = corpo['dynamic_variables']

        assert dados['saudacao'] == 'Oi, Maria!'
        assert dados['cliente_nome'] == 'Maria'
        assert dados['cliente_final'] == '0001'
        assert 'Queridinha' in dados['ultimo_pedido'] and 'Coca Zero' in dados['ultimo_pedido']
        assert 'Salada Frango' not in dados['ultimo_pedido']
        assert dados['endereco_salvo'] == '307 Norte'
        assert dados['pedidos_na_loja'] == '2'
        assert dados['cliente_ref']

    def test_endereco_completo_nao_vai_para_o_agente(self, loja, api):
        _pedido_antigo(loja)
        corpo = _inicio(loja, api)
        assert 'Alameda' not in str(corpo) and 'Lote' not in str(corpo)

    def test_numero_sem_o_nono_digito_acha_o_cliente(self, loja, api):
        # O WhatsApp manda o número na forma antiga (sem o 9).
        _pedido_antigo(loja)
        dados = _inicio(loja, api, caller_id='556381110001')['dynamic_variables']
        assert dados['cliente_nome'] == 'Maria'
        assert dados['pedidos_na_loja'] == '1'

    def test_cliente_novo_ganha_ref_e_saudacao_neutra(self, loja, api):
        dados = _inicio(loja, api)['dynamic_variables']
        assert dados['saudacao'] == 'Oi!'
        assert dados['cliente_nome'] == ''
        assert dados['ultimo_pedido'] == '' and dados['endereco_salvo'] == ''
        assert dados['pedidos_na_loja'] == '0'
        assert dados['cliente_final'] == '0001'
        assert dados['cliente_ref']  # o pedido vai pro número de quem ligou

    @pytest.mark.parametrize('caller_id', ['', 'anonymous', '+15554044637'])
    def test_sem_numero_brasileiro_nao_inventa_cliente(self, loja, api, caller_id):
        dados = _inicio(loja, api, caller_id=caller_id)['dynamic_variables']
        assert dados['cliente_ref'] == ''
        assert dados['cliente_final'] == ''
        assert dados['saudacao'] == 'Oi!'

    def test_pedido_de_outra_loja_nao_aparece(self, loja, api):
        outra = make_store(name='Outra Loja', city='Palmas')
        _pedido_antigo(outra, itens=('Pizza',))
        dados = _inicio(loja, api)['dynamic_variables']
        assert dados['ultimo_pedido'] == ''
        assert dados['endereco_salvo'] == ''
        assert dados['pedidos_na_loja'] == '0'

    def test_pedido_cancelado_nao_e_o_ultimo_pedido(self, loja, api):
        _pedido_antigo(loja, itens=('Queridinha',))
        _pedido_antigo(loja, itens=('Camarão',), status=StoreOrder.OrderStatus.CANCELLED)
        dados = _inicio(loja, api)['dynamic_variables']
        assert 'Queridinha' in dados['ultimo_pedido']
        assert 'Camarão' not in dados['ultimo_pedido']
        assert dados['pedidos_na_loja'] == '1'

    def test_retirada_nao_vira_endereco_salvo(self, loja, api):
        _pedido_antigo(loja, entrega=False)
        dados = _inicio(loja, api)['dynamic_variables']
        assert dados['endereco_salvo'] == ''

    def test_falha_interna_nao_derruba_a_ligacao(self, loja, api):
        with patch.object(cliente_da_ligacao, '_historico', side_effect=RuntimeError('banco caiu')):
            dados = _inicio(loja, api)['dynamic_variables']
        assert dados['saudacao'] == 'Oi!'
        assert dados['cliente_ref'] == ''


@pytest.mark.django_db
class TestRefDoCliente:
    def test_ref_volta_o_telefone_na_mesma_loja(self, loja):
        ref = cliente_da_ligacao.ref_do_telefone(loja, TELEFONE)
        assert cliente_da_ligacao.telefone_da_ref(loja, ref) == TELEFONE

    def test_ref_de_outra_loja_nao_vale(self, loja):
        outra = make_store(name='Outra', city='Palmas')
        ref = cliente_da_ligacao.ref_do_telefone(outra, TELEFONE)
        assert cliente_da_ligacao.telefone_da_ref(loja, ref) == ''

    @pytest.mark.parametrize('ref', ['', 'lixo', None, '{{cliente_ref}}'])
    def test_ref_forjada_ou_vazia_nao_vale(self, loja, ref):
        assert cliente_da_ligacao.telefone_da_ref(loja, ref) == ''

    def test_ref_adulterada_nao_vale(self, loja):
        ref = cliente_da_ligacao.ref_do_telefone(loja, TELEFONE)
        assert cliente_da_ligacao.telefone_da_ref(loja, ref[:-2] + 'xx') == ''


@pytest.mark.django_db
class TestPedidoComOClienteDaLigacao:
    @pytest.fixture(autouse=True)
    def _cardapio(self, loja):
        self.salada = make_product(loja, name='Salada Queridinha', price=Decimal('30.00'))

    def _pedido(self, loja, api, **extra):
        corpo = {
            'nome': 'Maria',
            'itens': [{'produto_id': str(self.salada.id), 'quantidade': 1}],
            'entrega': 'retirada',
            **extra,
        }
        return api.post(_url(loja, 'pedido'), corpo, format='json').json()

    def test_sem_telefone_usa_o_numero_de_quem_ligou(self, loja, api):
        ref = cliente_da_ligacao.ref_do_telefone(loja, TELEFONE)
        with patch(GERAR_PIX, return_value=PIX_OK), patch(TEXTO), patch(MODELO):
            dados = self._pedido(loja, api, cliente_ref=ref)
        assert dados['ok'] is True, dados
        assert StoreOrder.objects.get(order_number=dados['numero']).customer_phone == TELEFONE

    def test_sem_telefone_e_sem_ref_ainda_pede_o_numero(self, loja, api):
        dados = self._pedido(loja, api, cliente_ref='{{cliente_ref}}')
        assert dados['ok'] is False
        assert dados['motivo'] == 'telefone'

    def test_endereco_salvo_usa_o_pino_do_ultimo_pedido(self, loja, api):
        _pedido_antigo(loja, lat=-10.181, lng=-48.331)
        ref = cliente_da_ligacao.ref_do_telefone(loja, TELEFONE)
        with patch(COTAR, return_value=COTACAO_OK) as cotar, patch(
            'apps.stores.services.checkout_service.CheckoutService.calculate_delivery_fee_for_payload',
            return_value={'fee': 8.0, 'is_valid': True, 'available': True, 'lat': -10.181, 'lng': -48.331},
        ), patch(GERAR_PIX, return_value=PIX_OK), patch(TEXTO), patch(MODELO):
            dados = self._pedido(loja, api, cliente_ref=ref, entrega='entrega', usar_endereco_salvo=True)

        assert dados['ok'] is True, dados
        argumentos = cotar.call_args.kwargs
        assert argumentos['lat'] == pytest.approx(-10.181)
        assert argumentos['lng'] == pytest.approx(-48.331)
        novo = StoreOrder.objects.get(order_number=dados['numero'])
        assert 'Alameda 5' in str(novo.delivery_address)
        assert 'Alameda' not in str(dados)  # o agente não recebe o endereço

    def test_endereco_salvo_sem_ref_valida_pede_o_endereco(self, loja, api):
        _pedido_antigo(loja)
        dados = self._pedido(
            loja, api, telefone=TELEFONE, cliente_ref='lixo', entrega='entrega', usar_endereco_salvo=True,
        )
        assert dados['ok'] is False
        assert dados['motivo'] == 'endereco'

    def test_cliente_sem_endereco_salvo_pede_o_endereco(self, loja, api):
        ref = cliente_da_ligacao.ref_do_telefone(loja, TELEFONE)
        dados = self._pedido(loja, api, cliente_ref=ref, entrega='entrega', usar_endereco_salvo='true')
        assert dados['ok'] is False
        assert dados['motivo'] == 'endereco'


@pytest.mark.django_db
class TestCotarNoEnderecoSalvo:
    def test_cota_pelo_pino_e_so_fala_a_quadra(self, loja, api):
        _pedido_antigo(loja, lat=-10.181, lng=-48.331)
        ref = cliente_da_ligacao.ref_do_telefone(loja, TELEFONE)
        with patch(COTAR, return_value=COTACAO_OK) as cotar:
            resposta = api.post(
                _url(loja, 'entrega'), {'cliente_ref': ref, 'usar_endereco_salvo': True}, format='json',
            )

        assert resposta.status_code == 200, resposta.content
        dados = resposta.json()
        assert dados['disponivel'] is True
        assert dados['taxa'] == 8.0
        assert dados['endereco_entendido'] == '307 Norte'
        assert 'Alameda' not in str(dados)
        assert cotar.call_args.kwargs['lat'] == pytest.approx(-10.181)

    def test_sem_endereco_salvo_pede_o_endereco(self, loja, api):
        ref = cliente_da_ligacao.ref_do_telefone(loja, TELEFONE)
        dados = api.post(_url(loja, 'entrega'), {'cliente_ref': ref, 'usar_endereco_salvo': True}, format='json').json()
        assert dados['disponivel'] is False
        assert dados.get('falta') == 'endereco'

    def test_sem_endereco_e_sem_salvo_continua_400(self, loja, api):
        assert api.post(_url(loja, 'entrega'), {}, format='json').status_code == 400
