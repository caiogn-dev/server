"""Plano de saladas: o cliente paga adiantado N saladas da faixa e dos sabores
que escolheu, mais M entregas grátis. No pedido, a salada do plano sai a R$ 0.

O QUE MUDOU EM 28/11. A primeira versão da "assinatura" foi um pacote de saldo
em R$ da carteira. O dono reprovou: não tinha sabores, não tinha faixa, e o
cliente via "R$ 599,85 em saldo + bônus" em vez de "15 saladas". Aqui o plano
é contado em SALADAS, presas aos sabores escolhidos — como a spec descreve.

As travas que estes testes guardam:
- preço = saladas × preço da faixa pelo nº de sabores (Clássico 1 sabor 33,90);
- sabor fora da faixa ou nº de sabores sem preço não vira cobrança;
- crédito só nasce quando o Pix é PAGO, e uma vez só (webhook reentrega);
- no checkout só o telefone COMPROVADO usa crédito (perfil é editável);
- salada fora do plano é cobrada normal; Salmão/Camarão no ALL têm limite.
"""
from decimal import Decimal

import pytest

from apps.stores.models import (
    Store, StoreCart, StoreCartItem, StoreCategory, StoreDeliveryCoupon,
    StoreOrder, StorePayment, StoreProduct,
)
from apps.stores.services.checkout_service import CheckoutService
from apps.stores.services.plano_de_saladas import PlanoDeSaladas

TELEFONE = '5563991386719'
FRETE = Decimal('7.00')


@pytest.fixture
def loja(db):
    from django.contrib.auth import get_user_model
    dono = get_user_model().objects.create_user(
        username='dono-plano', email='dono-plano@teste.local', password='x',
    )
    return Store.objects.create(
        owner=dono, name='Cê Teste', slug='ce-teste-plano', store_type='food',
        status='active', metadata={},
    )


@pytest.fixture
def saladas(loja):
    cat = StoreCategory.objects.create(store=loja, name='Saladas', slug='sal')

    def nova(nome, preco):
        return StoreProduct.objects.create(
            store=loja, category=cat, name=nome, slug=nome.lower().replace(' ', '-'),
            price=Decimal(preco), status='active', track_stock=False,
        )
    s = {
        'queridinha': nova('Queridinha', '39.99'),
        'lombo': nova('Basic Lombo', '40.99'),
        'especial': nova('Especial', '42.99'),
        'salmao': nova('Salmao', '52.90'),
    }
    loja.metadata = {
        'planos_de_saladas': {
            'ativo': True,
            'tamanhos': [
                {'id': 'mensal', 'nome': 'Mensal', 'saladas': 15, 'entregas': 10, 'dias': 30},
                {'id': 'semanal', 'nome': 'Semanal', 'saladas': 5, 'entregas': 3, 'dias': 7},
            ],
            'faixas': [
                {'id': 'classico', 'nome': 'Clássico',
                 'produtos': [str(s['queridinha'].id), str(s['lombo'].id)],
                 'precos': {'1': '33.90', '2': '34.90'}},
                {'id': 'all', 'nome': 'ALL Inclusive',
                 'produtos': [str(p.id) for p in s.values()],
                 'premium': [str(s['salmao'].id)], 'premium_a_cada': 5,
                 'precos': {'todos': '43.90'}},
            ],
        },
    }
    loja.save(update_fields=['metadata'])
    return s


def _comprar(loja, tamanho, faixa, sabores):
    """O caminho REAL: compra gera cobrança pendente → webhook paga."""
    resultado = PlanoDeSaladas.reservar(loja, TELEFONE, tamanho, faixa, sabores)
    cobranca = StorePayment.objects.create(
        store=loja, order=None, amount=resultado['valor'],
        payment_method=StorePayment.PaymentMethod.PIX,
        status=StorePayment.PaymentStatus.PENDING,
        external_reference=resultado['referencia'], payer_name='Cliente',
    )
    CheckoutService._handle_storepayment_webhook(cobranca, 'approved')
    return cobranca


def _pedir(loja, itens, verificado=True):
    cart = StoreCart.objects.create(store=loja, session_key=f'sess-{StoreCart.objects.count()}')
    for produto, qtd in itens:
        StoreCartItem.objects.create(cart=cart, product=produto, quantity=qtd)
    return CheckoutService.create_order(
        cart=cart,
        customer_data={'name': 'Cliente', 'email': '', 'phone': TELEFONE, 'cpf': ''},
        delivery_data={'method': 'delivery', 'address': {}},
        trusted_delivery_fee=FRETE,
        telefone_verificado=verificado,
    )


@pytest.mark.django_db
class TestPreco:

    def test_mensal_classico_um_sabor_custa_15_vezes_33_90(self, loja, saladas):
        cotacao = PlanoDeSaladas.cotar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])
        assert cotacao['preco_unitario'] == Decimal('33.90')
        assert cotacao['valor'] == Decimal('508.50')
        assert cotacao['saladas'] == 15 and cotacao['entregas'] == 10

    def test_dois_sabores_usa_o_preco_de_dupla(self, loja, saladas):
        cotacao = PlanoDeSaladas.cotar(
            loja, 'semanal', 'classico',
            [str(saladas['queridinha'].id), str(saladas['lombo'].id)],
        )
        assert cotacao['valor'] == Decimal('174.50')  # 5 × 34,90

    def test_sabor_fora_da_faixa_e_recusado(self, loja, saladas):
        with pytest.raises(ValueError):
            PlanoDeSaladas.cotar(loja, 'mensal', 'classico', [str(saladas['especial'].id)])

    def test_numero_de_sabores_sem_preco_e_recusado(self, loja, saladas):
        with pytest.raises(ValueError):
            PlanoDeSaladas.cotar(loja, 'mensal', 'classico', [])

    def test_all_inclusive_leva_todos_os_sabores_sem_escolher(self, loja, saladas):
        cotacao = PlanoDeSaladas.cotar(loja, 'mensal', 'all', [])
        assert set(cotacao['sabores']) == {str(p.id) for p in saladas.values()}
        assert cotacao['valor'] == Decimal('658.50')  # 15 × 43,90


@pytest.mark.django_db
class TestPagamento:

    def test_reserva_nao_da_credito_antes_do_pix(self, loja, saladas):
        PlanoDeSaladas.reservar(loja, TELEFONE, 'mensal', 'classico', [str(saladas['queridinha'].id)])
        assert PlanoDeSaladas.creditos(loja, TELEFONE) == []

    def test_pix_pago_ativa_saladas_e_entregas(self, loja, saladas):
        _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])

        [plano] = PlanoDeSaladas.creditos(loja, TELEFONE)
        assert plano['restantes'] == 15
        assert plano['sabores'] == [str(saladas['queridinha'].id)]
        cupom = StoreDeliveryCoupon.objects.get(store=loja)
        assert cupom.remaining == 10

    def test_pix_pago_vira_venda_no_relatorio(self, loja, saladas):
        cobranca = _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])
        cobranca.refresh_from_db()
        venda = cobranca.order
        assert venda is not None
        assert venda.total == Decimal('508.50')
        assert venda.source == 'plano'
        assert venda.payment_status == StoreOrder.PaymentStatus.PAID

    def test_webhook_reentregue_nao_dobra(self, loja, saladas):
        cobranca = _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])
        cobranca.refresh_from_db()
        CheckoutService._handle_storepayment_webhook(cobranca, 'approved')

        [plano] = PlanoDeSaladas.creditos(loja, TELEFONE)
        assert plano['restantes'] == 15
        assert StoreDeliveryCoupon.objects.filter(store=loja).count() == 1


@pytest.mark.django_db
class TestCheckout:

    def test_salada_do_plano_sai_a_zero_e_gasta_credito(self, loja, saladas):
        _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])

        pedido = _pedir(loja, [(saladas['queridinha'], 2)])

        assert pedido.discount == Decimal('79.98')
        assert pedido.delivery_fee == Decimal('0.00')  # entrega do plano
        assert pedido.total == Decimal('0.00')
        assert pedido.metadata['plano_de_saladas']['saladas'] == 2
        [plano] = PlanoDeSaladas.creditos(loja, TELEFONE)
        assert plano['restantes'] == 13

    def test_sabor_fora_do_plano_e_cobrado(self, loja, saladas):
        _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])

        pedido = _pedir(loja, [(saladas['queridinha'], 1), (saladas['especial'], 1)])

        assert pedido.discount == Decimal('39.99')
        assert pedido.total == Decimal('42.99')

    def test_telefone_nao_comprovado_nao_usa_credito(self, loja, saladas):
        _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])

        pedido = _pedir(loja, [(saladas['queridinha'], 1)], verificado=False)

        assert pedido.discount == Decimal('0.00')
        [plano] = PlanoDeSaladas.creditos(loja, TELEFONE)
        assert plano['restantes'] == 15

    def test_nao_gasta_mais_que_o_restante(self, loja, saladas):
        _comprar(loja, 'semanal', 'classico', [str(saladas['queridinha'].id)])

        pedido = _pedir(loja, [(saladas['queridinha'], 7)])

        assert pedido.metadata['plano_de_saladas']['saladas'] == 5
        assert pedido.discount == Decimal('199.95')
        assert PlanoDeSaladas.creditos(loja, TELEFONE) == []

    def test_promocao_mais_barata_que_o_plano_cobra_a_promo_e_guarda_o_credito(self, loja, saladas):
        """28/11, dono: na quinta a Queridinha sai por R$ 32,90; o assinante
        pagou R$ 33,90 por salada. Gastar o crédito ali é perder dinheiro —
        cobra a promoção e o crédito fica para outro dia."""
        from unittest.mock import PropertyMock, patch
        _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])

        with patch.object(StoreCartItem, 'unit_price', new_callable=PropertyMock,
                          return_value=Decimal('32.90')):
            pedido = _pedir(loja, [(saladas['queridinha'], 1)])

        assert 'plano_de_saladas' not in (pedido.metadata or {})
        [plano] = PlanoDeSaladas.creditos(loja, TELEFONE)
        assert plano['restantes'] == 15

    def test_promocao_acima_do_preco_do_plano_usa_o_credito(self, loja, saladas):
        from unittest.mock import PropertyMock, patch
        _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])

        with patch.object(StoreCartItem, 'unit_price', new_callable=PropertyMock,
                          return_value=Decimal('35.90')):
            pedido = _pedir(loja, [(saladas['queridinha'], 1)])

        assert pedido.metadata['plano_de_saladas']['saladas'] == 1

    def test_all_inclusive_usa_o_credito_na_salada_mais_barata_que_o_plano(self, loja, saladas):
        """02/12, dono: "peguei o ALL Inclusive e só entraram Camarão, Tilápia e
        Salmão". A Queridinha custa 39,99 SEM promoção e o ALL saiu a 43,90 por
        salada: isso não é promoção do dia, é o plano valendo a faixa inteira.
        Só guarda o crédito quando a salada está EM PROMOÇÃO abaixo do plano."""
        _comprar(loja, 'mensal', 'all', [])

        pedido = _pedir(loja, [(saladas['queridinha'], 1)])

        assert pedido.metadata['plano_de_saladas']['saladas'] == 1
        assert pedido.discount == Decimal('39.99')

    def test_creditos_dizem_quanto_custou_cada_salada(self, loja, saladas):
        _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])
        [plano] = PlanoDeSaladas.creditos(loja, TELEFONE)
        assert plano['preco_unitario'] == '33.90'

    def test_premium_do_all_tem_limite(self, loja, saladas):
        """15 saladas no ALL = no máximo 3 Salmões (1 a cada 5)."""
        _comprar(loja, 'mensal', 'all', [])

        pedido = _pedir(loja, [(saladas['salmao'], 4)])

        assert pedido.metadata['plano_de_saladas']['saladas'] == 3
        assert pedido.discount == Decimal('158.70')  # 3 × 52,90; o 4º é cobrado


@pytest.mark.django_db
class TestCancelamento:

    def test_pedido_cancelado_devolve_as_saladas(self, loja, saladas):
        from apps.stores.services.order_service import OrderService
        _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])
        pedido = _pedir(loja, [(saladas['queridinha'], 2)])

        OrderService().cancel_order(pedido, reason='teste')

        [plano] = PlanoDeSaladas.creditos(loja, TELEFONE)
        assert plano['restantes'] == 15

    def test_cancelar_duas_vezes_nao_devolve_em_dobro(self, loja, saladas):
        _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])
        pedido = _pedir(loja, [(saladas['queridinha'], 2)])

        PlanoDeSaladas.devolver(pedido)
        PlanoDeSaladas.devolver(pedido)

        [plano] = PlanoDeSaladas.creditos(loja, TELEFONE)
        assert plano['restantes'] == 15


@pytest.mark.django_db
class TestApi:

    def test_vitrine_lista_tamanhos_faixas_e_sabores(self, client, loja, saladas):
        r = client.get(f'/api/v1/stores/{loja.slug}/planos/')
        assert r.status_code == 200
        assert r.data['ativo'] is True
        assert [t['id'] for t in r.data['tamanhos']] == ['mensal', 'semanal']
        classico = next(f for f in r.data['faixas'] if f['id'] == 'classico')
        assert {p['nome'] for p in classico['produtos']} == {'Queridinha', 'Basic Lombo'}
        assert classico['precos'] == {'1': '33.90', '2': '34.90'}

    def test_vitrine_nao_revela_plano_de_telefone_nao_comprovado(self, client, loja, saladas):
        _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])
        r = client.get(f'/api/v1/stores/{loja.slug}/planos/?phone={TELEFONE}')
        assert r.data['meus'] == [] and r.data['telefone_verificado'] is False

    def test_compra_com_sabor_errado_diz_o_motivo(self, client, loja, saladas):
        r = client.post(
            f'/api/v1/stores/{loja.slug}/planos/comprar/',
            {'phone': TELEFONE, 'tamanho': 'mensal', 'faixa': 'classico',
             'sabores': [str(saladas['especial'].id)]},
            content_type='application/json',
        )
        assert r.status_code == 400
        assert 'faixa' in r.data['error']

    def test_loja_sem_planos_responde_inativo(self, client, loja):
        r = client.get(f'/api/v1/stores/{loja.slug}/planos/')
        assert r.status_code == 200 and r.data['ativo'] is False


@pytest.mark.django_db
def test_gratis_da_fidelidade_nao_abate_a_salada_que_o_plano_ja_pagou(loja, saladas):
    from unittest.mock import patch
    _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])
    cart = StoreCart.objects.create(store=loja, session_key='sess-fid')
    StoreCartItem.objects.create(cart=cart, product=saladas['queridinha'], quantity=1)
    with patch.object(CheckoutService, 'get_loyalty_status',
                      return_value={'can_redeem': True, 'threshold': 10}), \
         patch.object(CheckoutService, '_cart_salad_discount', return_value=Decimal('39.99')):
        pedido = CheckoutService.create_order(
            cart=cart,
            customer_data={'name': 'Cliente', 'email': '', 'phone': TELEFONE, 'cpf': ''},
            delivery_data={'method': 'delivery', 'address': {}},
            trusted_delivery_fee=FRETE, telefone_verificado=True, use_loyalty_reward=True,
        )
    assert pedido.discount == Decimal('39.99')
    assert pedido.metadata['loyalty_reward']['applied'] is False


@pytest.mark.django_db
class TestPrevia:
    """Antes de ligar para todo mundo, o dono vê pelo link ?previa=1 (28/11)."""

    def _modo_previa(self, loja):
        cfg = loja.metadata['planos_de_saladas']
        cfg['ativo'] = False
        cfg['previa'] = True
        cfg['tamanhos'].append({'id': 'teste', 'nome': 'Teste', 'saladas': 1, 'entregas': 1,
                                'dias': 7, 'oculto': True, 'preco_fixo': '1.00'})
        loja.save(update_fields=['metadata'])

    def test_cliente_nao_ve_nada(self, client, loja, saladas):
        self._modo_previa(loja)
        r = client.get(f'/api/v1/stores/{loja.slug}/planos/')
        assert r.data['ativo'] is False

    def test_link_de_previa_mostra_tudo_inclusive_o_teste(self, client, loja, saladas):
        self._modo_previa(loja)
        r = client.get(f'/api/v1/stores/{loja.slug}/planos/?previa=1')
        assert r.data['ativo'] is True
        assert 'teste' in [t['id'] for t in r.data['tamanhos']]

    def test_sem_previa_nao_compra(self, loja, saladas):
        self._modo_previa(loja)
        with pytest.raises(ValueError):
            PlanoDeSaladas.cotar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])

    def test_plano_de_teste_custa_um_real(self, loja, saladas):
        self._modo_previa(loja)
        cotacao = PlanoDeSaladas.cotar(loja, 'teste', 'classico', [str(saladas['queridinha'].id)], previa=True)
        assert cotacao['valor'] == Decimal('1.00') and cotacao['saladas'] == 1

    def test_oculto_nao_aparece_fora_da_previa_mesmo_ligado(self, client, loja, saladas):
        cfg = loja.metadata['planos_de_saladas']
        cfg['tamanhos'].append({'id': 'teste', 'nome': 'Teste', 'saladas': 1, 'oculto': True, 'preco_fixo': '1.00'})
        loja.save(update_fields=['metadata'])
        r = client.get(f'/api/v1/stores/{loja.slug}/planos/')
        assert 'teste' not in [t['id'] for t in r.data['tamanhos']]

    def test_vitrine_manda_o_preco_fechado_do_plano_de_teste(self, client, loja, saladas):
        """28/11: a tela mostrava R$ 34,90 no Teste e o Pix sairia de R$ 1."""
        self._modo_previa(loja)
        r = client.get(f'/api/v1/stores/{loja.slug}/planos/?previa=1')
        teste = next(t for t in r.data['tamanhos'] if t['id'] == 'teste')
        assert teste['preco_fixo'] == '1.00'
        assert 'preco_fixo' not in next(t for t in r.data['tamanhos'] if t['id'] == 'mensal')


@pytest.mark.django_db
def test_vitrine_manda_a_foto_recortada_do_sabor(client, loja, saladas):
    q = str(saladas['queridinha'].id)
    loja.metadata['planos_de_saladas']['recortes'] = {q: 'https://x/recorte/q.webp'}
    loja.save(update_fields=['metadata'])
    r = client.get(f'/api/v1/stores/{loja.slug}/planos/')
    produtos = {p['id']: p for f in r.data['faixas'] for p in f['produtos']}
    assert produtos[q]['recorte'] == 'https://x/recorte/q.webp'
    assert produtos[str(saladas['lombo'].id)]['recorte'] == ''


@pytest.mark.django_db
class TestVendaDePlanoNaoEPedidoDeComida:
    """28/11: a venda do plano nasce como StoreOrder (source='plano') para
    entrar no faturamento — mas não é comida. Igual à carteira: sem bipe de
    pedido novo, fora do quadro, fora da impressão."""

    def _venda(self, loja, saladas):
        reserva = _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])
        return StoreOrder.objects.get(source='plano', store=loja)

    def test_aviso_diz_plano_vendido_e_nao_novo_pedido(self, loja, saladas):
        from apps.stores.tasks import texto_do_aviso_de_pedido
        pedido = self._venda(loja, saladas)
        titulo, mensagem, _ = texto_do_aviso_de_pedido(pedido)
        assert 'Plano' in titulo and 'Novo pedido' not in titulo
        assert 'nada para preparar' in mensagem

    def test_nao_imprime(self, loja, saladas):
        from apps.stores.models import StorePrintJob
        from apps.stores.services.print_service import enqueue_order_print_job
        pedido = self._venda(loja, saladas)
        enqueue_order_print_job(pedido)
        assert not StorePrintJob.objects.filter(order=pedido).exists()

    def test_fica_fora_do_historico(self):
        from apps.stores.metrics.vendas import FONTES_FORA_DO_HISTORICO
        assert 'plano' in FONTES_FORA_DO_HISTORICO


@pytest.mark.django_db
def test_painel_e_comanda_mostram_a_linha_do_plano(loja, saladas):
    """Sem isto o plano virava "Desconto" genérico — ou "Cupom X" se houvesse cupom."""
    from apps.stores.services.descontos_do_pedido import descontos_do_pedido
    _comprar(loja, 'mensal', 'classico', [str(saladas['queridinha'].id)])
    pedido = _pedir(loja, [(saladas['queridinha'], 2), (saladas['especial'], 1)])
    linhas = descontos_do_pedido(pedido)
    assert linhas == [{'tipo': 'plano', 'rotulo': 'Plano de saladas (2 saladas)', 'valor': '79.98'}]
