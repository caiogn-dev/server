"""Entrega programada no CHECKOUT — onde o frete é de fato cobrado (08/12).

A vitrine só oferece; quem decide o valor é o pedido, com a data que o cliente
escolheu. Cenário da Cê: zona fixa Taquaralto (R$ 40 no dia), frete grátis até
10 km a partir de R$ 32,99, e a programada com Taquaralto a R$ 25 de rota, da
qual o cliente paga 80% abaixo de R$ 59,90.
"""
from datetime import date, datetime
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model

from apps.stores.models import Store, StoreCart, StoreCartItem, StoreCategory, StoreProduct
from apps.stores.services.checkout_service import CheckoutService

TZ = ZoneInfo('America/Sao_Paulo')
SEG, TER = date(2026, 12, 7), date(2026, 12, 8)

SEMANA = {d: {'open': '08:00', 'close': '17:00', 'is_open': True}
          for d in ('monday', 'tuesday', 'wednesday', 'thursday', 'friday')}
SEMANA.update({'saturday': {'open': '08:00', 'close': '17:00', 'is_open': False},
               'sunday': {'open': '08:00', 'close': '17:00', 'is_open': False}})

PROGRAMADA = {
    'ativo': True, 'corte': '17:00',
    'faixas': [{'ate_km': 8.99, 'taxa': 10}, {'ate_km': 10.99, 'taxa': 12}],
    'alcance_km': 30,
    'regioes': [{'name': 'Taquaralto', 'keywords': ['taquaralto'], 'taxa': 25},
                {'name': 'Taquari', 'keywords': ['taquari'], 'taxa': 28}],
    'progressivo': [{'a_partir_de': 0, 'cliente_paga': 80}, {'a_partir_de': 59.90, 'cliente_paga': 48}],
}


@pytest.fixture
def loja(db):
    dono = get_user_model().objects.create_user(username='dono-prog', password='x')
    return Store.objects.create(
        owner=dono, name='Cê Prog', slug='ce-prog', status='active',
        latitude=Decimal('-10.18'), longitude=Decimal('-48.33'),
        operating_hours=SEMANA,
        metadata={
            'delivery_max_km': 50,
            'frete_gratis': {'ativo': True, 'ate_km': 10, 'pedido_minimo': 32.99},
            'fixed_price_zones': [{'name': 'Taquaralto', 'fee': 40, 'keywords': ['taquaralto']}],
            'entrega_programada': PROGRAMADA,
        },
    )


def _sacola(loja, preco='39.99'):
    cat = StoreCategory.objects.create(store=loja, name='Saladas', slug='saladas')
    p = StoreProduct.objects.create(store=loja, category=cat, name='Salada', slug='salada',
                                    price=Decimal(preco), status='active', track_stock=False)
    cart = StoreCart.objects.create(store=loja, session_key=f'sess-{preco}')
    StoreCartItem.objects.create(cart=cart, product=p, quantity=1)
    return cart


def _pedir(loja, cart, *, agora, data=None, cotacao, endereco, trusted=None):
    from apps.stores.services.geo import geo_service
    entrega = {'method': 'delivery', 'address': {
        'street': 'Rua 1', 'number': '10', 'neighborhood': 'Centro',
        'city': 'Palmas', 'state': 'TO', 'lat': -10.30, 'lng': -48.30,
    }}
    with mock.patch.object(CheckoutService, 'calculate_delivery_fee_for_payload', return_value=cotacao), \
         mock.patch.object(geo_service, 'reverse_geocode', return_value={'formatted_address': endereco}), \
         mock.patch('django.utils.timezone.now', return_value=agora):
        return CheckoutService.create_order(
            cart=cart, customer_data={'name': 'Cliente', 'phone': '5563999990001', 'email': ''},
            delivery_data=entrega, payment_method='pix',
            scheduled_date=data, scheduled_time='10:00-11:00' if data else '',
            trusted_delivery_fee=trusted,
        )


TAQUARALTO = {'fee': 40.0, 'distance_km': 19.0, 'zone_name': 'Taquaralto', 'available': True, 'is_valid': True}
PERTO = {'fee': 14.0, 'distance_km': 9.5, 'zone_name': 'Distante', 'available': True, 'is_valid': True}


@pytest.mark.django_db
class TestCheckoutProgramado:
    def test_taquaralto_programado_paga_80_por_cento_da_rota(self, loja):
        pedido = _pedir(loja, _sacola(loja), agora=datetime(2026, 12, 7, 10, 0, tzinfo=TZ), data=TER,
                        cotacao=dict(TAQUARALTO), endereco='Av. Tocantins, Taquaralto, Palmas - TO')
        assert pedido.delivery_fee == Decimal('20.00')
        programada = pedido.metadata['delivery_quote']['programada']
        assert programada['aplicado'] is True
        assert programada['taxa_do_dia'] == 40.0

    def test_taquaralto_para_hoje_paga_a_zona(self, loja):
        pedido = _pedir(loja, _sacola(loja), agora=datetime(2026, 12, 7, 10, 0, tzinfo=TZ),
                        cotacao=dict(TAQUARALTO), endereco='Av. Tocantins, Taquaralto, Palmas - TO')
        assert pedido.delivery_fee == Decimal('40.00')
        assert 'programada' not in pedido.metadata['delivery_quote']

    def test_depois_das_17_para_amanha_ja_e_do_dia(self, loja):
        pedido = _pedir(loja, _sacola(loja), agora=datetime(2026, 12, 7, 17, 30, tzinfo=TZ), data=TER,
                        cotacao=dict(TAQUARALTO), endereco='Av. Tocantins, Taquaralto, Palmas - TO')
        assert pedido.delivery_fee == Decimal('40.00')

    def test_frete_gratis_da_loja_continua_ganhando(self, loja):
        pedido = _pedir(loja, _sacola(loja), agora=datetime(2026, 12, 7, 10, 0, tzinfo=TZ), data=TER,
                        cotacao=dict(PERTO), endereco='Quadra 1103 Sul, Palmas - TO')
        assert pedido.delivery_fee == Decimal('0.00')

    def test_faixa_de_km_programada_abaixo_do_minimo_do_gratis(self, loja):
        # R$ 20 no carrinho: sem frete grátis. Hoje R$ 14; programada 12 x 80% = 9,60.
        pedido = _pedir(loja, _sacola(loja, preco='20.00'), agora=datetime(2026, 12, 7, 10, 0, tzinfo=TZ),
                        data=TER, cotacao=dict(PERTO), endereco='Quadra 1103 Sul, Palmas - TO')
        assert pedido.delivery_fee == Decimal('9.60')

    def test_taxa_lancada_pelo_painel_nao_muda(self, loja):
        pedido = _pedir(loja, _sacola(loja), agora=datetime(2026, 12, 7, 10, 0, tzinfo=TZ), data=TER,
                        cotacao=dict(TAQUARALTO), endereco='Av. Tocantins, Taquaralto, Palmas - TO',
                        trusted=Decimal('35.00'))
        assert pedido.delivery_fee == Decimal('35.00')


TAQUARI_FORA = {'fee': None, 'distance_km': 23.2, 'zone_name': None, 'available': False,
                'is_valid': False, 'message': 'Endereço muito longe (23.2 km, máximo 16 km)'}


@pytest.mark.django_db
class TestBairroAlemDoRaioSoProgramado:
    """Dono, 08/12: "libera esses bairros apenas como programadas"."""

    def test_taquari_programado_vira_pedido_com_a_rota(self, loja):
        pedido = _pedir(loja, _sacola(loja), agora=datetime(2026, 12, 7, 10, 0, tzinfo=TZ), data=TER,
                        cotacao=dict(TAQUARI_FORA), endereco='Rua 10, Taquari, Palmas - TO')
        assert pedido.delivery_fee == Decimal('22.40')      # 28 x 80%
        programada = pedido.metadata['delivery_quote']['programada']
        assert programada['so_programada'] is True
        assert programada['regiao'] == 'Taquari'

    def test_taquari_para_hoje_continua_fora(self, loja):
        with pytest.raises(ValueError, match='muito longe'):
            _pedir(loja, _sacola(loja), agora=datetime(2026, 12, 7, 10, 0, tzinfo=TZ),
                   cotacao=dict(TAQUARI_FORA), endereco='Rua 10, Taquari, Palmas - TO')

    def test_longe_sem_bairro_da_lista_continua_fora(self, loja):
        with pytest.raises(ValueError, match='muito longe'):
            _pedir(loja, _sacola(loja), agora=datetime(2026, 12, 7, 10, 0, tzinfo=TZ), data=TER,
                   cotacao=dict(TAQUARI_FORA), endereco='Rodovia TO-050, Porto Nacional - TO')


# ── cotação da vitrine e app-config ─────────────────────────────────────────

@pytest.mark.django_db
class TestCotacaoOferecePrograma:
    """O cardápio cota a entrega do dia e mostra quanto sai programando."""

    def _cotar(self, loja, agora, endereco='Av. Tocantins, Taquaralto, Palmas - TO', cotacao=None):
        from rest_framework.test import APIClient
        from apps.stores.services.geo import geo_service
        from apps.stores.services.unified_delivery_service import UnifiedDeliveryService
        resposta = cotacao or {'success': True, 'fee': 40.0, 'distance_km': 19.0,
                               'zone': {'name': 'Taquaralto'}, 'is_within_area': True}
        with mock.patch.object(UnifiedDeliveryService, 'calculate_delivery_fee', return_value=resposta), \
             mock.patch.object(geo_service, 'reverse_geocode', return_value={'formatted_address': endereco}), \
             mock.patch('django.utils.timezone.now', return_value=agora):
            return APIClient().get(f'/api/v1/stores/{loja.slug}/delivery-fee/', {'lat': -10.30, 'lng': -48.30})

    def test_oferta_com_data_valor_e_economia(self, loja):
        r = self._cotar(loja, datetime(2026, 12, 7, 10, 0, tzinfo=TZ))
        assert r.status_code == 200, r.content
        corpo = r.json()
        assert corpo['fee'] == 40.0                      # a do dia não muda
        oferta = corpo['oferta_programada']
        assert oferta['data'] == '2026-12-08'
        assert oferta['corte'] == '17:00'
        assert oferta['fee'] == 20.0                     # sem carrinho: 1º degrau (80%)
        assert oferta['economia'] == 20.0
        assert oferta['regiao'] == 'Taquaralto'
        assert corpo['subtotal_da_cotacao'] is None     # sem carrinho: o checkout recota

    def test_alem_do_raio_oferece_so_programada(self, loja):
        longe = {'success': False, 'fee': None, 'distance_km': 23.2,
                 'reason': 'Endereço muito longe (23.2 km, máximo 16 km)'}
        r = self._cotar(loja, datetime(2026, 12, 7, 10, 0, tzinfo=TZ), 'Rua 10, Taquari, Palmas - TO', longe)
        corpo = r.json()
        assert corpo['fee'] is None                      # no dia continua fora
        oferta = corpo['oferta_programada']
        assert oferta['so_programada'] is True
        assert oferta['fee'] == 22.4
        assert oferta['data'] == '2026-12-08'

    def test_sexta_a_noite_oferece_segunda(self, loja):
        r = self._cotar(loja, datetime(2026, 12, 11, 20, 0, tzinfo=TZ))
        assert r.json()['oferta_programada']['data'] == '2026-12-14'

    def test_sem_vantagem_nao_oferece(self, loja):
        perto = {'success': True, 'fee': 0.0, 'distance_km': 4.0, 'is_within_area': True}
        r = self._cotar(loja, datetime(2026, 12, 7, 10, 0, tzinfo=TZ), 'Quadra 104 Sul, Palmas', perto)
        assert r.json().get('oferta_programada') is None

    def test_app_config_anuncia_a_programada(self, loja):
        from rest_framework.test import APIClient
        entrega = APIClient().get(f'/api/v1/stores/{loja.slug}/app-config/').json()['delivery']
        assert entrega['entrega_programada'] == {
            'corte': '17:00', 'regioes': ['Taquaralto', 'Taquari'], 'gratis_a_partir_de': None,
        }

    def test_loja_sem_programada_nao_anuncia(self, loja):
        from rest_framework.test import APIClient
        meta = dict(loja.metadata)
        meta.pop('entrega_programada')
        loja.metadata = meta
        loja.save(update_fields=['metadata'])
        entrega = APIClient().get(f'/api/v1/stores/{loja.slug}/app-config/').json()['delivery']
        assert entrega['entrega_programada'] is None
