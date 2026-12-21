"""Jornada de avaliação do cliente (21/12).

O voto pelo WhatsApp (botões 1–5) já CRIA a avaliação. O robô, para nota de
1 a 3, manda o link do pedido pedindo "conta o que deu errado". A página abria,
achava a avaliação e mostrava só "Obrigado": o POST daria 409 e não havia
PATCH. Quem reclamou não tinha onde dizer o motivo (102 das 106 avaliações
vieram do WhatsApp e nenhuma tem comentário).

E a nota por prato nunca chegou: o pedido público não dizia o `product` de cada
item, então o cartão não tinha o que avaliar (0 notas por prato no banco).
"""
from django.contrib.auth import get_user_model
from django.core.cache import cache
from rest_framework.test import APITestCase

from apps.stores.models import Store, StoreOrder, StoreOrderItem, StoreProduct, StoreReview

User = get_user_model()


class AvaliacaoDoClienteTests(APITestCase):
    def setUp(self):
        cache.clear()  # o limite de envios mora no cache
        self.dono = User.objects.create_user(username='dono-cli', email='dono-cli@t.com', password='x')
        self.loja = Store.objects.create(
            name='Loja Cli', slug='loja-cli', owner=self.dono, status='active',
            metadata={'google_review_url': 'https://g.page/r/loja-cli/review'},
        )
        self.prato = StoreProduct.objects.create(store=self.loja, name='Salada Camarão', slug='salada-camarao', price=40)
        self.outro_prato = StoreProduct.objects.create(store=self.loja, name='Caldo Verde', slug='caldo-verde', price=20)
        self.pedido = StoreOrder.objects.create(
            store=self.loja, status='delivered', subtotal=40, total=40,
            customer_name='Bethoven', delivery_method='delivery',
        )
        StoreOrderItem.objects.create(
            order=self.pedido, product=self.prato, product_name='Salada Camarão',
            quantity=1, unit_price=40, subtotal=40,
        )
        self.url = f'/api/v1/stores/orders/by-token/{self.pedido.access_token}/review/'

    def _voto_do_whatsapp(self, nota):
        return StoreReview.objects.create(
            store=self.loja, order=self.pedido, rating=nota, customer_name='Bethoven',
        )

    # ── completar o voto do WhatsApp ─────────────────────────────────────
    def test_voto_do_whatsapp_se_completa_pelo_link(self):
        self._voto_do_whatsapp(2)
        resp = self.client.patch(self.url, {
            'comment': 'Atrasou · veio frio',
            'rating_entrega': 1,
            'items': [{'product': str(self.prato.id), 'rating': 2}],
        }, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        av = StoreReview.objects.get(order=self.pedido)
        self.assertEqual(av.comment, 'Atrasou · veio frio')
        self.assertEqual(av.rating, 2)  # a nota do WhatsApp fica
        self.assertEqual(av.rating_entrega, 1)
        self.assertEqual(list(av.items.values_list('rating', flat=True)), [2])

    def test_completar_pode_trocar_a_nota(self):
        self._voto_do_whatsapp(1)
        resp = self.client.patch(self.url, {'rating': 3}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(StoreReview.objects.get(order=self.pedido).rating, 3)

    def test_nota_do_prato_enviada_de_novo_atualiza_em_vez_de_duplicar(self):
        self._voto_do_whatsapp(4)
        item = [{'product': str(self.prato.id), 'rating': 2}]
        self.client.patch(self.url, {'items': item}, format='json')
        item[0]['rating'] = 5
        resp = self.client.patch(self.url, {'items': item}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        av = StoreReview.objects.get(order=self.pedido)
        self.assertEqual(list(av.items.values_list('rating', flat=True)), [5])

    def test_completar_nao_aceita_prato_de_fora_do_pedido(self):
        self._voto_do_whatsapp(4)
        resp = self.client.patch(self.url, {
            'items': [{'product': str(self.outro_prato.id), 'rating': 1}],
        }, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_completar_nao_troca_o_nome_do_cliente(self):
        self._voto_do_whatsapp(3)
        self.client.patch(self.url, {'customer_name': 'Outro Nome', 'comment': 'ok'}, format='json')
        self.assertEqual(StoreReview.objects.get(order=self.pedido).customer_name, 'Bethoven')

    def test_completar_sem_avaliacao_e_404(self):
        resp = self.client.patch(self.url, {'comment': 'oi'}, format='json')
        self.assertEqual(resp.status_code, 404)

    def test_retirada_nao_completa_nota_de_entrega(self):
        self.pedido.delivery_method = 'pickup'
        self.pedido.save(update_fields=['delivery_method'])
        self._voto_do_whatsapp(2)
        resp = self.client.patch(self.url, {'rating_entrega': 1}, format='json')
        self.assertEqual(resp.status_code, 400)

    # ── POST ─────────────────────────────────────────────────────────────
    def test_post_repetido_continua_409(self):
        self._voto_do_whatsapp(5)
        resp = self.client.post(self.url, {'rating': 1}, format='json')
        self.assertEqual(resp.status_code, 409)

    def test_post_grava_o_nome_do_pedido(self):
        resp = self.client.post(self.url, {'rating': 5, 'customer_name': 'Qualquer'}, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(StoreReview.objects.get(order=self.pedido).customer_name, 'Bethoven')

    # ── limite só para quem grava ────────────────────────────────────────
    def test_abrir_a_pagina_varias_vezes_nao_esgota_o_limite(self):
        self._voto_do_whatsapp(3)
        for _ in range(12):
            self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self.client.patch(self.url, {'comment': 'frio'}, format='json').status_code, 200)

    # ── pedido público: o que a folha precisa ────────────────────────────
    def test_pedido_publico_diz_o_produto_de_cada_item(self):
        resp = self.client.get(f'/api/v1/stores/orders/by-token/{self.pedido.access_token}/')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data['items'][0]['product'], str(self.prato.id))

    def test_pedido_publico_traz_o_link_do_google_da_loja(self):
        resp = self.client.get(f'/api/v1/stores/orders/by-token/{self.pedido.access_token}/')
        self.assertEqual(resp.data['store']['google_review_url'], 'https://g.page/r/loja-cli/review')

    def test_loja_sem_link_do_google_manda_vazio(self):
        self.loja.metadata = {}
        self.loja.save(update_fields=['metadata'])
        resp = self.client.get(f'/api/v1/stores/orders/by-token/{self.pedido.access_token}/')
        self.assertEqual(resp.data['store']['google_review_url'], '')
