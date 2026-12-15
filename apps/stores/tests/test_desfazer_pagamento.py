"""Desfazer um pagamento LANÇADO À MÃO (registrar-pagamento).

O caso que pediu isto (CE-2612151525, Cê, 15/12): link de cartão aberto, o
atendente lançou "débito recebido" às 11:46:28 e o Mercado Pago aprovou o link
no crédito 33 s depois. O pedido ficou com dois "Recebido" de R$ 73,98 —
dinheiro entrou uma vez, o relatório de pagamentos contou duas — e não havia
como tirar o lançamento errado sem mexer no banco.

Regras:
- só desfaz o que foi lançado à mão; cobrança do gateway é estorno, outro fluxo;
- nada é apagado: a cobrança vira `cancelled` e o registro diz quem desfez e
  quando (o relatório já ignora o que não é `completed`);
- o pedido volta à verdade das cobranças que sobraram: rótulo, `paid_at` e
  forma de pagamento (a gaveta conta `payment_method='cash'` do pedido).
"""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.stores import metrics
from apps.stores.models import Store, StoreOrder, StorePayment

User = get_user_model()


class DesfazerPagamentoTest(APITestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='dono-dp', password='x')
        self.store = Store.objects.create(
            name='Loja DP', slug='loja-dp', owner=self.owner, status='active')
        self.client.force_authenticate(user=self.owner)

    def _pedido(self, total='80.00', payment_status='pending', method='pix', status='confirmed'):
        return StoreOrder.objects.create(
            store=self.store, customer_name='Cliente', customer_phone='5563999990000',
            status=status, payment_status=payment_status, payment_method=method,
            subtotal=Decimal(total), total=Decimal(total),
        )

    def _do_gateway(self, pedido, valor, metodo='credit_card'):
        """Cobrança que o Mercado Pago aprovou (não tem `registro_manual`).

        O pedido é relido: o `_sync_with_order` regrava o pedido com o objeto
        que recebeu, e um objeto velho do teste desfaria o que o lançamento fez
        — no webhook de verdade o pedido sempre vem do banco."""
        return StorePayment.objects.create(
            order=StoreOrder.objects.get(pk=pedido.pk), store=self.store, amount=Decimal(valor),
            payment_method=metodo, status=StorePayment.PaymentStatus.COMPLETED,
            external_id='194284965477', paid_at=timezone.now(),
        )

    def _lancar(self, pedido, metodo, valor=None):
        body = {'payment_method': metodo}
        if valor is not None:
            body['amount'] = valor
        resp = self.client.post(
            f'/api/v1/stores/orders/{pedido.id}/registrar-pagamento/', body, format='json')
        assert resp.status_code == 201, resp.content
        return StorePayment.objects.get(pk=resp.json()['payment']['id'])

    def _desfazer(self, pedido, cobranca, slug=False, **extra):
        base = f'/api/v1/stores/{self.store.slug}/orders' if slug else '/api/v1/stores/orders'
        return self.client.post(
            f'{base}/{pedido.id}/desfazer-pagamento/',
            {'payment_id': str(cobranca.id), **extra}, format='json')

    # ── o caso da Neury ───────────────────────────────────────────────────

    def test_debito_lancado_em_cima_do_link_sai_e_o_pedido_fica_no_credito(self):
        pedido = self._pedido('73.98', method='pix')
        debito = self._lancar(pedido, 'debit_card')
        credito = self._do_gateway(pedido, '73.98', 'credit_card')
        pedido.refresh_from_db()
        assert pedido.amount_paid == Decimal('147.96')  # o defeito

        resp = self._desfazer(pedido, debito)

        assert resp.status_code == 200, resp.content
        pedido.refresh_from_db()
        assert pedido.payment_status == 'paid'
        assert pedido.payment_method == 'credit_card'
        assert pedido.amount_paid == Decimal('73.98')
        assert pedido.paid_at == credito.paid_at
        debito.refresh_from_db()
        assert debito.status == 'cancelled'

    def test_quem_desfez_fica_gravado(self):
        pedido = self._pedido('50.00')
        debito = self._lancar(pedido, 'debit_card')
        self._desfazer(pedido, debito, motivo='era o link do MP')
        debito.refresh_from_db()
        desfeito = debito.metadata['registro_manual']['desfeito']
        assert desfeito['user_id'] == str(self.owner.id)
        assert desfeito['usuario'] == 'dono-dp'
        assert desfeito['em']
        assert desfeito['motivo'] == 'era o link do MP'
        # O lançamento original continua lá — nada é apagado.
        assert debito.metadata['registro_manual']['usuario'] == 'dono-dp'
        assert debito.amount == Decimal('50.00')

    # ── o pedido volta à verdade ──────────────────────────────────────────

    def test_so_tinha_o_lancamento_volta_a_aguardar_e_sai_da_receita(self):
        pedido = self._pedido('80.00', method='pix')
        dinheiro = self._lancar(pedido, 'cash')
        pedido.refresh_from_db()
        assert pedido.payment_method == 'cash'

        self._desfazer(pedido, dinheiro)

        pedido.refresh_from_db()
        assert pedido.payment_status == 'pending'
        assert pedido.paid_at is None
        assert pedido.amount_due == Decimal('80.00')
        # Fica 'cash' e a gaveta cobra um dinheiro que não entrou.
        assert pedido.payment_method == 'pix'
        assert not metrics.pedidos_de_receita(loja=self.store).exists()

    def test_sobrou_parte_volta_a_parcial(self):
        pedido = self._pedido('100.00', method='pix')
        self._do_gateway(pedido, '30.00', 'pix')
        # A trava de parcial do webhook: PIX a menor deixa o pedido em processing.
        StoreOrder.objects.filter(pk=pedido.pk).update(payment_status='processing', paid_at=None)
        dinheiro = self._lancar(pedido, 'cash')  # os 70 que faltavam
        pedido.refresh_from_db()
        assert pedido.payment_status == 'paid'

        self._desfazer(pedido, dinheiro)

        pedido.refresh_from_db()
        assert pedido.payment_status == 'processing'
        assert pedido.paid_at is None
        assert pedido.amount_due == Decimal('70.00')
        assert pedido.payment_method == 'pix'

    def test_pedido_que_ja_estava_pago_antes_do_lancamento_continua_pago(self):
        """Pago pelo rótulo com cobrança a menor: o lançamento completou o
        resto. Desfazer o lançamento não pode tirar o pedido do faturamento —
        ele já estava lá antes de alguém lançar."""
        pedido = self._pedido('100.00', payment_status='paid', method='pix')
        self._do_gateway(pedido, '60.00', 'pix')
        pedido.refresh_from_db()
        paid_at = pedido.paid_at
        dinheiro = self._lancar(pedido, 'cash')

        self._desfazer(pedido, dinheiro)

        pedido.refresh_from_db()
        assert pedido.payment_status == 'paid'
        assert pedido.paid_at == paid_at
        assert pedido.amount_due == Decimal('40.00')

    def test_lancamento_guarda_como_o_pedido_estava(self):
        pedido = self._pedido('80.00', method='pix')
        cobranca = self._lancar(pedido, 'cash')
        antes = cobranca.metadata['registro_manual']['antes']
        assert antes == {'payment_status': 'pending', 'payment_method': 'pix', 'paid_at': None}

    # ── o que precisa ser recusado ────────────────────────────────────────

    def test_cobranca_do_mercado_pago_nao_se_desfaz_aqui(self):
        pedido = self._pedido('73.98')
        credito = self._do_gateway(pedido, '73.98')

        resp = self._desfazer(pedido, credito)

        assert resp.status_code == 400, resp.content
        assert resp.json()['code'] == 'nao_e_lancamento_manual'
        credito.refresh_from_db()
        assert credito.status == 'completed'

    def test_desfazer_duas_vezes_recusa_a_segunda(self):
        pedido = self._pedido('80.00')
        dinheiro = self._lancar(pedido, 'cash')
        assert self._desfazer(pedido, dinheiro).status_code == 200

        resp = self._desfazer(pedido, dinheiro)

        assert resp.status_code == 400
        assert resp.json()['code'] == 'ja_desfeito'

    def test_cobranca_de_outro_pedido_nao_serve(self):
        pedido = self._pedido('80.00')
        outro = self._pedido('80.00')
        dinheiro_do_outro = self._lancar(outro, 'cash')

        resp = self._desfazer(pedido, dinheiro_do_outro)

        assert resp.status_code == 404
        dinheiro_do_outro.refresh_from_db()
        assert dinheiro_do_outro.status == 'completed'

    def test_sem_payment_id_recusa(self):
        pedido = self._pedido('80.00')
        resp = self.client.post(
            f'/api/v1/stores/orders/{pedido.id}/desfazer-pagamento/', {}, format='json')
        assert resp.status_code == 400

    def test_loja_alheia_nao_enxerga(self):
        pedido = self._pedido('80.00')
        dinheiro = self._lancar(pedido, 'cash')
        outro = User.objects.create_user(username='intruso-dp', password='x')
        Store.objects.create(name='Outra', slug='outra-dp', owner=outro, status='active')
        self.client.force_authenticate(user=outro)

        resp = self._desfazer(pedido, dinheiro)

        assert resp.status_code in (403, 404)
        dinheiro.refresh_from_db()
        assert dinheiro.status == 'completed'

    # ── painel ────────────────────────────────────────────────────────────

    def test_rota_com_slug_da_loja_tambem_funciona(self):
        pedido = self._pedido('30.00')
        debito = self._lancar(pedido, 'debit_card')
        assert self._desfazer(pedido, debito, slug=True).status_code == 200

    def test_resposta_traz_o_pedido_atualizado(self):
        pedido = self._pedido('80.00')
        dinheiro = self._lancar(pedido, 'cash')
        corpo = self._desfazer(pedido, dinheiro).json()
        assert corpo['order']['payment_status'] == 'pending'
        assert Decimal(str(corpo['order']['amount_due'])) == Decimal('80.00')

    def test_avisa_o_painel_em_tempo_real(self):
        pedido = self._pedido('80.00')
        dinheiro = self._lancar(pedido, 'cash')
        with patch('apps.stores.api.views.order_views.broadcast_order_event') as avisar:
            with self.captureOnCommitCallbacks(execute=True):
                self._desfazer(pedido, dinheiro)
        tipos = [c.kwargs.get('event_type') for c in avisar.call_args_list]
        assert 'order.updated' in tipos

    def test_lista_de_cobrancas_diz_qual_foi_lancada_a_mao(self):
        """O botão só aparece na linha certa se a lista disser qual é manual."""
        pedido = self._pedido('73.98')
        debito = self._lancar(pedido, 'debit_card')
        self._do_gateway(pedido, '73.98')

        linhas = self.client.get(
            '/api/v1/stores/payments/by_order/', {'order_id': str(pedido.id)}).json()

        por_metodo = {l['payment_method']: l for l in linhas}
        manual = por_metodo['debit_card']['lancamento_manual']
        assert manual['usuario'] == 'dono-dp'
        assert manual['registrado_em']
        assert manual['desfeito_em'] is None
        assert por_metodo['credit_card']['lancamento_manual'] is None

        self._desfazer(pedido, debito)
        linhas = self.client.get(
            '/api/v1/stores/payments/by_order/', {'order_id': str(pedido.id)}).json()
        desfeito = next(l for l in linhas if l['id'] == str(debito.id))
        assert desfeito['status'] == 'cancelled'
        assert desfeito['lancamento_manual']['desfeito_em']
        assert desfeito['lancamento_manual']['desfeito_por'] == 'dono-dp'
