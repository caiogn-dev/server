"""Avaliações no painel do lojista (Onda 2 da paridade, 21/12).

O que a tela precisa e o servidor não dava:

- o resumo (nota, NPS, promotores/neutros/detratores, com comentário) num
  endpoint SEM a trava do plano Pro: era o relatório `reviews` do BI que
  alimentava a tela, e loja fora do Pro recebia 403 e via só o erro;
- filtrar a lista pelos segmentos do NPS e por "com comentário";
- o NOME do prato em cada nota por produto (vinha só o id, e o painel, que
  procura `product_name`, nunca desenhava os pratos);
- uma consulta por avaliação para buscar os itens (N+1).
"""
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from apps.stores.models import Store, StoreOrder, StoreProduct, StoreProductReview, StoreReview

User = get_user_model()


class AvaliacoesDoPainelTests(APITestCase):
    def setUp(self):
        self.dono = User.objects.create_user(username='dono-aval', email='dono-aval@t.com', password='x')
        self.loja = Store.objects.create(name='Loja Aval', slug='loja-aval', owner=self.dono, status='active')
        self.prato = StoreProduct.objects.create(store=self.loja, name='Salada Camarão', price=40)
        self.client.force_authenticate(self.dono)

    def _avaliacao(self, nota, comentario='', com_item=False):
        pedido = StoreOrder.objects.create(store=self.loja, status='delivered', subtotal=40, total=40)
        av = StoreReview.objects.create(store=self.loja, order=pedido, rating=nota, comment=comentario)
        if com_item:
            StoreProductReview.objects.create(review=av, product=self.prato, rating=nota)
        return av

    def _lista(self, **params):
        resp = self.client.get(f'/api/v1/stores/{self.loja.slug}/reviews/', params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.data['results']

    # ── itens com o nome do prato ────────────────────────────────────────
    def test_nota_do_prato_vem_com_o_nome_do_prato(self):
        self._avaliacao(3, com_item=True)
        item = self._lista()[0]['items'][0]
        self.assertEqual(item['product_name'], 'Salada Camarão')
        self.assertEqual(item['rating'], 3)

    def test_lista_nao_faz_uma_consulta_por_avaliacao(self):
        for _ in range(2):
            self._avaliacao(5, com_item=True)
        self._lista()  # aquece o cache da loja: a 1ª chamada busca a loja 2x
        with CaptureQueriesContext(connection) as poucas:
            self._lista()
        for _ in range(6):
            self._avaliacao(4, com_item=True)
        with CaptureQueriesContext(connection) as muitas:
            self._lista()
        self.assertEqual(len(muitas), len(poucas), '\n'.join(q['sql'][:120] for q in poucas.captured_queries))

    # ── filtros da lista ─────────────────────────────────────────────────
    def test_segmentos_do_nps_filtram_a_lista(self):
        for nota in (1, 3, 4, 5, 5):
            self._avaliacao(nota)
        notas = lambda seg: sorted(a['rating'] for a in self._lista(segmento=seg))
        self.assertEqual(notas('detratores'), [1, 3])
        self.assertEqual(notas('neutros'), [4])
        self.assertEqual(notas('promotores'), [5, 5])

    def test_segmento_desconhecido_nao_filtra(self):
        for nota in (1, 5):
            self._avaliacao(nota)
        self.assertEqual(len(self._lista(segmento='qualquer')), 2)

    def test_com_comentario_ignora_comentario_em_branco(self):
        self._avaliacao(5, '')
        self._avaliacao(5, '   ')
        self._avaliacao(3, 'veio frio')
        self.assertEqual([a['comment'] for a in self._lista(com_comentario='1')], ['veio frio'])

    def test_filtro_por_estrela_continua_valendo(self):
        for nota in (1, 2, 5):
            self._avaliacao(nota)
        self.assertEqual([a['rating'] for a in self._lista(rating=2)], [2])

    # ── resumo ───────────────────────────────────────────────────────────
    def _resumo(self, user=None):
        if user:
            self.client.force_authenticate(user)
        return self.client.get(f'/api/v1/stores/{self.loja.slug}/reviews/resumo/')

    def test_resumo_conta_segmentos_e_calcula_o_nps(self):
        for nota in (5, 5, 5, 4, 1):
            self._avaliacao(nota)
        self._avaliacao(5, 'muito bom')
        resp = self._resumo()
        self.assertEqual(resp.status_code, 200, resp.content)
        d = resp.data
        self.assertEqual(d['total'], 6)
        self.assertEqual(d['promotores'], 4)
        self.assertEqual(d['neutros'], 1)
        self.assertEqual(d['detratores'], 1)
        # (4 − 1) / 6 = 50
        self.assertEqual(d['nps'], 50)
        self.assertEqual(d['media'], 4.17)
        self.assertEqual(d['com_comentario'], 1)
        self.assertEqual(d['por_nota'], {'5': 4, '4': 1, '3': 0, '2': 0, '1': 1})

    def test_nps_arredonda_o_meio_para_cima(self):
        # 1 promotor em 8 = 12,5 → 13 (o arredondamento do Python daria 12)
        self._avaliacao(5)
        for _ in range(7):
            self._avaliacao(4)
        self.assertEqual(self._resumo().data['nps'], 13)

    def test_resumo_sem_avaliacao_nao_inventa_nota(self):
        d = self._resumo().data
        self.assertEqual(d['total'], 0)
        self.assertIsNone(d['media'])
        self.assertIsNone(d['nps'])

    def test_resumo_de_outra_loja_e_404(self):
        intruso = User.objects.create_user(username='intruso-aval', email='i@t.com', password='x')
        self._avaliacao(5)
        self.assertEqual(self._resumo(user=intruso).status_code, 404)

    def test_resumo_nao_conta_avaliacao_de_outra_loja(self):
        outro_dono = User.objects.create_user(username='outro-aval', email='o@t.com', password='x')
        outra = Store.objects.create(name='Outra', slug='outra-aval', owner=outro_dono, status='active')
        pedido = StoreOrder.objects.create(store=outra, status='delivered', subtotal=1, total=1)
        StoreReview.objects.create(store=outra, order=pedido, rating=1)
        self._avaliacao(5)
        self.assertEqual(self._resumo().data['total'], 1)
