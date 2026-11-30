"""Plano de saladas pago na MAQUININHA (cartão ou vale: Alelo, VR, Pluxee, LeCard…).

Até 30/11 o plano só saía no Pix. Cliente com vale-alimentação (o Yuri pediu
LeCard em 26/11) não conseguia assinar. A loja leva a maquininha até o
cliente; o plano nasce PENDENTE, com a venda pendente (o aviso "Plano vendido"
já chega por ela), e só ativa quando a loja confirma o pagamento no painel.

A ativação fica presa ao PEDIDO virar pago — não à tela —, então qualquer
caminho que marque a venda como paga ativa o plano, uma vez só.
"""
from unittest import mock

import pytest
from rest_framework.test import APIClient

from apps.stores.models import StoreDeliveryCoupon, StoreOrder, StoreSaladPlan
from apps.stores.services.plano_de_saladas import PlanoDeSaladas
from apps.stores.tasks import texto_do_aviso_de_pedido
from apps.stores.tests.test_plano_de_saladas import TELEFONE, loja, saladas  # noqa: F401

MAQUININHA = {'cartao': True, 'vales': ['Alelo', 'VR', 'Pluxee', 'LeCard']}


@pytest.fixture
def com_maquininha(loja, saladas):  # noqa: F811
    loja.metadata['planos_de_saladas']['maquininha'] = MAQUININHA
    loja.save(update_fields=['metadata'])
    return saladas


def _assinar(loja, bandeira, saladas):  # noqa: F811
    return PlanoDeSaladas.comprar(
        loja, TELEFONE, 'mensal', 'classico', [str(saladas['queridinha'].id)],
        payer_name='Yuri', pagamento='maquininha', bandeira=bandeira,
    )


def _plano(loja):  # noqa: F811
    return StoreSaladPlan.objects.get(store=loja, phone=TELEFONE)


def _venda(plano):
    return StoreOrder.objects.get(source='plano', metadata__plano_id=str(plano.id))


@pytest.mark.django_db
class TestVitrine:
    def test_mostra_as_bandeiras_da_maquininha(self, client, loja, com_maquininha):  # noqa: F811
        r = client.get(f'/api/v1/stores/{loja.slug}/planos/')
        assert r.data['maquininha'] == MAQUININHA

    def test_sem_config_nao_oferece(self, client, loja, saladas):  # noqa: F811
        r = client.get(f'/api/v1/stores/{loja.slug}/planos/')
        assert r.data['maquininha'] is None


@pytest.mark.django_db
class TestCompra:
    def test_vale_reserva_plano_pendente_sem_pix(self, loja, com_maquininha):  # noqa: F811
        with mock.patch('apps.stores.services.checkout_service.CheckoutService.create_payment') as pix:
            r = _assinar(loja, 'LeCard', com_maquininha)
        pix.assert_not_called()
        assert r['maquininha'] is True
        plano = _plano(loja)
        assert plano.status == StoreSaladPlan.Status.PENDENTE
        assert (plano.forma_pagamento, plano.bandeira) == ('maquininha', 'LeCard')
        assert plano.restantes == 0
        assert not StoreDeliveryCoupon.objects.filter(source_ref=plano.source_ref).exists()

    def test_vale_gera_venda_pendente_na_maquininha(self, loja, com_maquininha):  # noqa: F811
        _assinar(loja, 'LeCard', com_maquininha)
        venda = _venda(_plano(loja))
        assert venda.payment_status == StoreOrder.PaymentStatus.PENDING
        assert venda.payment_method == 'voucher_on_delivery'
        assert venda.total == _plano(loja).valor
        assert venda.metadata['bandeira'] == 'LeCard'

    def test_cartao_vai_como_cartao_na_maquininha(self, loja, com_maquininha):  # noqa: F811
        _assinar(loja, 'cartao', com_maquininha)
        assert _venda(_plano(loja)).payment_method == 'card_on_delivery'

    def test_bandeira_que_a_loja_nao_aceita_e_recusada(self, loja, com_maquininha):  # noqa: F811
        with pytest.raises(ValueError):
            _assinar(loja, 'Sodexo Antigo', com_maquininha)
        assert not StoreSaladPlan.objects.exists()

    def test_loja_sem_maquininha_recusa(self, loja, saladas):  # noqa: F811
        with pytest.raises(ValueError):
            _assinar(loja, 'LeCard', saladas)

    def test_api_aceita_maquininha(self, loja, com_maquininha):  # noqa: F811
        r = APIClient().post(
            f'/api/v1/stores/{loja.slug}/planos/comprar/',
            {'phone': TELEFONE, 'tamanho': 'mensal', 'faixa': 'classico', 'name': 'Yuri',
             'sabores': [str(com_maquininha['queridinha'].id)],
             'pagamento': 'maquininha', 'bandeira': 'LeCard'},
            format='json',
        )
        assert r.status_code == 201, r.content
        assert r.json()['maquininha'] is True

    def test_aviso_manda_levar_a_maquininha(self, loja, com_maquininha):  # noqa: F811
        _assinar(loja, 'LeCard', com_maquininha)
        titulo, mensagem, url = texto_do_aviso_de_pedido(_venda(_plano(loja)))
        assert 'maquininha' in (titulo + mensagem).lower()
        assert 'LeCard' in mensagem
        assert url == '/assinantes'


@pytest.mark.django_db
class TestConfirmacao:
    def _confirmar(self, loja, plano):  # noqa: F811
        c = APIClient()
        c.force_authenticate(user=loja.owner)
        return c.post(f'/api/v1/stores/{loja.slug}/planos/assinantes/{plano.id}/',
                      {'acao': 'confirmar_pagamento'}, format='json')

    def test_loja_confirma_e_o_plano_ativa(self, loja, com_maquininha):  # noqa: F811
        _assinar(loja, 'LeCard', com_maquininha)
        plano = _plano(loja)
        r = self._confirmar(loja, plano)
        assert r.status_code == 200, r.content
        plano.refresh_from_db()
        assert plano.status == StoreSaladPlan.Status.ATIVO
        assert plano.restantes == 15 and plano.expires_at is not None
        assert StoreDeliveryCoupon.objects.get(source_ref=plano.source_ref).remaining == 10
        venda = _venda(plano)
        assert venda.payment_status == StoreOrder.PaymentStatus.PAID
        assert plano.ajustes[-1]['acao'] == 'confirmar_pagamento'

    def test_confirmar_duas_vezes_nao_dobra(self, loja, com_maquininha):  # noqa: F811
        _assinar(loja, 'LeCard', com_maquininha)
        plano = _plano(loja)
        self._confirmar(loja, plano)
        assert self._confirmar(loja, plano).status_code == 400
        assert StoreDeliveryCoupon.objects.filter(source_ref=plano.source_ref).count() == 1

    def test_pix_pendente_nao_se_confirma_na_mao(self, loja, saladas):  # noqa: F811
        PlanoDeSaladas.reservar(loja, TELEFONE, 'mensal', 'classico', [str(saladas['queridinha'].id)])
        assert self._confirmar(loja, _plano(loja)).status_code == 400

    def test_venda_marcada_paga_por_outro_caminho_ativa_o_plano(self, loja, com_maquininha):  # noqa: F811
        _assinar(loja, 'cartao', com_maquininha)
        plano = _plano(loja)
        venda = _venda(plano)
        venda.payment_status = StoreOrder.PaymentStatus.PAID
        venda.save(update_fields=['payment_status'])
        plano.refresh_from_db()
        assert plano.status == StoreSaladPlan.Status.ATIVO
        venda.save(update_fields=['payment_status'])
        assert StoreDeliveryCoupon.objects.filter(source_ref=plano.source_ref).count() == 1

    def test_ficha_mostra_como_vai_pagar(self, loja, com_maquininha):  # noqa: F811
        _assinar(loja, 'LeCard', com_maquininha)
        c = APIClient()
        c.force_authenticate(user=loja.owner)
        [a] = c.get(f'/api/v1/stores/{loja.slug}/planos/assinantes/', {'filtro': 'pendentes'}).json()['assinantes']
        assert a['forma_pagamento'] == 'maquininha' and a['bandeira'] == 'LeCard'
