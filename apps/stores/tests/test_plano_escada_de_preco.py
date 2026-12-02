"""Escada de preço do plano (dono, 02/12): o maior combo é a vantagem óbvia.

O preço da salada cai com o TAMANHO do plano (35,90 → 33,90 → 31,90), o
sabor mais caro escolhido soma o acréscimo dele (Filé +2, Lombo +1) e o
Combo 15 ganha salada de presente. A quantidade de sabores não mexe no preço.
"""
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model

from apps.stores.models import Store
from apps.stores.services.plano_de_saladas import PlanoDeSaladas

User = get_user_model()

CONFIG = {
    'ativo': True,
    'tamanhos': [
        {'id': 'semanal', 'nome': 'Combo 5', 'saladas': 5, 'entregas': 2, 'dias': 7},
        {'id': 'quinzenal', 'nome': 'Combo 10', 'saladas': 10, 'entregas': 5, 'dias': 15},
        {'id': 'mensal', 'nome': 'Combo 15', 'saladas': 15, 'entregas': 10, 'dias': 30,
         'bonus': 1, 'destaque': True},
    ],
    'faixas': [
        {'id': 'classico', 'nome': 'Clássico', 'produtos': ['q', 'l', 'f'], 'max_sabores': 3,
         'precos_por_tamanho': {'semanal': '35.90', 'quinzenal': '33.90', 'mensal': '31.90'},
         'acrescimos': {'l': '1.00', 'f': '2.00'}},
        {'id': 'all', 'nome': 'ALL', 'produtos': ['q', 'l', 'f', 's'], 'todos': True,
         'precos_por_tamanho': {'semanal': '45.90', 'quinzenal': '43.90', 'mensal': '41.90'},
         'premium': ['s'], 'premium_a_cada': 5},
    ],
}


@pytest.fixture
def loja(db):
    dono = User.objects.create_user(username='dono-escada', password='x')
    return Store.objects.create(owner=dono, name='Escada', slug='escada', status='active',
                                metadata={'planos_de_saladas': CONFIG})


def test_preco_cai_com_o_tamanho(loja):
    precos = [PlanoDeSaladas.cotar(loja, t, 'classico', ['q'])['preco_unitario']
              for t in ('semanal', 'quinzenal', 'mensal')]
    assert precos == [Decimal('35.90'), Decimal('33.90'), Decimal('31.90')]


def test_quantidade_de_sabores_nao_muda_preco(loja):
    um = PlanoDeSaladas.cotar(loja, 'quinzenal', 'classico', ['q'])
    dois = PlanoDeSaladas.cotar(loja, 'quinzenal', 'classico', ['q', 'l'])
    tres = PlanoDeSaladas.cotar(loja, 'quinzenal', 'classico', ['q', 'l', 'f'])
    assert um['preco_unitario'] == Decimal('33.90')
    assert dois['preco_unitario'] == Decimal('34.90')   # Lombo +1
    assert tres['preco_unitario'] == Decimal('35.90')   # paga pelo mais caro (Filé +2)


def test_file_sozinho(loja):
    c = PlanoDeSaladas.cotar(loja, 'mensal', 'classico', ['f'])
    assert c['preco_unitario'] == Decimal('33.90')
    assert c['valor'] == Decimal('508.50')


def test_combo_15_ganha_salada_de_presente(loja):
    c = PlanoDeSaladas.cotar(loja, 'mensal', 'classico', ['q'])
    assert c['valor'] == Decimal('478.50')      # paga 15
    assert c['saladas'] == 16                    # leva 16
    assert c['bonus'] == 1


def test_reserva_credita_as_saladas_com_o_presente(loja):
    r = PlanoDeSaladas.reservar(loja, '63999990000', 'mensal', 'classico', ['q'])
    from apps.stores.models import StoreSaladPlan
    p = StoreSaladPlan.objects.get(id=r['plano_id'])
    assert p.saladas == 16 and p.valor == Decimal('478.50')


def test_mais_sabores_que_o_limite_recusa(loja):
    cfg = {**CONFIG, 'faixas': [{**CONFIG['faixas'][0], 'max_sabores': 2}]}
    loja.metadata = {'planos_de_saladas': cfg}
    with pytest.raises(ValueError):
        PlanoDeSaladas.cotar(loja, 'mensal', 'classico', ['q', 'l', 'f'])


def test_faixa_todos_vale_tudo_sem_escolha(loja):
    c = PlanoDeSaladas.cotar(loja, 'mensal', 'all', [])
    assert c['preco_unitario'] == Decimal('41.90')
    assert set(c['sabores']) == {'q', 'l', 'f', 's'}
    assert c['premium_limite'] == 3  # 16 saladas, 1 a cada 5


def test_escada_sempre_desce(loja):
    """Travado: combo maior nunca pode sair mais caro por salada."""
    for faixa in CONFIG['faixas']:
        sabores = [] if faixa.get('todos') else ['f']
        precos = [PlanoDeSaladas.cotar(loja, t, faixa['id'], sabores)['preco_unitario']
                  for t in ('semanal', 'quinzenal', 'mensal')]
        assert precos == sorted(precos, reverse=True), faixa['id']


# ── Preço gradual pela MÉDIA dos sabores (dono, 02/12 tarde) ──────────────
# "Queridinha + Filé é diferente de Queridinha + Almôndega." O sabor mais caro
# não decide sozinho: a salada custa a base do tamanho + a média dos acréscimos.
# Quem mistura paga o meio — então o sabor acima da média tem cota (a parte
# dele), senão pagaria o meio e comeria só o caro.

MONTE = {
    'ativo': True,
    'tamanhos': CONFIG['tamanhos'],
    'faixas': [{'id': 'monte', 'nome': 'Monte o seu', 'produtos': ['q', 'l', 'f', 'a', 't'],
                'max_sabores': 3, 'preco_pela_media': True,
                'precos_por_tamanho': {'semanal': '35.90', 'quinzenal': '33.90', 'mensal': '31.90'},
                'acrescimos': {'l': '1.00', 'f': '2.00', 'a': '6.00', 't': '7.00'}}],
}


@pytest.fixture
def monte(db):
    dono = User.objects.create_user(username='dono-monte', password='x')
    return Store.objects.create(owner=dono, name='Monte', slug='monte', status='active',
                                metadata={'planos_de_saladas': MONTE})


def test_mistura_paga_a_media(monte):
    p = lambda s: PlanoDeSaladas.cotar(monte, 'mensal', 'monte', s)['preco_unitario']  # noqa: E731
    assert p(['q']) == Decimal('31.90')
    assert p(['q', 'f']) == Decimal('32.90')        # +1 (média de 0 e 2)
    assert p(['q', 'a']) == Decimal('34.90')        # +3
    assert p(['a']) == Decimal('37.90')
    assert p(['q', 'f', 't']) == Decimal('34.90')   # +3


def test_sabor_acima_da_media_tem_a_parte_dele(monte):
    c = PlanoDeSaladas.cotar(monte, 'mensal', 'monte', ['q', 't'])
    assert c['premium'] == ['t']
    assert c['premium_limite'] == 8          # metade de 16


def test_um_sabor_so_nao_tem_cota(monte):
    c = PlanoDeSaladas.cotar(monte, 'mensal', 'monte', ['t'])
    assert c['premium'] == [] and c['premium_limite'] == 0


def test_tres_sabores_cota_pela_parte(monte):
    c = PlanoDeSaladas.cotar(monte, 'mensal', 'monte', ['q', 'l', 't'])   # média 2,67
    assert c['premium'] == ['t']
    assert c['premium_limite'] == 6          # ceil(16 / 3)


def test_logado_pelo_whatsapp_ve_o_plano_sem_mandar_telefone(loja, monkeypatch):
    """02/12: o dono entrou pelo WhatsApp e o cardápio não mostrava o plano —
    o navegador não tinha telefone guardado e a vitrine respondia vazio."""
    from rest_framework.test import APIClient
    # A vitrine busca produtos por UUID; aqui só importa o "meus".
    monkeypatch.setattr('apps.stores.api.views.plano_views._vitrine', lambda *a, **k: {})
    cliente = User.objects.create_user(username='cliente_5563988887777')
    cliente.set_unusable_password()
    cliente.save()
    r = PlanoDeSaladas.reservar(loja, '63988887777', 'semanal', 'classico', ['q'])
    from apps.stores.models import StoreSaladPlan
    plano = StoreSaladPlan.objects.get(id=r['plano_id'])
    PlanoDeSaladas._ativar(plano)
    c = APIClient()
    c.force_authenticate(cliente)
    for phone in ('', '63911112222'):   # sem telefone, ou com um antigo de outro número
        d = c.get(f'/api/v1/stores/{loja.slug}/planos/', {'phone': phone}).json()
        assert d['telefone_verificado'] is True, phone
        assert [m['restantes'] for m in d['meus']] == [5], phone
    anonimo = APIClient().get(f'/api/v1/stores/{loja.slug}/planos/', {'phone': '63988887777'}).json()
    assert anonimo['meus'] == []
