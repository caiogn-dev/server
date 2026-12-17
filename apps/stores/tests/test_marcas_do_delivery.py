"""Marcas do delivery (17/12): o dono cadastra Santa Parmê, Escondidão… dentro
da Agrião, com logo, cor e os códigos da marca no iFood e no 99."""
import io
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image
from rest_framework.test import APITestCase

from apps.stores.models import MarcaDaLoja, Store, StoreOrder, StoreTeamMember
from apps.stores.models.ifood import StoreIfoodIntegration

User = get_user_model()
URL = '/api/v1/stores/marcas-do-delivery/'


def _png():
    buf = io.BytesIO()
    Image.new('RGB', (2, 2), '#8E1111').save(buf, 'PNG')
    return SimpleUploadedFile('santa.png', buf.getvalue(), content_type='image/png')


class MarcasDoDeliveryTest(APITestCase):
    def setUp(self):
        cache.clear()
        self.dono = User.objects.create_user(username='dono', email='d@t.com', password='x')
        self.outro = User.objects.create_user(username='outro', email='o@t.com', password='x')
        self.agriao = Store.objects.create(
            name='Agrião', slug='agriao', owner=self.dono, status='active',
            metadata={'rede_99': ['5764616521264138598', '5764616574519216512']},
        )
        self.ce = Store.objects.create(name='Cê', slug='ce', owner=self.dono, status='active')
        self.alheia = Store.objects.create(name='Alheia', slug='alheia', owner=self.outro, status='active')
        StoreIfoodIntegration.objects.create(
            store=self.agriao, merchant_id='principal',
            merchants_da_rede=[{'id': 'ifood-sp', 'nome': 'Santa Parmê'}, {'id': 'ifood-esc', 'nome': 'Escondidão'}],
        )
        self.sp = MarcaDaLoja.objects.create(store=self.agriao, nome='Santa Parmê',
                                             codigos=['ifood-sp', '5764616521264138598'])
        self.client.force_authenticate(self.dono)

    def _pedido_99(self, codigo, nome):
        StoreOrder.objects.create(
            store=self.agriao, customer_name='C', customer_phone='5563999000001', subtotal=Decimal('30'),
            total=Decimal('30'), payment_status='paid', status='delivered', source='99food',
            metadata={'99food': {'app_shop_id': codigo, 'marca': nome}},
        )

    def test_lista_as_marcas_com_nome_visto(self):
        self._pedido_99('5764616521264138598', 'Santa Parmê - Palmas')
        r = self.client.get(URL, {'store': 'agriao'})
        self.assertEqual(r.status_code, 200, r.content)
        marca = r.json()['marcas'][0]
        self.assertEqual((marca['nome'], marca['chave']), ('Santa Parmê', f'marca:{self.sp.pk}'))
        apps = {a['codigo']: a for a in marca['apps']}
        self.assertEqual(apps['5764616521264138598']['app'], '99')
        self.assertEqual(apps['5764616521264138598']['nome_visto'], 'Santa Parmê - Palmas')
        self.assertEqual((apps['ifood-sp']['app'], apps['ifood-sp']['nome_visto']), ('ifood', 'Santa Parmê'))
        self.assertEqual(r.json()['loja']['slug'], 'agriao')

    def test_cria_com_logo_multipart(self):
        r = self.client.post(f'{URL}?store=agriao', {
            'nome': 'Escondidão', 'cor': '#1C1917', 'codigos': '["ifood-esc"]', 'logo': _png(),
        }, format='multipart')
        self.assertEqual(r.status_code, 201, r.content)
        self.assertTrue(r.json()['logo_url'].endswith('.png'))
        self.assertEqual(MarcaDaLoja.objects.get(nome='Escondidão').codigos, ['ifood-esc'])

    def test_edita_e_apaga(self):
        r = self.client.patch(f'{URL}{self.sp.pk}/', {'cor': '#C0392B'}, format='json')
        self.assertEqual((r.status_code, r.json()['cor']), (200, '#C0392B'))
        self.assertEqual(self.client.delete(f'{URL}{self.sp.pk}/').status_code, 204)
        self.assertFalse(MarcaDaLoja.objects.filter(pk=self.sp.pk).exists())

    def test_codigo_repetido_400(self):
        r = self.client.post(f'{URL}?store=ce', {'nome': 'Cópia', 'codigos': ['IFOOD-SP']}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('Santa Parmê', r.json()['detail'])

    def test_codigo_da_propria_loja_nao_vira_marca(self):
        # O merchant principal do iFood e o app_shop_id da loja no 99 são a
        # loja, não uma marca: virar marca jogaria todos os pedidos nela.
        for codigo in ('principal', 'agriao', 'ce'):
            r = self.client.post(f'{URL}?store=agriao', {'nome': 'X', 'codigos': [codigo]}, format='json')
            self.assertEqual(r.status_code, 400, codigo)
            self.assertIn('da própria loja', r.json()['detail'])

    def test_cor_invalida_400(self):
        r = self.client.post(f'{URL}?store=agriao', {'nome': 'X', 'cor': 'vermelho'}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_loja_alheia_404(self):
        self.assertEqual(self.client.get(URL, {'store': 'alheia'}).status_code, 404)
        alheia = MarcaDaLoja.objects.create(store=self.alheia, nome='Dela')
        self.assertEqual(self.client.delete(f'{URL}{alheia.pk}/').status_code, 404)

    def test_equipe_403(self):
        equipe = User.objects.create_user(username='equipe', email='e@t.com', password='x')
        self.agriao.staff.add(equipe)
        self.client.force_authenticate(equipe)
        self.assertEqual(self.client.get(URL, {'store': 'agriao'}).status_code, 403)

    def test_dono_pela_equipe_cadastra(self):
        socio = User.objects.create_user(username='socio', email='s@t.com', password='x')
        StoreTeamMember.objects.create(tenant=self.agriao, user=socio, role='owner', is_active=True)
        self.client.force_authenticate(socio)
        self.assertEqual(self.client.get(URL, {'store': 'agriao'}).status_code, 200)
        r = self.client.patch(f'{URL}{self.sp.pk}/', {'cor': '#C0392B'}, format='json')
        self.assertEqual(r.status_code, 200, r.content)

    def test_mexer_na_marca_renova_a_soma_de_todos_os_donos(self):
        from apps.stores.services.grupo import _versao
        socio = User.objects.create_user(username='socio', email='s@t.com', password='x')
        StoreTeamMember.objects.create(tenant=self.agriao, user=socio, role='owner', is_active=True)
        antes = _versao(socio.id)
        self.client.patch(f'{URL}{self.sp.pk}/', {'cor': '#C0392B'}, format='json')
        self.assertGreater(_versao(socio.id), antes)
        antes = _versao(socio.id)
        self.client.delete(f'{URL}{self.sp.pk}/')
        self.assertGreater(_versao(socio.id), antes)

    def test_sugestoes_tiram_codigos_ja_cadastrados(self):
        self._pedido_99('5764616574519216512', 'GoPoke - Palmas')
        r = self.client.get(f'{URL}sugestoes/', {'store': 'agriao'})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(
            sorted((s['app'], s['codigo'], s['nome']) for s in r.json()),
            [('99', '5764616574519216512', 'GoPoke - Palmas'), ('ifood', 'ifood-esc', 'Escondidão')],
        )
