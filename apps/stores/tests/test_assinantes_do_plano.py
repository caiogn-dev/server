"""Assinantes do plano de saladas no painel do lojista.

O dono só via quem assinou abrindo o shell de produção. Esta é a tela de
operação: quem tem plano, quanto falta, quando vence — e as três ações que hoje
seriam feitas no console (estender, creditar, cancelar), cada uma com autor e
motivo gravados no plano.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from apps.stores.models import Store, StoreSaladPlan
from apps.stores.models.cashback import StoreDeliveryCoupon

User = get_user_model()


@pytest.fixture
def dono(db):
    return User.objects.create_user(username='dono-assin', password='x')


@pytest.fixture
def loja(dono):
    return Store.objects.create(
        owner=dono, name='Cê Assin', slug='ce-assin', store_type='food',
        status='active', metadata={},
    )


@pytest.fixture
def api(dono):
    c = APIClient()
    c.force_authenticate(user=dono)
    return c


def _plano(loja, phone='5563999990001', status=StoreSaladPlan.Status.ATIVO,
           vence_em=20, restantes=12, ref=None, nome='Ana'):
    agora = timezone.now()
    p = StoreSaladPlan.objects.create(
        store=loja, phone=phone, tamanho='mensal', tamanho_nome='Mensal',
        faixa='classico', faixa_nome='Clássico', sabores=[], preco_unitario=Decimal('33.90'),
        valor=Decimal('508.50'), saladas=15, entregas=10, dias=30, restantes=restantes,
        status=status, source_ref=ref or f'plano-{phone}-{status}-{vence_em}', payer_name=nome,
        paid_at=agora if status == StoreSaladPlan.Status.ATIVO else None,
        expires_at=agora + timedelta(days=vence_em) if status != StoreSaladPlan.Status.PENDENTE else None,
    )
    if status == StoreSaladPlan.Status.ATIVO:
        StoreDeliveryCoupon.objects.create(
            store=loja, phone=phone, remaining=10, granted=10,
            expires_at=p.expires_at, source_ref=p.source_ref,
        )
    return p


def url(loja, sufixo=''):
    return f'/api/v1/stores/{loja.slug}/planos/assinantes/{sufixo}'


class TestLista:
    def test_lista_ativos_com_o_que_falta(self, api, loja):
        p = _plano(loja)
        r = api.get(url(loja))
        assert r.status_code == 200, r.content
        [a] = r.json()['assinantes']
        assert a['id'] == str(p.id)
        assert a['nome'] == 'Ana'
        assert a['restantes'] == 12 and a['saladas'] == 15
        assert a['entregas_restantes'] == 10
        assert a['plano'] == 'Mensal Clássico'

    def test_resumo_no_topo(self, api, loja):
        _plano(loja, phone='5563999990001', restantes=12)
        _plano(loja, phone='5563999990002', restantes=3, vence_em=2)
        r = api.get(url(loja)).json()['resumo']
        assert r['ativos'] == 2
        assert r['saladas_a_entregar'] == 15
        assert r['vencendo'] == 1

    def test_filtros(self, api, loja):
        _plano(loja, phone='5563999990001')
        _plano(loja, phone='5563999990002', vence_em=3)
        _plano(loja, phone='5563999990003', vence_em=-1)
        _plano(loja, phone='5563999990004', status=StoreSaladPlan.Status.PENDENTE)

        def fones(f):
            return {a['phone'] for a in api.get(url(loja), {'filtro': f}).json()['assinantes']}

        assert fones('ativos') == {'5563999990001', '5563999990002'}
        assert fones('vencendo') == {'5563999990002'}
        assert fones('vencidos') == {'5563999990003'}
        assert fones('pendentes') == {'5563999990004'}

    def test_outra_loja_nao_ve(self, loja):
        _plano(loja)
        intruso = User.objects.create_user(username='intruso-assin', password='x')
        Store.objects.create(owner=intruso, name='Outra', slug='outra-assin', status='active')
        c = APIClient()
        c.force_authenticate(user=intruso)
        assert c.get(url(loja)).status_code == 403

    def test_sem_login_nao_ve(self, loja):
        _plano(loja)
        assert APIClient().get(url(loja)).status_code in (401, 403)


class TestAcoes:
    def test_estender_move_validade_e_entregas(self, api, loja):
        p = _plano(loja)
        antes = p.expires_at
        r = api.post(url(loja, f'{p.id}/'), {'acao': 'estender', 'dias': 7, 'motivo': 'viajou'},
                     format='json')
        assert r.status_code == 200, r.content
        p.refresh_from_db()
        assert p.expires_at == antes + timedelta(days=7)
        cupom = StoreDeliveryCoupon.objects.get(source_ref=p.source_ref)
        assert cupom.expires_at == p.expires_at

    def test_estender_reativa_vencido(self, api, loja):
        p = _plano(loja, vence_em=-2)
        api.post(url(loja, f'{p.id}/'), {'acao': 'estender', 'dias': 7, 'motivo': 'x'}, format='json')
        p.refresh_from_db()
        assert p.expires_at > timezone.now()

    def test_creditar_soma_saladas(self, api, loja):
        p = _plano(loja, restantes=2)
        r = api.post(url(loja, f'{p.id}/'), {'acao': 'creditar', 'saladas': 3, 'motivo': 'salada errada'},
                     format='json')
        assert r.status_code == 200, r.content
        p.refresh_from_db()
        assert p.restantes == 5

    def test_cancelar_tira_credito_e_entregas(self, api, loja):
        p = _plano(loja)
        r = api.post(url(loja, f'{p.id}/'), {'acao': 'cancelar', 'motivo': 'pediu reembolso'},
                     format='json')
        assert r.status_code == 200, r.content
        p.refresh_from_db()
        assert p.status == StoreSaladPlan.Status.CANCELADO
        assert StoreDeliveryCoupon.objects.get(source_ref=p.source_ref).remaining == 0

    def test_toda_acao_grava_autor_e_motivo(self, api, loja, dono):
        p = _plano(loja)
        api.post(url(loja, f'{p.id}/'), {'acao': 'creditar', 'saladas': 1, 'motivo': 'cortesia'},
                 format='json')
        p.refresh_from_db()
        [aj] = p.ajustes
        assert aj['acao'] == 'creditar' and aj['motivo'] == 'cortesia'
        assert aj['autor'] == dono.username

    def test_motivo_obrigatorio(self, api, loja):
        p = _plano(loja)
        r = api.post(url(loja, f'{p.id}/'), {'acao': 'creditar', 'saladas': 1}, format='json')
        assert r.status_code == 400

    def test_quantidade_invalida(self, api, loja):
        p = _plano(loja)
        for corpo in ({'acao': 'creditar', 'saladas': 0}, {'acao': 'estender', 'dias': -3},
                      {'acao': 'creditar', 'saladas': 500}):
            r = api.post(url(loja, f'{p.id}/'), {**corpo, 'motivo': 'x'}, format='json')
            assert r.status_code == 400, corpo

    def test_nao_age_em_plano_de_outra_loja(self, api, loja):
        outro_dono = User.objects.create_user(username='outro-assin', password='x')
        outra = Store.objects.create(owner=outro_dono, name='Outra', slug='outra-assin2', status='active')
        p = _plano(outra)
        r = api.post(url(loja, f'{p.id}/'), {'acao': 'creditar', 'saladas': 5, 'motivo': 'x'},
                     format='json')
        assert r.status_code == 404
        p.refresh_from_db()
        assert p.restantes == 12

    def test_nao_age_em_pendente(self, api, loja):
        p = _plano(loja, status=StoreSaladPlan.Status.PENDENTE)
        r = api.post(url(loja, f'{p.id}/'), {'acao': 'creditar', 'saladas': 5, 'motivo': 'x'},
                     format='json')
        assert r.status_code == 400


def _venda_de(loja, plano, pago=False):
    from apps.stores.models import StoreOrder
    return StoreOrder.objects.create(
        store=loja, customer_name='Ana', customer_phone=plano.phone, source='plano',
        subtotal=plano.valor, total=plano.valor,
        payment_status=StoreOrder.PaymentStatus.PAID if pago else StoreOrder.PaymentStatus.PENDING,
        metadata={'origem': 'plano_de_saladas', 'plano_id': str(plano.id)},
    )


@pytest.mark.django_db
class TestPendentes:
    """Dono 30/11: 'faça um jeito de eu poder cancelar e excluir pendentes'."""

    def test_cancelar_pendente_sem_motivo(self, api, loja):
        from apps.stores.models import StoreOrder
        p = _plano(loja, status=StoreSaladPlan.Status.PENDENTE)
        venda = _venda_de(loja, p)
        r = api.post(url(loja, f'{p.id}/'), {'acao': 'cancelar'}, format='json')
        assert r.status_code == 200, r.content
        p.refresh_from_db()
        venda.refresh_from_db()
        assert p.status == StoreSaladPlan.Status.CANCELADO
        assert venda.status == StoreOrder.OrderStatus.CANCELLED
        assert p.ajustes[-1]['acao'] == 'cancelar'

    def test_excluir_pendente_some_da_lista(self, api, loja):
        from apps.stores.models import StoreOrder
        p = _plano(loja, status=StoreSaladPlan.Status.PENDENTE)
        venda = _venda_de(loja, p)
        r = api.delete(url(loja, f'{p.id}/'))
        assert r.status_code == 204, r.content
        assert not StoreSaladPlan.objects.filter(id=p.id).exists()
        venda.refresh_from_db()
        assert venda.status == StoreOrder.OrderStatus.CANCELLED

    def test_excluir_cancelado_que_nunca_foi_pago(self, api, loja):
        p = _plano(loja, status=StoreSaladPlan.Status.CANCELADO)
        assert api.delete(url(loja, f'{p.id}/')).status_code == 204
        assert not StoreSaladPlan.objects.filter(id=p.id).exists()

    def test_nao_exclui_plano_pago(self, api, loja):
        p = _plano(loja)
        assert api.delete(url(loja, f'{p.id}/')).status_code == 400
        assert StoreSaladPlan.objects.filter(id=p.id).exists()

    def test_nao_exclui_cancelado_que_foi_pago(self, api, loja):
        p = _plano(loja)
        p.status = StoreSaladPlan.Status.CANCELADO
        p.save(update_fields=['status'])
        assert api.delete(url(loja, f'{p.id}/')).status_code == 400

    def test_nao_exclui_se_a_venda_ja_foi_paga(self, api, loja):
        p = _plano(loja, status=StoreSaladPlan.Status.PENDENTE)
        _venda_de(loja, p, pago=True)
        assert api.delete(url(loja, f'{p.id}/')).status_code == 400

    def test_outra_loja_nao_exclui(self, loja):
        outro = User.objects.create_user(username='intruso-del', password='x')
        c = APIClient()
        c.force_authenticate(user=outro)
        p = _plano(loja, status=StoreSaladPlan.Status.PENDENTE)
        assert c.delete(url(loja, f'{p.id}/')).status_code == 403
        assert StoreSaladPlan.objects.filter(id=p.id).exists()
