"""`meu_papel` no StoreSerializer: o painel esconde do menu o que o papel não
pode usar. A regra TEM de ser a de `get_member_role` (a que o servidor usa para
recusar), e o custo não pode crescer com o número de lojas da lista.
"""
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, APITestCase

from apps.stores.api.serializers import StoreSerializer
from apps.stores.models import Store, StoreTeamMember
from apps.stores.permissions import get_member_role
from apps.whatsapp.models import WhatsAppAccount

User = get_user_model()
URL = '/api/v1/stores/stores/'


def _itens(resposta):
    dados = resposta.json()
    return dados.get('results', dados) if isinstance(dados, dict) else dados


class MeuPapelNaLojaTest(APITestCase):
    def setUp(self):
        self.dono = User.objects.create_user(username='papel-dono', email='pd@real.com', password='x')
        self.pessoa = User.objects.create_user(username='papel-pessoa', email='pp@real.com', password='x')
        self.n = 0

    def _loja(self, owner=None):
        self.n += 1
        return Store.objects.create(
            name=f'Papel {self.n}', slug=f'papel-{self.n}', owner=owner or self.dono, status='active',
        )

    def _papeis(self, usuario):
        self.client.force_authenticate(usuario)
        r = self.client.get(URL)
        self.assertEqual(r.status_code, 200, r.content)
        return {i['slug']: i['meu_papel'] for i in _itens(r)}

    def test_dono_do_cadastro_e_owner(self):
        loja = self._loja()
        self.assertEqual(self._papeis(self.dono), {loja.slug: 'owner'})

    def test_papel_pela_equipe(self):
        lojas = {}
        for papel in ('owner', 'manager', 'operator', 'viewer'):
            loja = self._loja()
            StoreTeamMember.objects.create(tenant=loja, user=self.pessoa, role=papel, is_active=True)
            lojas[loja.slug] = papel
        self.assertEqual(self._papeis(self.pessoa), lojas)

    def test_staff_legado_vale_gerente(self):
        loja = self._loja()
        loja.staff.add(self.pessoa)
        self.assertEqual(self._papeis(self.pessoa), {loja.slug: 'manager'})

    def test_staff_legado_vence_a_equipe_como_no_servidor(self):
        # get_member_role olha o staff antes da equipe: é o que o servidor usa
        # para recusar, então é o que o menu tem de ver.
        loja = self._loja()
        loja.staff.add(self.pessoa)
        StoreTeamMember.objects.create(tenant=loja, user=self.pessoa, role='viewer', is_active=True)
        self.assertEqual(self._papeis(self.pessoa), {loja.slug: 'manager'})

    def test_membro_inativo_nao_tem_papel(self):
        # Inativo nem aparece na lista (accessible_store_ids); no serializer
        # solto, o papel é None — igual a get_member_role.
        loja = self._loja()
        StoreTeamMember.objects.create(tenant=loja, user=self.pessoa, role='manager', is_active=False)
        self.assertEqual(self._papeis(self.pessoa), {})
        request = APIRequestFactory().get(URL)
        request.user = self.pessoa
        dados = StoreSerializer(loja, context={'request': request}).data
        self.assertIsNone(dados['meu_papel'])

    def test_sem_login_nao_tem_papel(self):
        from django.contrib.auth.models import AnonymousUser
        loja = self._loja()
        request = APIRequestFactory().get(URL)
        request.user = AnonymousUser()
        self.assertIsNone(StoreSerializer(loja, context={'request': request}).data['meu_papel'])

    def test_bate_com_get_member_role_em_todas_as_combinacoes(self):
        outro_dono = User.objects.create_user(username='papel-outro', email='po@real.com', password='x')
        propria = self._loja(owner=self.pessoa)
        lojas = [propria]
        for papel in ('owner', 'manager', 'operator', 'viewer'):
            loja = self._loja(owner=outro_dono)
            StoreTeamMember.objects.create(tenant=loja, user=self.pessoa, role=papel, is_active=True)
            lojas.append(loja)
        legado = self._loja(owner=outro_dono)
        legado.staff.add(self.pessoa)
        lojas.append(legado)
        papeis = self._papeis(self.pessoa)
        self.assertEqual(len(papeis), len(lojas))
        for loja in lojas:
            self.assertEqual(papeis[loja.slug], get_member_role(self.pessoa, loja), loja.slug)


class MeuPapelSemNMais1Test(APITestCase):
    """O teste de N+1 da listagem usa só lojas do owner (o atalho não consulta
    nada). Aqui a pessoa entra pela equipe e pelo staff legado: é o caminho que
    consulta o banco.

    Toda loja tem WhatsApp ligado, como no teste da listagem: loja SEM conta
    direta ainda custa 1 consulta própria em `whatsapp_conectado`
    (`get_whatsapp_account` procura pela integração) — dívida anterior, fora
    deste campo."""

    def setUp(self):
        self.dono = User.objects.create_user(username='papel-nq-dono', email='pnd@real.com', password='x')
        self.pessoa = User.objects.create_user(username='papel-nq', email='pnq@real.com', password='x')
        self.client.force_authenticate(self.pessoa)
        self.n = 0

    def _conta(self, sufixo):
        return WhatsAppAccount.objects.create(
            name=f'c{sufixo}', phone_number_id=f'pn-pnq-{sufixo}', waba_id=f'w-pnq-{sufixo}',
            phone_number='5511999990000',
        )

    def _par_de_lojas(self):
        self.n += 1
        equipe = Store.objects.create(name=f'E{self.n}', slug=f'pnq-e-{self.n}', owner=self.dono,
                                      status='active', whatsapp_account=self._conta(f'e{self.n}'))
        StoreTeamMember.objects.create(tenant=equipe, user=self.pessoa, role='operator', is_active=True)
        legado = Store.objects.create(name=f'L{self.n}', slug=f'pnq-l-{self.n}', owner=self.dono,
                                      status='active', whatsapp_account=self._conta(f'l{self.n}'))
        legado.staff.add(self.pessoa)

    def _queries(self):
        with CaptureQueriesContext(connection) as ctx:
            r = self.client.get(URL)
        self.assertEqual(r.status_code, 200, r.content)
        return len(ctx), len(_itens(r))

    def test_queries_nao_escalam_com_lojas_da_equipe(self):
        self._par_de_lojas()
        self._queries()  # aquece caches de processo
        q1, n1 = self._queries()
        for _ in range(3):
            self._par_de_lojas()
        q4, n4 = self._queries()
        self.assertEqual((n1, n4), (2, 8))
        self.assertEqual(q4, q1, f'{q1} queries com 2 lojas, {q4} com 8')
