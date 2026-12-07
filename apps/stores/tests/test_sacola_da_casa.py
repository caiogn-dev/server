"""Sacola da casa (dono, 03/12): Agrião + Pastita + Ivoneth na mesma sede.

O cliente monta UMA sacola com produtos das três marcas e paga UMA vez. Cada
marca recebe o SEU pedido (painel, comanda e relatório por marca); o frete é
cobrado uma vez só; o dinheiro cai na conta da loja que recebe (Agrião).

Travas:
- só entram lojas do MESMO dono, MESMO grupo e com a sacola ligada
  (a Cê Saladas é do grupo mas recebe em conta própria → fica de fora);
- uma cobrança `casa:<id>` paga TODOS os pedidos, uma vez só (webhook reentrega).
"""
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model

from apps.stores.models import (
    Store, StoreCart, StoreCartItem, StoreCategory, StoreOrder, StorePayment, StoreProduct,
)
from apps.stores.services.checkout_service import CheckoutService
from apps.stores.services.sacola_da_casa import SacolaDaCasa, SacolaInvalida

User = get_user_model()
TELEFONE = '5563991386719'


def _loja(dono, slug, casa=True, grupo='grupo-graco', recebe='agriao'):
    meta = {'grupo_de_marcas': grupo}
    if casa:
        meta.update({'sacola_da_casa': True, 'casa_recebe': recebe})
    return Store.objects.create(owner=dono, name=slug.title(), slug=slug, store_type='food',
                                status='active', metadata=meta)


def _produto(loja, nome, preco):
    cat, _ = StoreCategory.objects.get_or_create(store=loja, slug='cat', defaults={'name': 'Cat'})
    return StoreProduct.objects.create(store=loja, category=cat, name=nome, slug=nome.lower(),
                                       price=Decimal(preco), status='active', track_stock=False)


def _sacola(loja, chave, produto, qtd=1):
    cart = StoreCart.objects.create(store=loja, session_key=chave)
    StoreCartItem.objects.create(cart=cart, product=produto, quantity=qtd)
    return cart


@pytest.fixture
def dono(db):
    return User.objects.create_user(username='dono-casa', password='x')


@pytest.fixture
def casa(dono):
    lojas = {s: _loja(dono, s) for s in ('agriao', 'pastita', 'ivoneth')}
    lojas['ce'] = _loja(dono, 'ce', casa=False)  # mesmo grupo, conta própria
    return lojas


@pytest.fixture
def sacolas(casa):
    _sacola(casa['agriao'], 'k-agriao', _produto(casa['agriao'], 'Frango', '30.00'))
    _sacola(casa['pastita'], 'k-pastita', _produto(casa['pastita'], 'Lasanha', '45.00'), qtd=2)
    return [{'loja': 'agriao', 'sacola': 'k-agriao'}, {'loja': 'pastita', 'sacola': 'k-pastita'}]


CLIENTE = {'name': 'Ana', 'email': '', 'phone': TELEFONE, 'cpf': ''}


FORMAS = {'formas': ['pix', 'credit_card'], 'mp_public_key': 'APP_USR-pub'}


@pytest.fixture(autouse=True)
def _formas_da_casa():
    with patch.object(SacolaDaCasa, 'formas', return_value=FORMAS):
        yield


def _fechar(loja, partes, metodo='pickup', fee=None):
    pix = {'success': True, 'payment_id': 'mp-1', 'pix_code': '000201...', 'pix_qr_code': 'qr'}
    entrega = {'method': metodo, 'address': {'street': 'Rua 1'}} if metodo == 'delivery' else {'method': 'pickup'}
    with patch.object(CheckoutService, 'create_payment', return_value=pix) as cobrar, \
            patch.object(CheckoutService, 'calculate_delivery_fee_for_payload',
                         return_value={'fee': fee, 'distance_km': 2}):
        r = SacolaDaCasa.fechar(loja, partes, customer_data=CLIENTE, delivery_data=entrega)
    return r, cobrar


class TestQuemEntra:
    def test_casa_tem_so_as_lojas_ligadas_do_mesmo_dono(self, casa, dono):
        outro = User.objects.create_user(username='outro-casa', password='x')
        _loja(outro, 'intrusa')  # mesmo grupo, outro dono
        slugs = [s.slug for s in SacolaDaCasa.lojas(casa['pastita'])]
        assert sorted(slugs) == ['agriao', 'ivoneth', 'pastita']

    def test_loja_fora_da_casa_nao_tem_casa(self, casa):
        assert SacolaDaCasa.lojas(casa['ce']) == []

    def test_parte_de_loja_fora_da_casa_e_recusada(self, casa, sacolas):
        _sacola(casa['ce'], 'k-ce', _produto(casa['ce'], 'Salada', '35.00'))
        with pytest.raises(SacolaInvalida):
            _fechar(casa['agriao'], sacolas + [{'loja': 'ce', 'sacola': 'k-ce'}])
        assert not StoreOrder.objects.exists()

    def test_sacola_vazia_e_recusada(self, casa, sacolas):
        StoreCart.objects.create(store=casa['ivoneth'], session_key='k-vazia')
        with pytest.raises(SacolaInvalida):
            _fechar(casa['agriao'], sacolas + [{'loja': 'ivoneth', 'sacola': 'k-vazia'}])
        assert not StoreOrder.objects.exists()


class TestFechar:
    def test_um_pedido_por_marca_e_uma_cobranca_na_loja_que_recebe(self, casa, sacolas):
        r, cobrar = _fechar(casa['pastita'], sacolas)
        pedidos = StoreOrder.objects.filter(metadata__casa__id=r['casa_id'])
        assert sorted(p.store.slug for p in pedidos) == ['agriao', 'pastita']
        assert r['total'] == Decimal('120.00')
        kwargs = cobrar.call_args.kwargs
        assert kwargs['order'] is None and kwargs['store'] == casa['agriao']
        assert kwargs['amount'] == Decimal('120.00')
        assert kwargs['payment_data']['external_reference'] == f"casa:{r['casa_id']}"

    def test_frete_entra_uma_vez_so(self, casa, sacolas):
        r, _ = _fechar(casa['agriao'], sacolas, metodo='delivery', fee=Decimal('9.00'))
        fretes = sorted(p.delivery_fee for p in StoreOrder.objects.filter(metadata__casa__id=r['casa_id']))
        assert fretes == [Decimal('0.00'), Decimal('9.00')]
        assert r['total'] == Decimal('129.00')

    def test_pedidos_sabem_dos_irmaos(self, casa, sacolas):
        r, _ = _fechar(casa['agriao'], sacolas)
        pedidos = list(StoreOrder.objects.filter(metadata__casa__id=r['casa_id']))
        numeros = {p.order_number for p in pedidos}
        for p in pedidos:
            assert set(p.metadata['casa']['pedidos']) == numeros
            assert p.metadata['casa']['recebe'] == 'agriao'

    def test_fora_de_area_nao_cria_nada(self, casa, sacolas):
        with pytest.raises(SacolaInvalida):
            _fechar(casa['agriao'], sacolas, metodo='delivery', fee=None)
        assert not StoreOrder.objects.exists()


class TestPixQueNaoSai:
    def test_pix_que_falha_desfaz_os_pedidos(self, casa, sacolas):
        with patch.object(CheckoutService, 'create_payment', return_value={'success': False, 'error': 'x'}):
            with pytest.raises(SacolaInvalida):
                SacolaDaCasa.fechar(casa['agriao'], sacolas, customer_data=CLIENTE,
                                    delivery_data={'method': 'pickup'})
        assert not StoreOrder.objects.exists()


CARTAO = {'token': 'tok', 'payment_method_id': 'master', 'installments': 1}


def _no_cartao(casa, sacolas, resposta):
    from apps.stores.services import mp_orders
    with patch.object(CheckoutService, 'get_payment_credentials', return_value={'access_token': 'x'}), \
            patch.object(mp_orders, 'cobra_comissao', return_value=False), \
            patch.object(mp_orders, 'create_order', return_value=resposta) as mp:
        r = SacolaDaCasa.fechar(casa['pastita'], sacolas, customer_data=CLIENTE,
                                delivery_data={'method': 'pickup'},
                                payment_method='credit_card', payment=CARTAO)
    return r, mp


class TestCartao:
    APROVADO = (201, {'id': 'ORD1', 'status': 'processed', 'status_detail': 'accredited',
                      'transactions': {'payments': [{'id': 'PAY1', 'status': 'processed',
                                                     'status_detail': 'accredited'}]}})

    def test_um_cartao_paga_todos_os_pedidos_na_loja_que_recebe(self, casa, sacolas):
        r, mp = _no_cartao(casa, sacolas, self.APROVADO)
        corpo = mp.call_args.args[1]
        assert corpo['total_amount'] == '120.00'
        assert corpo['external_reference'] == f"casa:{r['casa_id']}"
        pedidos = StoreOrder.objects.filter(metadata__casa__id=r['casa_id'])
        assert {p.payment_status for p in pedidos} == {StoreOrder.PaymentStatus.PAID}
        cobranca = StorePayment.objects.get(external_reference=f"casa:{r['casa_id']}")
        assert cobranca.store == casa['agriao'] and cobranca.amount == Decimal('120.00')

    def test_cartao_recusado_nao_deixa_pedido(self, casa, sacolas):
        recusado = (402, {'errors': [{'code': 'failed'}], 'status_detail': 'cc_rejected_insufficient_amount'})
        with pytest.raises(SacolaInvalida):
            _no_cartao(casa, sacolas, recusado)
        assert not StoreOrder.objects.exists()

    def test_forma_fora_da_loja_que_recebe_e_recusada(self, casa, sacolas):
        with patch.object(SacolaDaCasa, 'formas', return_value={'formas': ['pix'], 'mp_public_key': ''}):
            with pytest.raises(SacolaInvalida):
                SacolaDaCasa.fechar(casa['agriao'], sacolas, customer_data=CLIENTE,
                                    delivery_data={'method': 'pickup'},
                                    payment_method='credit_card', payment=CARTAO)
        assert not StoreOrder.objects.exists()


class TestPagamento:
    def _cobranca(self, casa, r):
        return StorePayment.objects.create(
            store=casa['agriao'], order=None, amount=r['total'],
            payment_method=StorePayment.PaymentMethod.PIX, status=StorePayment.PaymentStatus.PENDING,
            external_reference=f"casa:{r['casa_id']}", payer_name='Ana',
        )

    def test_pix_pago_paga_todos_os_pedidos(self, casa, sacolas):
        r, _ = _fechar(casa['agriao'], sacolas)
        CheckoutService._handle_storepayment_webhook(self._cobranca(casa, r), 'approved')
        pedidos = StoreOrder.objects.filter(metadata__casa__id=r['casa_id'])
        assert {p.payment_status for p in pedidos} == {StoreOrder.PaymentStatus.PAID}

    def test_cobranca_da_casa_nao_vira_venda_avulsa(self, casa, sacolas):
        r, _ = _fechar(casa['agriao'], sacolas)
        CheckoutService._handle_storepayment_webhook(self._cobranca(casa, r), 'approved')
        assert StoreOrder.objects.count() == 2


class TestApi:
    """GET /stores/<slug>/casa/ (as marcas) · POST /stores/<slug>/casa/checkout/."""

    def test_vitrine_da_casa_lista_as_marcas(self, casa):
        from rest_framework.test import APIClient
        r = APIClient().get('/api/v1/stores/pastita/casa/')
        assert r.status_code == 200
        assert [m['slug'] for m in r.json()['marcas']] == ['agriao', 'ivoneth', 'pastita']

    def test_loja_fora_da_casa_nao_tem_vitrine(self, casa):
        from rest_framework.test import APIClient
        r = APIClient().get('/api/v1/stores/ce/casa/')
        assert r.status_code == 200
        assert r.json()['marcas'] == []

    def test_checkout_da_casa_cria_pedidos_e_pix(self, casa, sacolas):
        from rest_framework.test import APIClient
        pix = {'success': True, 'payment_id': 'mp-1', 'pix_code': '000201', 'pix_qr_code': 'qr'}
        with patch.object(CheckoutService, 'create_payment', return_value=pix):
            r = APIClient().post('/api/v1/stores/agriao/casa/checkout/', {
                'partes': sacolas, 'customer_name': 'Ana', 'customer_phone': TELEFONE,
                'delivery_method': 'pickup',
            }, format='json')
        assert r.status_code == 201, r.content
        corpo = r.json()
        assert corpo['pix_code'] == '000201'
        assert len(corpo['pedidos']) == 2 and corpo['total'] == '120.00'

    def test_checkout_recusado_devolve_400(self, casa):
        from rest_framework.test import APIClient
        r = APIClient().post('/api/v1/stores/agriao/casa/checkout/', {
            'partes': [{'loja': 'agriao', 'sacola': 'nao-existe'}], 'customer_name': 'Ana',
            'customer_phone': TELEFONE, 'delivery_method': 'pickup',
        }, format='json')
        assert r.status_code == 400
        assert 'vazia' in r.json()['error']


class TestTelaDoPix:
    def test_token_de_um_pedido_ve_o_pix_e_os_irmaos(self, casa, sacolas):
        from rest_framework.test import APIClient
        r, _ = _fechar(casa['agriao'], sacolas)
        token = r['pedidos'][0]['access_token']
        resp = APIClient().get(f"/api/v1/stores/agriao/casa/pagamento/{r['casa_id']}/?token={token}")
        assert resp.status_code == 200
        corpo = resp.json()
        assert corpo['pix_code'] == '000201...' and corpo['total'] == '120.00'
        assert len(corpo['pedidos']) == 2 and corpo['pago'] is False

    def test_sem_token_certo_nao_ve_nada(self, casa, sacolas):
        from rest_framework.test import APIClient
        r, _ = _fechar(casa['agriao'], sacolas)
        resp = APIClient().get(f"/api/v1/stores/agriao/casa/pagamento/{r['casa_id']}/?token=chute")
        assert resp.status_code == 404

    def test_pedido_da_casa_guarda_a_forma_de_pagamento(self, casa, sacolas):
        r, _ = _fechar(casa['agriao'], sacolas)
        assert set(StoreOrder.objects.filter(metadata__casa__id=r['casa_id'])
                   .values_list('payment_method', flat=True)) == {'pix'}

    def test_pix_nao_vai_no_pix_code_do_pedido(self, casa, sacolas):
        r, _ = _fechar(casa['agriao'], sacolas)
        assert set(StoreOrder.objects.values_list('pix_code', flat=True)) == {''}


class TestComanda:
    def test_comanda_avisa_os_pedidos_que_vao_juntos(self, casa, sacolas):
        from apps.stores.services.print_service import build_order_print_payload
        r, _ = _fechar(casa['agriao'], sacolas)
        pedidos = {p.store.slug: p for p in StoreOrder.objects.filter(metadata__casa__id=r['casa_id'])}
        notas = build_order_print_payload(pedidos['agriao'])['order']['internal_notes']
        assert notas.startswith('ENTREGA JUNTO: Pastita #' + pedidos['pastita'].order_number[-4:])
        assert 'Agriao' not in notas

    def test_pedido_comum_nao_ganha_aviso(self, casa, sacolas):
        from apps.stores.services.print_service import build_order_print_payload
        pedido = StoreOrder.objects.create(store=casa['pastita'], customer_name='X', subtotal=10, total=10)
        assert 'ENTREGA JUNTO' not in build_order_print_payload(pedido)['order']['internal_notes']


class TestLembreteDePix:
    """Um PIX paga a casa inteira: lembrete por pedido repetiria a mesma
    cobrança 2-3 vezes. Mas PIX da casa não pago vence em 24h como qualquer um."""

    def _rodar(self):
        from apps.whatsapp.tasks import automation_tasks
        with patch.object(automation_tasks.send_payment_reminder, 'delay') as lembrete:
            automation_tasks.check_pending_payments()
        return lembrete

    def _envelhecer(self, r, minutos):
        from datetime import timedelta
        from django.utils import timezone
        StoreOrder.objects.filter(metadata__casa__id=r['casa_id']).update(
            created_at=timezone.now() - timedelta(minutes=minutos))

    def test_casa_nao_ganha_lembrete_por_pedido(self, casa, sacolas):
        r, _ = _fechar(casa['agriao'], sacolas)
        self._envelhecer(r, 32)
        assert self._rodar().call_count == 0

    def test_pix_da_casa_vencido_cancela_todos(self, casa, sacolas):
        r, _ = _fechar(casa['agriao'], sacolas)
        self._envelhecer(r, 25 * 60)
        lembrete = self._rodar()
        assert lembrete.call_count == 0
        assert set(StoreOrder.objects.filter(metadata__casa__id=r['casa_id'])
                   .values_list('status', flat=True)) == {'cancelled'}


class TestClienteLogada:
    """Logada (código do WhatsApp), a sacola de cada marca fica na CONTA dela,
    não na chave do navegador: o fechamento tem de achar as duas."""

    def test_sacolas_da_conta_fecham_a_casa(self, casa):
        ana = User.objects.create_user(username='ana-logada', password='x')
        for slug, nome, preco in (('agriao', 'Frango', '30.00'), ('pastita', 'Lasanha', '45.00')):
            cart = StoreCart.objects.create(store=casa[slug], user=ana)
            StoreCartItem.objects.create(cart=cart, product=_produto(casa[slug], nome, preco), quantity=1)
        partes = [{'loja': 'agriao', 'sacola': 'k-nova-agriao'}, {'loja': 'pastita', 'sacola': 'k-nova-pastita'}]
        pix = {'success': True, 'payment_id': 'mp-1', 'pix_code': '000201...', 'pix_qr_code': 'qr'}
        with patch.object(CheckoutService, 'create_payment', return_value=pix):
            r = SacolaDaCasa.fechar(casa['agriao'], partes, customer_data=CLIENTE,
                                    delivery_data={'method': 'pickup'}, usuario=ana)
        assert r['total'] == Decimal('75.00')
        assert len(r['pedidos']) == 2


class TestComandaSoDepoisDoPix:
    """06/12 (dono): a sacola imprimia as comandas com o PIX ainda pendente — a
    cozinha preparava pedido que ninguém pagou. PIX da casa só imprime pago."""

    def _jobs(self, r):
        from apps.stores.models import StorePrintJob
        return StorePrintJob.objects.filter(order__metadata__casa__id=r['casa_id'])

    def test_pix_pendente_nao_imprime(self, casa, sacolas):
        from apps.stores.services.print_service import enqueue_order_print_job
        r, _ = _fechar(casa['agriao'], sacolas)
        for p in StoreOrder.objects.filter(metadata__casa__id=r['casa_id']):
            assert enqueue_order_print_job(p) is None
        assert not self._jobs(r).exists()

    def test_pix_pago_imprime_todas_as_marcas(self, casa, sacolas, django_capture_on_commit_callbacks):
        r, _ = _fechar(casa['agriao'], sacolas)
        with django_capture_on_commit_callbacks(execute=True):
            CheckoutService._handle_storepayment_webhook(TestPagamento()._cobranca(casa, r), 'approved')
        assert {j.order.store.slug for j in self._jobs(r)} == {'agriao', 'pastita'}

    def test_reimpressao_manual_continua_livre(self, casa, sacolas):
        from apps.stores.models import StorePrintJob
        from apps.stores.services.print_service import enqueue_order_print_job
        r, _ = _fechar(casa['agriao'], sacolas)
        p = StoreOrder.objects.filter(metadata__casa__id=r['casa_id']).first()
        assert enqueue_order_print_job(p, source=StorePrintJob.Source.MANUAL_REPRINT) is not None

    def test_pedido_comum_pendente_continua_imprimindo(self, casa):
        from apps.stores.services.print_service import enqueue_order_print_job
        pedido = StoreOrder.objects.create(store=casa['pastita'], customer_name='X', subtotal=10, total=10,
                                           payment_method='pix')
        assert enqueue_order_print_job(pedido) is not None
