"""Plano vendido/usado FORA do site (dono, 02/12).

"Se a pessoa pediu a assinatura pelo WhatsApp ou na loja, eu não consigo tirar
saldo dela. Vendo na loja física, ela pede pelo site depois e não está
debitado." O painel precisa: lançar o plano vendido no balcão/WhatsApp, dar
baixa em saladas e em entregas usadas fora do site, e achar o assinante pelo
telefone/nome.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from apps.stores.models import Store, StoreOrder, StoreSaladPlan
from apps.stores.models.cashback import StoreDeliveryCoupon

User = get_user_model()

CONFIG = {
    'ativo': True,
    'tamanhos': [{'id': 'semanal', 'nome': 'Combo 5', 'saladas': 5, 'entregas': 3, 'dias': 7}],
    'faixas': [{'id': 'classico', 'nome': 'Clássico', 'produtos': ['q', 'l', 'f'],
                'precos': {'1': '33.90', '2': '34.90'}}],
}


@pytest.fixture
def dono(db):
    return User.objects.create_user(username='dono-baixa', password='x')


@pytest.fixture
def loja(dono):
    return Store.objects.create(
        owner=dono, name='Cê Baixa', slug='ce-baixa', store_type='food',
        status='active', metadata={'planos_de_saladas': CONFIG},
    )


@pytest.fixture
def api(dono):
    c = APIClient()
    c.force_authenticate(user=dono)
    return c


def url(loja, sufixo=''):
    return f'/api/v1/stores/{loja.slug}/planos/assinantes/{sufixo}'


def _plano(loja, phone='5563999990001', restantes=5, nome='Ana'):
    agora = timezone.now()
    p = StoreSaladPlan.objects.create(
        store=loja, phone=phone, tamanho='semanal', tamanho_nome='Combo 5',
        faixa='classico', faixa_nome='Clássico', sabores=['q'], preco_unitario=Decimal('33.90'),
        valor=Decimal('169.50'), saladas=5, entregas=3, dias=7, restantes=restantes,
        status=StoreSaladPlan.Status.ATIVO, source_ref=f'plano-{phone}', payer_name=nome,
        paid_at=agora, expires_at=agora + timedelta(days=7),
    )
    StoreDeliveryCoupon.objects.create(
        store=loja, phone=phone, remaining=3, granted=3,
        expires_at=p.expires_at, source_ref=p.source_ref,
    )
    return p


class TestBaixaDeSaladas:
    def test_baixa_tira_do_saldo_e_grava_motivo(self, api, loja, dono):
        p = _plano(loja)
        r = api.post(url(loja, f'{p.id}/'),
                     {'acao': 'baixar_saladas', 'saladas': 2, 'motivo': 'Loja física'}, format='json')
        assert r.status_code == 200, r.content
        p.refresh_from_db()
        assert p.restantes == 3
        aj = p.ajustes[-1]
        assert aj['acao'] == 'baixar_saladas' and aj['saladas'] == 2
        assert aj['motivo'] == 'Loja física' and aj['autor'] == dono.username
        assert r.json()['restantes'] == 3

    def test_site_ve_o_saldo_ja_baixado(self, api, loja):
        """O ponto do dono: depois da baixa, o checkout do site não paga a salada de novo."""
        from apps.stores.services.plano_de_saladas import PlanoDeSaladas
        p = _plano(loja, restantes=1)
        api.post(url(loja, f'{p.id}/'),
                 {'acao': 'baixar_saladas', 'saladas': 1, 'motivo': 'WhatsApp'}, format='json')
        assert PlanoDeSaladas.creditos(loja, p.phone) == []

    def test_nao_baixa_mais_do_que_tem(self, api, loja):
        p = _plano(loja, restantes=1)
        r = api.post(url(loja, f'{p.id}/'),
                     {'acao': 'baixar_saladas', 'saladas': 2, 'motivo': 'x'}, format='json')
        assert r.status_code == 400
        assert 'só tem 1' in r.json()['error']
        p.refresh_from_db()
        assert p.restantes == 1

    def test_motivo_obrigatorio(self, api, loja):
        p = _plano(loja)
        r = api.post(url(loja, f'{p.id}/'), {'acao': 'baixar_saladas', 'saladas': 1}, format='json')
        assert r.status_code == 400


class TestBaixaDeEntregas:
    def test_baixa_tira_entrega_do_cupom(self, api, loja):
        p = _plano(loja)
        r = api.post(url(loja, f'{p.id}/'),
                     {'acao': 'baixar_entregas', 'entregas': 1, 'motivo': 'Entregou no WhatsApp'},
                     format='json')
        assert r.status_code == 200, r.content
        assert StoreDeliveryCoupon.objects.get(source_ref=p.source_ref).remaining == 2
        assert r.json()['entregas_restantes'] == 2
        p.refresh_from_db()
        assert p.ajustes[-1]['entregas'] == 1

    def test_nao_baixa_mais_entregas_do_que_tem(self, api, loja):
        p = _plano(loja)
        r = api.post(url(loja, f'{p.id}/'),
                     {'acao': 'baixar_entregas', 'entregas': 4, 'motivo': 'x'}, format='json')
        assert r.status_code == 400
        assert StoreDeliveryCoupon.objects.get(source_ref=p.source_ref).remaining == 3


class TestBusca:
    def test_busca_por_telefone_e_nome(self, api, loja):
        _plano(loja, phone='5563999990001', nome='Ana Souza')
        _plano(loja, phone='5563988887777', nome='Bruno')

        def fones(q):
            return {a['phone'] for a in api.get(url(loja), {'busca': q}).json()['assinantes']}

        assert fones('8888') == {'5563988887777'}
        assert fones('(63) 98888-7777') == {'5563988887777'}
        assert fones('souza') == {'5563999990001'}


class TestLancarPlano:
    """Plano vendido no balcão ou no WhatsApp entra pelo painel, já pago."""

    def _lancar(self, api, loja, **extra):
        corpo = {'phone': '(63) 99999-1234', 'nome': 'Carla', 'tamanho': 'semanal',
                 'faixa': 'classico', 'sabores': ['f'], 'pagamento': 'cash', **extra}
        return api.post(url(loja), corpo, format='json')

    def test_lanca_plano_ativo_com_saladas_e_entregas(self, api, loja):
        r = self._lancar(api, loja)
        assert r.status_code == 201, r.content
        a = r.json()
        assert a['status'] == 'ativo'
        assert a['restantes'] == 5 and a['entregas_restantes'] == 3
        assert a['valor'] == '169.50'
        p = StoreSaladPlan.objects.get(id=a['id'])
        assert p.phone.endswith('63999991234')
        assert p.forma_pagamento == 'cash'
        assert p.ajustes[-1]['acao'] == 'lancar'

    def test_venda_entra_paga_no_caixa(self, api, loja):
        a = self._lancar(api, loja, pagamento='pix').json()
        venda = StoreOrder.objects.get(store=loja, source='plano', metadata__plano_id=a['id'])
        assert venda.payment_status == StoreOrder.PaymentStatus.PAID
        assert venda.payment_method == 'pix'
        assert venda.total == Decimal('169.50')

    def test_saladas_ja_usadas_no_balcao(self, api, loja):
        a = self._lancar(api, loja, ja_usadas=1, entregas_usadas=0).json()
        assert a['restantes'] == 4
        assert a['entregas_restantes'] == 3

    def test_valor_combinado_diferente(self, api, loja):
        a = self._lancar(api, loja, valor='160.00').json()
        assert a['valor'] == '160.00'
        venda = StoreOrder.objects.get(store=loja, source='plano', metadata__plano_id=a['id'])
        assert venda.total == Decimal('160.00')

    def test_sabor_fora_da_faixa_recusa(self, api, loja):
        r = self._lancar(api, loja, sabores=['salmao'])
        assert r.status_code == 400
        assert not StoreSaladPlan.objects.filter(store=loja).exists()

    def test_pagamento_desconhecido_recusa(self, api, loja):
        r = self._lancar(api, loja, pagamento='bitcoin')
        assert r.status_code == 400

    def test_outra_loja_nao_lanca(self, loja):
        intruso = User.objects.create_user(username='intruso-baixa', password='x')
        c = APIClient()
        c.force_authenticate(user=intruso)
        r = c.post(url(loja), {'phone': '63999991234', 'tamanho': 'semanal', 'faixa': 'classico',
                               'sabores': ['f'], 'pagamento': 'cash'}, format='json')
        assert r.status_code == 403
        assert not StoreSaladPlan.objects.filter(store=loja).exists()
