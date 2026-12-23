"""O Dex fecha o pedido pela LIGAÇÃO (dono, 23/12).

"porque ele nao fecha pela chamada? quero que ele envie e lance o pedido".

O agente de voz roda na ElevenLabs e não tem banco, preço nem frete. Ele chama
três ferramentas neste servidor, protegidas por uma chave da loja:

- cardápio ao vivo (preço que vale hoje, promoção do dia, sabores);
- cotar a entrega (a regra de frete é do backend; o agente só fala o valor);
- lançar o pedido (mesmo caminho do robô do WhatsApp: preço do catálogo,
  frete calculado aqui, Pix do Mercado Pago) e mandar o resumo + Pix no
  WhatsApp do cliente.

Quem liga pode nunca ter escrito para a loja: sem a janela de 24 h a Meta
recusa texto livre (131047). Aí vai o modelo `aviso_de_pedido` com o link da
página do pedido, onde o Pix está.
"""
import hashlib
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.conversations.models import Conversation
from apps.stores.models import StoreOrder
from apps.stores.services.links_da_vitrine import link_da_vitrine
from apps.stores.tests.factories import make_product, make_store, make_variant
from apps.whatsapp.models import MessageTemplate, WhatsAppAccount

CHAVE = 'chave-de-teste-da-ligacao-0123456789abcdef'
TELEFONE = '5563981110001'
CODIGO_PIX = '00020126580014br.gov.bcb.pix0136abc'

PIX_OK = {'success': True, 'pix_code': CODIGO_PIX, 'payment_id': 'mp-1'}
COTACAO_OK = {
    'success': True, 'fee': Decimal('8.00'), 'distance_km': 3.2, 'duration_minutes': 25,
    'lat': -10.18, 'lng': -48.33, 'raw_address': 'Quadra 307 Norte, Alameda 5, Palmas - TO',
    'address_components': {'street': 'Alameda 5', 'city': 'Palmas'},
    'coordinate_source': 'endereco_escrito', 'zone_name': 'Raio', 'reason': '',
}
FORA_DA_AREA = {'success': True, 'fee': None, 'reason': 'Fora do raio de 9 km', 'lat': None, 'lng': None}

GERAR_PIX = 'apps.whatsapp.services.order_service.WhatsAppOrderService._generate_pix'
COTAR = 'apps.stores.services.unified_delivery_service.UnifiedDeliveryService.calculate_delivery_fee'
TEXTO = 'apps.whatsapp.services.message_service.MessageService.send_text_message'
MODELO = 'apps.whatsapp.services.message_service.MessageService.send_template_message'
PRAZO = 'apps.stores.services.prazo_de_entrega.texto'


@pytest.fixture
def loja(db):
    conta = WhatsAppAccount.objects.create(name='Cê', phone_number_id='PH-LIG', waba_id='WABA-LIG')
    loja = make_store(name='Cê Teste', city='Brasília', whatsapp_account=conta)
    loja.metadata = {'atendimento': {'ligacao_chave_sha256': hashlib.sha256(CHAVE.encode()).hexdigest()}}
    loja.save(update_fields=['metadata'])
    return loja


@pytest.fixture
def api():
    cliente = APIClient()
    cliente.credentials(HTTP_X_DEX_CHAVE=CHAVE)
    return cliente


def _url(loja, o_que):
    return f'/api/v1/whatsapp/ligacao/{loja.slug}/{o_que}/'


def _janela_aberta(loja, telefone=TELEFONE):
    Conversation.objects.create(
        account=loja.whatsapp_account, phone_number=telefone,
        last_customer_message_at=timezone.now() - timedelta(minutes=5),
    )


def _modelo_aprovado(loja):
    MessageTemplate.objects.create(
        account=loja.whatsapp_account, template_id='t-1', name='aviso_de_pedido', language='pt_BR',
        category=MessageTemplate.TemplateCategory.UTILITY,
        status=MessageTemplate.TemplateStatus.APPROVED, components=[],
    )


@pytest.mark.django_db
class TestChaveDaLoja:
    def test_sem_chave_nao_entra(self, loja):
        assert APIClient().get(_url(loja, 'cardapio')).status_code == 403

    def test_chave_errada_nao_entra(self, loja):
        cliente = APIClient()
        cliente.credentials(HTTP_X_DEX_CHAVE='outra-chave')
        assert cliente.get(_url(loja, 'cardapio')).status_code == 403

    def test_loja_sem_chave_cadastrada_nao_entra_nem_com_chave(self, loja, api):
        loja.metadata = {}
        loja.save(update_fields=['metadata'])
        assert api.get(_url(loja, 'cardapio')).status_code == 403

    def test_chave_de_uma_loja_nao_abre_outra(self, loja, api):
        outra = make_store(name='Outra')
        assert api.get(_url(outra, 'cardapio')).status_code == 403

    def test_chave_certa_entra(self, loja, api):
        assert api.get(_url(loja, 'cardapio')).status_code == 200


@pytest.mark.django_db
class TestCardapioAoVivo:
    def test_lista_o_que_esta_a_venda_com_id_e_preco_de_hoje(self, loja, api):
        salada = make_product(loja, name='Salada Queridinha', price=Decimal('32.90'))
        parado = make_product(loja, name='Suco Parado')
        parado.paused_until = timezone.now() + timedelta(hours=2)
        parado.save(update_fields=['paused_until'])
        desligado = make_product(loja, name='Item Desligado')
        desligado.is_active = False
        desligado.save(update_fields=['is_active'])

        dados = api.get(_url(loja, 'cardapio')).json()

        nomes = {item['nome'] for item in dados['itens']}
        assert nomes == {'Salada Queridinha'}
        item = dados['itens'][0]
        assert item['id'] == str(salada.id)
        assert item['preco'] == 32.9

    def test_promocao_de_hoje_sai_no_preco(self, loja, api):
        salada = make_product(loja, name='Queridinha', price=Decimal('32.90'))
        salada.promo_price = Decimal('28.99')
        salada.promo_weekday = timezone.localtime().weekday()
        salada.save(update_fields=['promo_price', 'promo_weekday'])

        item = api.get(_url(loja, 'cardapio')).json()['itens'][0]

        assert item['preco'] == 28.99
        assert item['promocao_hoje'] is True

    def test_sabores_vem_junto(self, loja, api):
        molho = make_product(loja, name='Molho')
        mostarda = make_variant(molho, name='Mostarda e Mel')

        item = api.get(_url(loja, 'cardapio')).json()['itens'][0]

        assert item['sabores'] == [{'id': str(mostarda.id), 'nome': 'Mostarda e Mel'}]

    def test_diz_se_a_loja_esta_aberta(self, loja, api):
        make_product(loja)
        with patch('apps.stores.models.Store.is_open', return_value=False):
            dados = api.get(_url(loja, 'cardapio')).json()
        assert dados['aberta'] is False


@pytest.mark.django_db
class TestCotarEntrega:
    def test_endereco_atendido_devolve_taxa_e_o_prazo_da_loja(self, loja, api):
        with patch(COTAR, return_value=COTACAO_OK), patch(PRAZO, return_value='45–60 min'):
            dados = api.post(_url(loja, 'entrega'), {'endereco': '307 Norte alameda 5 lote 10'}, format='json').json()

        assert dados['disponivel'] is True
        assert dados['taxa'] == 8.0
        assert 'Alameda 5' in dados['endereco_entendido']
        # O trajeto (25 min de moto) não é o prazo: o Dex diria "chega em 25
        # minutos" sem contar o preparo. Vale o prazo da loja.
        assert dados['prazo'] == '45–60 min depois do pagamento'
        assert 'minutos' not in dados

    def test_sem_prazo_cadastrado_nao_inventa_tempo(self, loja, api):
        with patch(COTAR, return_value=COTACAO_OK), patch(PRAZO, return_value=''):
            dados = api.post(_url(loja, 'entrega'), {'endereco': '307 Norte alameda 5'}, format='json').json()
        assert 'prazo' not in dados and 'minutos' not in dados

    def test_regra_interna_do_frete_nao_vaza(self, loja, api):
        with patch(COTAR, return_value=COTACAO_OK):
            dados = api.post(_url(loja, 'entrega'), {'endereco': '307 Norte alameda 5'}, format='json').json()
        assert 'distance_km' not in dados and 'km' not in str(dados)
        assert 'zone' not in str(dados).lower()

    def test_fora_da_area_nao_inventa_taxa(self, loja, api):
        with patch(COTAR, return_value=FORA_DA_AREA):
            dados = api.post(_url(loja, 'entrega'), {'endereco': 'Taquaruçu'}, format='json').json()
        assert dados['disponivel'] is False
        assert 'taxa' not in dados
        assert '9 km' not in str(dados)  # o motivo interno fica no log

    def test_palmas_sem_quadra_pede_a_quadra_antes_de_cotar(self, loja, api):
        loja.city = 'Palmas'
        loja.save(update_fields=['city'])
        with patch(COTAR) as cotar:
            dados = api.post(_url(loja, 'entrega'), {'endereco': 'Alameda 5 lote 10'}, format='json').json()
        cotar.assert_not_called()
        assert dados['disponivel'] is False
        assert dados['falta'] == 'quadra'

    def test_sem_endereco_e_400(self, loja, api):
        assert api.post(_url(loja, 'entrega'), {}, format='json').status_code == 400


@pytest.mark.django_db
class TestLancarPedido:
    def _pedido(self, loja, api, **extra):
        corpo = {
            'telefone': '(63) 98111-0001', 'nome': 'Wanny',
            'itens': [{'produto_id': str(self.salada.id), 'quantidade': 2}],
            'entrega': 'retirada',
            **extra,
        }
        return api.post(_url(loja, 'pedido'), corpo, format='json')

    @pytest.fixture(autouse=True)
    def _cardapio(self, loja):
        self.salada = make_product(loja, name='Salada Queridinha', price=Decimal('30.00'))

    def test_lanca_o_pedido_com_preco_do_catalogo(self, loja, api):
        _janela_aberta(loja)
        with patch(GERAR_PIX, return_value=PIX_OK), patch(TEXTO), patch(MODELO):
            resposta = self._pedido(loja, api, itens=[
                {'produto_id': str(self.salada.id), 'quantidade': 2, 'preco': '0.01'},
            ])

        dados = resposta.json()
        assert resposta.status_code == 200, dados
        assert dados['ok'] is True
        pedido = StoreOrder.objects.get(order_number=dados['numero'])
        assert pedido.store == loja
        assert pedido.subtotal == Decimal('60.00')  # o "preco" do corpo é ignorado
        assert dados['total'] == float(pedido.total)
        assert pedido.customer_phone == TELEFONE
        assert pedido.metadata.get('origem') == 'ligacao'

    def test_item_pelo_nome_tambem_vale(self, loja, api):
        _janela_aberta(loja)
        with patch(GERAR_PIX, return_value=PIX_OK), patch(TEXTO), patch(MODELO):
            dados = self._pedido(loja, api, itens=[{'produto': 'queridinha', 'quantidade': 1}]).json()
        assert dados['ok'] is True, dados
        assert StoreOrder.objects.get(order_number=dados['numero']).subtotal == Decimal('30.00')

    def test_item_que_nao_existe_volta_o_nome_sem_lancar(self, loja, api):
        dados = self._pedido(loja, api, itens=[{'produto': 'pizza de calabresa', 'quantidade': 1}]).json()
        assert dados['ok'] is False
        assert 'pizza de calabresa' in dados['mensagem']
        assert StoreOrder.objects.count() == 0

    def test_produto_de_outra_loja_nao_entra(self, loja, api):
        de_fora = make_product(make_store(name='Outra'), name='Intruso')
        dados = self._pedido(loja, api, itens=[{'produto_id': str(de_fora.id), 'quantidade': 1}]).json()
        assert dados['ok'] is False
        assert StoreOrder.objects.count() == 0

    def test_janela_aberta_manda_resumo_e_pix_por_texto(self, loja, api):
        _janela_aberta(loja)
        with patch(GERAR_PIX, return_value=PIX_OK), patch(TEXTO) as texto, patch(MODELO) as modelo:
            dados = self._pedido(loja, api).json()

        assert dados['whatsapp'] == 'enviado'
        modelo.assert_not_called()
        enviados = [c.kwargs['text'] for c in texto.call_args_list]
        assert len(enviados) == 2
        assert dados['numero'] in enviados[0] and 'Salada Queridinha' in enviados[0]
        assert enviados[1] == CODIGO_PIX  # copia e cola SOZINHO: segurar → copiar
        assert all(c.kwargs['to'] == TELEFONE for c in texto.call_args_list)

    def test_quem_nunca_escreveu_recebe_o_modelo_com_o_link_do_pedido(self, loja, api):
        _modelo_aprovado(loja)
        with patch(GERAR_PIX, return_value=PIX_OK), patch(TEXTO) as texto, patch(MODELO) as modelo:
            dados = self._pedido(loja, api).json()

        assert dados['whatsapp'] == 'modelo'
        texto.assert_not_called()
        pedido = StoreOrder.objects.get(order_number=dados['numero'])
        assert modelo.call_args.kwargs['template_name'] == 'aviso_de_pedido'
        variaveis = str(modelo.call_args.kwargs['components'])
        assert link_da_vitrine(loja, f'orders/{pedido.access_token}') in variaveis
        assert '\n' not in variaveis  # a Meta recusa quebra de linha em variável

    def test_sem_janela_e_sem_modelo_avisa_o_agente(self, loja, api):
        with patch(GERAR_PIX, return_value=PIX_OK), patch(TEXTO) as texto, patch(MODELO) as modelo:
            dados = self._pedido(loja, api).json()
        assert dados['ok'] is True
        assert dados['whatsapp'] == 'nao_enviado'
        texto.assert_not_called()
        modelo.assert_not_called()

    def test_loja_fechada_nao_lanca_e_diz_quando_abre(self, loja, api):
        with patch('apps.stores.models.Store.is_open', return_value=False):
            dados = self._pedido(loja, api).json()
        assert dados['ok'] is False
        assert dados['motivo'] == 'fechada'
        assert StoreOrder.objects.count() == 0

    def test_telefone_sem_ddd_e_recusado(self, loja, api):
        dados = self._pedido(loja, api, telefone='98111-0001').json()
        assert dados['ok'] is False
        assert dados['motivo'] == 'telefone'
        assert StoreOrder.objects.count() == 0

    def test_entrega_calcula_o_frete_aqui_e_grava_o_ponto(self, loja, api):
        _janela_aberta(loja)
        with patch(COTAR, return_value=COTACAO_OK), patch(
            'apps.stores.services.checkout_service.CheckoutService.calculate_delivery_fee_for_payload',
            return_value={'fee': 8.0, 'is_valid': True, 'available': True, 'lat': -10.18, 'lng': -48.33},
        ), patch(GERAR_PIX, return_value=PIX_OK), patch(TEXTO), patch(MODELO):
            dados = self._pedido(
                loja, api, entrega='entrega', endereco='307 Norte alameda 5 lote 10', taxa='0',
            ).json()

        assert dados['ok'] is True, dados
        pedido = StoreOrder.objects.get(order_number=dados['numero'])
        assert pedido.delivery_fee == Decimal('8.00')  # "taxa" do corpo é ignorada
        assert dados['taxa_entrega'] == 8.0
        assert pedido.delivery_address.get('lat') == -10.18

    def test_entrega_fora_da_area_nao_lanca(self, loja, api):
        with patch(COTAR, return_value=FORA_DA_AREA):
            dados = self._pedido(loja, api, entrega='entrega', endereco='Taquaruçu').json()
        assert dados['ok'] is False
        assert StoreOrder.objects.count() == 0

    def test_entrega_sem_endereco_pede_o_endereco(self, loja, api):
        dados = self._pedido(loja, api, entrega='entrega').json()
        assert dados['ok'] is False
        assert dados['motivo'] == 'endereco'

    def test_itens_como_texto_json_tambem_valem(self, loja, api):
        """O LLM às vezes manda a lista como string."""
        _janela_aberta(loja)
        import json
        with patch(GERAR_PIX, return_value=PIX_OK), patch(TEXTO), patch(MODELO):
            dados = self._pedido(loja, api, itens=json.dumps(
                [{'produto_id': str(self.salada.id), 'quantidade': 1}],
            )).json()
        assert dados['ok'] is True, dados
