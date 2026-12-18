"""Histórico de pedidos no nível do Prefiro: números comparados e atalhos.

O Prefiro mostra, em cima da lista de pedidos, cada número ao lado do que ele
era no período anterior ("+12% vs. semana passada"), e atalhos para os pedidos
de 1º pedido, com cupom e de cliente VIP. Sem a comparação, "R$ 4.380" não diz
se a semana foi boa.

O QUE OS TESTES FIXAM:

1. A janela anterior tem o MESMO tamanho e herda TODOS os outros filtros
   (pagamento, canal, busca): comparar PIX desta semana com tudo da semana
   passada seria comparar coisas diferentes.
2. Sem período fechado (ou com período invertido) não há comparação — e
   anterior zero dá variação `None`, nunca "0%".
3. "Cliente" é a identidade do núcleo de métricas (telefone, senão e-mail),
   a mesma régua de "clientes novos" da Visão geral.
4. Os atalhos filtram a lista e o resumo juntos; a contagem de cada atalho é
   feita sem o atalho escolhido, para o dono ver quantos tem em cada um.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from apps.stores.metrics import hoje_local
from apps.stores.models import Store, StoreOrder

User = get_user_model()


@pytest.fixture
def loja(db):
    dono = User.objects.create_user(username='dono-cmp', email='dono-cmp@x.com', password='x')
    return Store.objects.create(name='Loja Comparada', slug='loja-cmp', owner=dono)


@pytest.fixture
def api(loja):
    c = APIClient()
    c.force_authenticate(user=loja.owner)
    return c


def _pedido(loja, total, dias_atras=0, fone='63999990000', status=None, payment_status=None, **extra):
    p = StoreOrder.objects.create(
        store=loja,
        customer_name=extra.pop('nome', 'Cliente'),
        customer_phone=fone,
        subtotal=Decimal(str(total)),
        total=Decimal(str(total)),
        status=status or StoreOrder.OrderStatus.DELIVERED,
        payment_status=payment_status or StoreOrder.PaymentStatus.PAID,
        **extra,
    )
    quando = timezone.now() - timedelta(days=dias_atras)
    # created_at é auto_now_add: só dá para posicionar no tempo com update().
    StoreOrder.objects.filter(pk=p.pk).update(created_at=quando, paid_at=quando)
    p.refresh_from_db()
    return p


def _semana():
    """Últimos 7 dias terminando hoje; a anterior é hoje-13 … hoje-7."""
    hoje = hoje_local()
    return {'date_from': (hoje - timedelta(days=6)).isoformat(), 'date_to': hoje.isoformat()}


def _resumo(api, loja, **params):
    r = api.get('/api/v1/stores/orders/resumo/', {'store': loja.slug, **params})
    assert r.status_code == 200, r.content
    return r.json()


@pytest.mark.django_db
class TestResumoComparado:
    def test_sem_periodo_fechado_nao_compara(self, api, loja):
        _pedido(loja, 100, dias_atras=1)
        d = _resumo(api, loja, date_from=(hoje_local() - timedelta(days=6)).isoformat())
        assert d['anterior'] is None
        assert d['variacao'] is None
        assert d['periodo_anterior'] is None

    def test_compara_com_a_janela_igual_logo_antes(self, api, loja):
        _pedido(loja, 150, dias_atras=2)
        _pedido(loja, 100, dias_atras=9)
        _pedido(loja, 999, dias_atras=20)
        hoje = hoje_local()

        d = _resumo(api, loja, **_semana())

        assert d['faturamento'] == '150.00'
        assert d['anterior']['faturamento'] == '100.00'
        assert d['anterior']['pedidos'] == 1
        assert d['variacao']['faturamento'] == 50.0
        assert d['variacao']['pedidos'] == 0.0
        assert d['periodo_anterior'] == {
            'de': (hoje - timedelta(days=13)).isoformat(),
            'ate': (hoje - timedelta(days=7)).isoformat(),
        }

    def test_anterior_herda_os_outros_filtros(self, api, loja):
        _pedido(loja, 100, dias_atras=9, payment_method='pix')
        _pedido(loja, 50, dias_atras=9, payment_method='card')
        _pedido(loja, 80, dias_atras=1, payment_method='pix')

        d = _resumo(api, loja, payment_method='pix', **_semana())

        assert d['anterior']['faturamento'] == '100.00'

    def test_variacao_vazia_quando_antes_era_zero(self, api, loja):
        _pedido(loja, 100, dias_atras=1)
        d = _resumo(api, loja, **_semana())
        assert d['anterior']['faturamento'] == '0.00'
        assert d['variacao']['faturamento'] is None

    def test_ticket_sem_venda_nao_e_queda_de_100(self, api, loja):
        # Ticket é razão: sem venda no período, ele não existe — não é zero.
        # Antes saía "▼ 100%" em vermelho no Hoje antes do primeiro pedido.
        _pedido(loja, 80, dias_atras=9)

        d = _resumo(api, loja, **_semana())

        assert d['ticket_medio'] is None
        assert d['variacao']['ticket_medio'] is None
        assert d['variacao']['faturamento'] == -100.0

    def test_periodo_invertido_nao_compara(self, api, loja):
        hoje = hoje_local()
        d = _resumo(api, loja, date_from=hoje.isoformat(), date_to=(hoje - timedelta(days=6)).isoformat())
        assert d['anterior'] is None

    def test_cancelados_e_reembolsados_tem_variacao_somada(self, api, loja):
        _pedido(loja, 10, dias_atras=1, status=StoreOrder.OrderStatus.CANCELLED)
        _pedido(loja, 10, dias_atras=1, status=StoreOrder.OrderStatus.REFUNDED,
                payment_status=StoreOrder.PaymentStatus.REFUNDED)
        _pedido(loja, 10, dias_atras=9, status=StoreOrder.OrderStatus.CANCELLED)

        d = _resumo(api, loja, **_semana())

        assert d['anterior']['cancelados_e_reembolsados'] == 1
        assert d['variacao']['cancelados_e_reembolsados'] == 100.0

    def test_cliente_novo_so_na_primeira_compra_paga(self, api, loja):
        _pedido(loja, 10, dias_atras=40, fone='63911110000')       # A: antigo
        _pedido(loja, 10, dias_atras=1, fone='63911110000')
        _pedido(loja, 10, dias_atras=1, fone='63922220000')        # B: novo
        _pedido(loja, 10, dias_atras=40, fone='63933330000',       # C: antes só cancelou
                status=StoreOrder.OrderStatus.CANCELLED)
        _pedido(loja, 10, dias_atras=1, fone='63933330000')
        _pedido(loja, 10, dias_atras=1, fone='')                   # sem identidade

        d = _resumo(api, loja, **_semana())

        assert d['clientes_unicos'] == 3
        assert d['clientes_novos'] == 2

    def test_pedido_de_teste_nao_faz_cliente_antigo(self, api, loja):
        _pedido(loja, 10, dias_atras=40, fone='63944440000', metadata={'is_test': True})
        _pedido(loja, 10, dias_atras=1, fone='63944440000')

        d = _resumo(api, loja, **_semana())

        assert d['clientes_novos'] == 1

    def test_cliente_novo_e_de_cada_loja(self, api, loja):
        outra = Store.objects.create(name='Outra', slug='outra-cmp', owner=loja.owner)
        _pedido(outra, 10, dias_atras=40, fone='63955550000')
        _pedido(loja, 10, dias_atras=1, fone='63955550000')

        d = _resumo(api, loja, **_semana())

        assert d['clientes_novos'] == 1

    def test_com_cupom_so_conta_pedido_que_faturou(self, api, loja):
        _pedido(loja, 10, dias_atras=1, coupon_code='X')
        _pedido(loja, 10, dias_atras=1, coupon_code='Y', status=StoreOrder.OrderStatus.CANCELLED)

        d = _resumo(api, loja, **_semana())

        assert d['com_cupom'] == 1


def _listar(api, loja, **params):
    r = api.get('/api/v1/stores/orders/', {'store': loja.slug, 'page_size': 100, **params})
    assert r.status_code == 200, r.content
    d = r.json()
    return d['results'] if isinstance(d, dict) and 'results' in d else d


def _cliente(loja, nome):
    return User.objects.create_user(username=f'{nome}-{loja.slug}', email=f'{nome}@x.com', password='x')


@pytest.mark.django_db
class TestSegmentoDePedido:
    def test_com_cupom_filtra_a_lista(self, api, loja):
        _pedido(loja, 10, dias_atras=1, coupon_code='A')
        _pedido(loja, 10, dias_atras=1, coupon_code='B')
        _pedido(loja, 10, dias_atras=1)

        assert len(_listar(api, loja, segmento='com_cupom')) == 2

    def test_primeiro_pedido_e_a_primeira_compra_paga(self, api, loja):
        primeiro = _pedido(loja, 10, dias_atras=5, fone='63911110000')
        _pedido(loja, 10, dias_atras=1, fone='63911110000')
        _pedido(loja, 10, dias_atras=6, fone='63911110000', status=StoreOrder.OrderStatus.CANCELLED)

        ids = [p['id'] for p in _listar(api, loja, segmento='primeiro_pedido')]

        assert ids == [str(primeiro.id)]

    def test_vip_usa_a_regua_de_clientes(self, api, loja):
        from apps.stores import metrics
        from apps.stores.api.views.order_views import StoreCustomerViewSet

        vip, quase = _cliente(loja, 'vip'), _cliente(loja, 'quase')
        for i in range(metrics.PEDIDOS_VIP):
            _pedido(loja, 10, dias_atras=i + 1, fone='63922220000', customer=vip)
        for i in range(metrics.PEDIDOS_VIP - 1):
            _pedido(loja, 10, dias_atras=i + 1, fone='63933330000', customer=quase)

        assert len(_listar(api, loja, segmento='vip')) == metrics.PEDIDOS_VIP
        assert StoreCustomerViewSet.PEDIDOS_VIP == metrics.PEDIDOS_VIP

    def test_pedido_sem_cliente_fica_fora_de_primeiro_e_vip(self, api, loja):
        _pedido(loja, 10, dias_atras=1, fone='')

        assert _listar(api, loja, segmento='primeiro_pedido') == []
        assert _listar(api, loja, segmento='vip') == []

    def test_segmento_desconhecido_e_ignorado(self, api, loja):
        _pedido(loja, 10, dias_atras=1, coupon_code='A')
        _pedido(loja, 10, dias_atras=1)

        assert len(_listar(api, loja, segmento='xpto')) == 2

    def test_resumo_respeita_o_segmento(self, api, loja):
        _pedido(loja, 10, dias_atras=1, coupon_code='A')
        _pedido(loja, 10, dias_atras=1, coupon_code='B')
        _pedido(loja, 10, dias_atras=1)

        assert _resumo(api, loja, segmento='com_cupom', **_semana())['pedidos'] == 2

    def test_contagem_dos_segmentos_nao_herda_o_filtro(self, api, loja):
        _pedido(loja, 10, dias_atras=1, coupon_code='A', fone='63911110000')
        _pedido(loja, 10, dias_atras=1, fone='63922220000')

        sem = _resumo(api, loja, **_semana())['segmentos']
        com = _resumo(api, loja, segmento='com_cupom', **_semana())['segmentos']

        assert sem == com == {'todos': 2, 'primeiro_pedido': 2, 'com_cupom': 1, 'vip': 0}

    def test_contagem_dos_segmentos_respeita_a_busca(self, api, loja):
        _pedido(loja, 10, dias_atras=1, coupon_code='A', nome='Marinete Souza')
        _pedido(loja, 10, dias_atras=1, coupon_code='B', nome='Raylane Lima')

        d = _resumo(api, loja, search='marinete', **_semana())

        assert d['segmentos']['com_cupom'] == 1
