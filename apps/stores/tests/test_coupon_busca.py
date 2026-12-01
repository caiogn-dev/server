"""A busca da página de Cupons não filtrava nada (01/12/2026).

O painel manda `?search=`, mas o get_queryset só lia status, tipo e
vencimento: digitar "BLACK" devolvia todos os cupons e parecia quebrado.
"""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.stores.models import Store, StoreCoupon

User = get_user_model()


class BuscaDeCuponsTest(TestCase):
    def setUp(self):
        self.dono = User.objects.create_user(username='dono-busca', password='x')
        self.loja = Store.objects.create(name='Loja', slug='loja-busca', owner=self.dono, status='active')
        agora = timezone.now()
        for code, desc in [('BLACK20', 'Black Friday'), ('BEMVINDO10', 'Primeira compra'), ('NATAL15', 'Promo de black natal')]:
            StoreCoupon.objects.create(
                store=self.loja, code=code, description=desc,
                discount_type='percentage', discount_value=10,
                valid_from=agora - timedelta(days=1), valid_until=agora + timedelta(days=30),
            )
        self.api = APIClient()
        self.api.force_authenticate(self.dono)

    def _codigos(self, termo):
        r = self.api.get('/api/v1/stores/coupons/', {'store': str(self.loja.id), 'search': termo})
        assert r.status_code == 200, r.content
        dados = r.json()
        itens = dados['results'] if isinstance(dados, dict) else dados
        return sorted(c['code'] for c in itens)

    def test_busca_pelo_codigo_sem_diferenciar_maiusculas(self):
        assert self._codigos('bemvindo') == ['BEMVINDO10']

    def test_busca_tambem_pela_descricao(self):
        assert self._codigos('black') == ['BLACK20', 'NATAL15']

    def test_busca_vazia_traz_todos(self):
        assert self._codigos('') == ['BEMVINDO10', 'BLACK20', 'NATAL15']
