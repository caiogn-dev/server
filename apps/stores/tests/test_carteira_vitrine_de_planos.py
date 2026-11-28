"""A vitrine da carteira precisa contar o que cada plano entrega.

O CASO REAL (28/11): a Cê Saladas vendia o pacote Família "com 5 entregas
grátis", a tela da carteira já sabia escrever "E vem com 5 entregas grátis" —
e a frase nunca apareceu, porque a API devolvia o pacote sem `cupons_entrega`.
O plano de assinatura (15 saladas + 10 entregas) depende exatamente desse
número para fazer sentido no card do cardápio.
"""
from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.stores.models import Store


class CarteiraVitrineDePlanosTest(TestCase):
    def setUp(self):
        dono = get_user_model().objects.create_user(username='dona-planos', password='x')
        self.store = Store.objects.create(
            billing_exempt=True, name='Cê Saladas', slug='ce-planos', owner=dono,
            store_type='food', status='active',
        )
        self.store.metadata = {
            'cashback_enabled': True,
            'carteira_tiers': [
                {'id': 'mensal', 'nome': 'Mensal', 'paga': '553.50',
                 'credito': '599.85', 'cupons_entrega': 10},
                {'id': 'semanal', 'nome': 'Semanal', 'paga': '184.50', 'credito': '199.95'},
            ],
        }
        self.store.save(update_fields=['metadata'])

    def _carteira(self):
        return self.client.get(f'/api/v1/stores/{self.store.slug}/carteira/')

    def test_cada_pacote_diz_quantas_entregas_gratis_traz(self):
        pacotes = {p['id']: p for p in self._carteira().data['pacotes']}

        self.assertEqual(pacotes['mensal']['cupons_entrega'], 10)
        self.assertEqual(pacotes['semanal']['cupons_entrega'], 0)

    def test_a_ordem_da_vitrine_e_a_do_cadastro(self):
        """O dono escolhe qual plano abre a lista (mensal primeiro)."""
        ids = [p['id'] for p in self._carteira().data['pacotes']]
        self.assertEqual(ids, ['mensal', 'semanal'])

    def test_chamada_do_card_vem_da_loja(self):
        self.store.metadata = {
            **self.store.metadata,
            'carteira_chamada': 'Queridinha a R$ 36,90 com entrega grátis',
        }
        self.store.save(update_fields=['metadata'])

        self.assertEqual(
            self._carteira().data['chamada'],
            'Queridinha a R$ 36,90 com entrega grátis',
        )

    def test_sem_chamada_cadastrada_vem_vazio(self):
        self.assertEqual(self._carteira().data['chamada'], '')
