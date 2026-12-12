"""Rede da 99Food: várias marcas da mesma cozinha caindo numa loja só (12/12).

Mesmo esquema da rede do iFood (`merchants_da_rede`): a Agrião tem ~9 marcas na
99 e todas são preparadas na mesma cozinha. Cada marca é vinculada na 99 com o
seu próprio `app_shop_id` e tem o seu próprio `auth_token`; o pedido cai no
painel da Agrião com o nome da marca, e confirmar/pronto/cancelar volta para a
99 com o token DA MARCA, senão a 99 recusa ("pedido de outra loja").

`Store.metadata['rede_99']` = lista dos `app_shop_id` das marcas.
O nome da marca vem do próprio aviso: `order_info.shop.shop_name`.
"""
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings

from apps.entregas.services.marca import marca_do_pedido
from apps.stores.models import Store
from apps.stores.services import pedidos_da_99 as p99
from apps.stores.tests.test_pedidos_da_99 import PEDIDO, TOKEN_OK, _ok, _pedido_novo
from apps.webhooks.handlers.ninety_nine_food_handler import NinetyNineFoodHandler

User = get_user_model()


def _da_marca(codigo, nome, order_id=PEDIDO):
    dados = _pedido_novo(order_id=order_id, shop={'app_shop_id': codigo, 'shop_name': nome})
    dados['order_id'] = order_id
    return dados


@override_settings(NINETY_NINE_APP_ID='1152921557674426642', NINETY_NINE_APP_SECRET='segredo')
class Base(TestCase):
    def setUp(self):
        cache.clear()
        dono = User.objects.create_user(username='dono-rede-99', password='x')
        self.agriao = Store.objects.create(
            name='Agrião', slug='agriao-comida-saudavel', owner=dono, status='active',
            metadata={'rede_99': ['agriao-1', 'agriao-2']})
        self.outra = Store.objects.create(name='Outra', slug='outra', owner=dono, status='active')


class LojaDaRedeTests(Base):
    def test_marca_da_rede_cai_na_loja_principal(self):
        self.assertEqual(p99.loja_do_aviso('agriao-2'), self.agriao)

    def test_slug_continua_valendo(self):
        self.assertEqual(p99.loja_do_aviso('agriao-comida-saudavel'), self.agriao)
        self.assertEqual(p99.loja_do_aviso('outra'), self.outra)

    def test_codigo_fora_da_rede_nao_acha(self):
        self.assertIsNone(p99.loja_do_aviso('agriao-9'))

    def test_codigos_da_loja_incluem_principal_e_rede(self):
        self.assertEqual(p99.codigos_da_loja(self.agriao),
                         ['agriao-comida-saudavel', 'agriao-1', 'agriao-2'])
        self.assertEqual(p99.codigos_da_loja(self.outra), ['outra'])


@mock.patch('apps.stores.services.pedidos_da_99.confirmar_depois')
@mock.patch('apps.stores.services.pedidos_da_99.imprimir_depois')
class PedidoDaMarcaTests(Base):
    def test_pedido_guarda_codigo_e_nome_da_marca(self, _imp, _conf):
        pedido, _ = p99.receber_pedido_novo(self.agriao, _da_marca('agriao-1', 'Sabor Fit'), codigo='agriao-1')
        self.assertEqual(pedido.store, self.agriao)
        self.assertEqual(pedido.metadata['99food']['app_shop_id'], 'agriao-1')
        self.assertEqual(pedido.metadata['99food']['marca'], 'Sabor Fit')

    def test_pedido_da_propria_loja_fica_sem_marca(self, _imp, _conf):
        pedido, _ = p99.receber_pedido_novo(
            self.agriao, _da_marca('agriao-comida-saudavel', 'Agrião'), codigo='agriao-comida-saudavel')
        self.assertEqual(pedido.metadata['99food']['marca'], '')

    def test_selo_e_comanda_usam_o_nome_da_marca(self, _imp, _conf):
        pedido, _ = p99.receber_pedido_novo(self.agriao, _da_marca('agriao-1', 'Sabor Fit'), codigo='agriao-1')
        marca = marca_do_pedido(pedido)
        self.assertEqual(marca['nome'], 'Sabor Fit')
        self.assertEqual(marca['canal'], '99food')

    def test_sem_marca_o_selo_e_da_loja(self, _imp, _conf):
        pedido, _ = p99.receber_pedido_novo(self.agriao, _da_marca('agriao-comida-saudavel', 'Agrião'))
        self.assertEqual(marca_do_pedido(pedido)['nome'], 'Agrião')


@mock.patch('apps.stores.services.pedidos_da_99.requests')
class AcaoComTokenDaMarcaTests(Base):
    def _pedido(self, codigo, nome, order_id=PEDIDO):
        with mock.patch.object(p99, 'confirmar_depois'), mock.patch.object(p99, 'imprimir_depois'):
            pedido, _ = p99.receber_pedido_novo(self.agriao, _da_marca(codigo, nome, order_id), codigo=codigo)
        return pedido

    def test_confirmar_pede_o_token_da_marca(self, req):
        req.get.return_value = _ok(TOKEN_OK)
        req.post.return_value = _ok(True)
        p99.confirmar(self._pedido('agriao-2', 'Bowl da Casa'))
        self.assertEqual(req.get.call_args.kwargs['params']['app_shop_id'], 'agriao-2')

    def test_cada_marca_tem_o_seu_token(self, req):
        req.get.side_effect = [_ok(dict(TOKEN_OK, auth_token='TOKEN-1')),
                               _ok(dict(TOKEN_OK, auth_token='TOKEN-2'))]
        req.post.return_value = _ok(True)
        p99.confirmar(self._pedido('agriao-1', 'Sabor Fit', order_id=PEDIDO))
        self.assertEqual(req.post.call_args.kwargs['json']['auth_token'], 'TOKEN-1')
        p99.confirmar(self._pedido('agriao-2', 'Bowl da Casa', order_id=PEDIDO + 1))
        self.assertEqual(req.post.call_args.kwargs['json']['auth_token'], 'TOKEN-2')

    def test_pedido_antigo_sem_codigo_usa_o_da_loja(self, req):
        req.get.return_value = _ok(TOKEN_OK)
        req.post.return_value = _ok(True)
        pedido = self._pedido('agriao-1', 'Sabor Fit')
        meta = dict(pedido.metadata)
        meta['99food'] = {k: v for k, v in meta['99food'].items() if k != 'app_shop_id'}
        pedido.metadata = meta
        pedido.save(update_fields=['metadata'])
        p99.confirmar(pedido)
        self.assertEqual(req.get.call_args.kwargs['params']['app_shop_id'], 'agriao-comida-saudavel')


class WebhookDaMarcaTests(Base):
    @mock.patch('apps.stores.services.pedidos_da_99.confirmar_depois')
    @mock.patch('apps.stores.services.pedidos_da_99.imprimir_depois')
    def test_aviso_da_marca_vira_pedido_da_agriao_com_a_marca(self, _imp, _conf):
        payload = {'app_id': 1, 'app_shop_id': 'agriao-1', 'type': 'orderNew', 'timestamp': 1,
                   'data': _da_marca('agriao-1', 'Sabor Fit')}
        resultado = NinetyNineFoodHandler().handle(mock.Mock(pk=1), payload, {})
        self.assertTrue(resultado['processado'])
        pedido = self.agriao.orders.get()
        self.assertEqual(pedido.metadata['99food']['marca'], 'Sabor Fit')
        self.assertEqual(pedido.metadata['99food']['app_shop_id'], 'agriao-1')
