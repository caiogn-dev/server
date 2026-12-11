"""Sorteio e giro da roleta de descontos (11/12).

O servidor sorteia por peso; cada giro premiado vira um StoreCoupon de 1 uso
preso ao telefone. Limite por período vale por número OU por aparelho, e o
"Quase!" também conta — senão quem tira "Quase!" gira até ganhar.
"""
import random
import threading
from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.utils import timezone

from apps.stores.models import RoletaGiro, Store, StoreCoupon, StoreOrder
from apps.stores.services.roleta_config import salvar_config
from apps.stores.services.roleta_giro import GiroRecusado, girar, resumo_do_cupom, sortear

TEL = '(63) 99999-6719'
TEL_NORM = '5563999996719'


def _premio(id_, **extra):
    p = {'id': id_, 'tipo': 'percentual', 'valor': 10, 'texto_fatia': '10% OFF', 'pedido_minimo': 40,
         'desconto_maximo': None, 'peso': 1, 'ativo': True}
    p.update(extra)
    return p


def _loja(username, slug, premios, **cfg):
    dono = get_user_model().objects.create_user(username=username, password='x')
    loja = Store.objects.create(owner=dono, name='Loja Giro', slug=slug, status='active')
    salvar_config(loja, {'ativo': True, 'premios': premios, **cfg})
    return loja


@pytest.fixture
def loja(db):
    return _loja('dono_giro', 'loja-giro', [_premio('p10')])


@pytest.fixture
def loja_quase(db):
    return _loja('dono_quase', 'loja-quase', [_premio('px', tipo='nada', valor=0, texto_fatia='Quase!')])


class _RngFixo:
    def __init__(self, valor):
        self.valor = valor

    def random(self):
        return self.valor


# ── sorteio ──────────────────────────────────────────────────────────────

def test_sorteio_respeita_peso():
    premios = [_premio('a', peso=30), _premio('b', peso=10), _premio('c', peso=60)]
    rng = random.Random(7)
    contagem = {'a': 0, 'b': 0, 'c': 0}
    for _ in range(20000):
        contagem[sortear(premios, rng)['id']] += 1
    assert 0.27 < contagem['a'] / 20000 < 0.33
    assert 0.08 < contagem['b'] / 20000 < 0.12
    assert 0.57 < contagem['c'] / 20000 < 0.63


def test_sorteio_ignora_inativo_e_peso_zero():
    premios = [_premio('off', ativo=False, peso=1000), _premio('zero', peso=0), _premio('ok', peso=1)]
    assert sortear(premios, _RngFixo(0.0))['id'] == 'ok'
    assert sortear(premios, _RngFixo(0.9999))['id'] == 'ok'


def test_sorteio_nas_bordas():
    premios = [_premio('a', peso=1), _premio('b', peso=1)]
    assert sortear(premios, _RngFixo(0.0))['id'] == 'a'
    assert sortear(premios, _RngFixo(0.9999))['id'] == 'b'


# ── giro premiado vira cupom ────────────────────────────────────────────

def test_giro_premiado_cria_cupom_preso_ao_telefone(loja):
    r = girar(loja, TEL, 'dev-1')
    giro = RoletaGiro.objects.get(store=loja)
    cupom = StoreCoupon.objects.get(store=loja, code=r['cupom']['codigo'])
    assert r['fatia'] == 'p10'
    assert r['premio'] == {'tipo': 'percentual', 'texto': '10% OFF'}
    assert cupom.code.startswith('RODA-') and len(cupom.code) == 10
    assert set(cupom.code[5:]) <= set('ABCDEFGHJKLMNPQRSTUVWXYZ23456789')
    assert cupom.usage_limit == 1 and cupom.usage_limit_per_user == 1
    assert cupom.metadata == {'origem': 'roleta', 'giro_id': str(giro.id), 'telefone': TEL_NORM}
    assert cupom.is_featured is False
    assert giro.cupom_id == cupom.id and giro.telefone == TEL_NORM and giro.dispositivo == 'dev-1'
    assert r['cupom']['resumo'] == '10% OFF a partir de R$ 40,00'


def test_validade_fim_do_dia_seguinte(loja):
    r = girar(loja, TEL, 'dev-1')
    cupom = StoreCoupon.objects.get(code=r['cupom']['codigo'])
    amanha = timezone.localdate() + timedelta(days=1)
    esperado = timezone.make_aware(datetime.combine(amanha, time(23, 59, 59)))
    assert timezone.localtime(cupom.valid_until).replace(microsecond=0) == esperado
    assert r['cupom']['valido_ate'] == amanha.isoformat()


@pytest.mark.parametrize('premio, tipo, valor, minimo, maximo, resumo', [
    (_premio('p', tipo='percentual', valor=15, pedido_minimo=60, desconto_maximo=20, texto_fatia='15% OFF'),
     'percentage', Decimal('15'), Decimal('60'), Decimal('20'), '15% OFF até R$ 20,00 a partir de R$ 60,00'),
    (_premio('p', tipo='valor', valor=5, pedido_minimo=None, texto_fatia='R$ 5 OFF'),
     'fixed', Decimal('5'), Decimal('0'), None, 'R$ 5,00 OFF'),
    (_premio('p', tipo='frete', valor=0, pedido_minimo=40, texto_fatia='Frete grátis'),
     'free_delivery', Decimal('0'), Decimal('40'), None, 'Frete grátis a partir de R$ 40,00'),
])
def test_premios_viram_o_cupom_certo(db, premio, tipo, valor, minimo, maximo, resumo):
    loja = _loja('dono_tipos', 'loja-tipos', [premio])
    r = girar(loja, TEL, 'dev-1')
    cupom = StoreCoupon.objects.get(code=r['cupom']['codigo'])
    assert cupom.discount_type == tipo
    assert cupom.discount_value == valor
    assert cupom.min_purchase == minimo
    assert cupom.max_discount == maximo
    assert resumo_do_cupom(cupom) == resumo == r['cupom']['resumo']


# ── limite por período ─────────────────────────────────────────────────

def test_quase_nao_cria_cupom_mas_conta_como_giro(loja_quase):
    r = girar(loja_quase, TEL, 'dev-1')
    assert r['cupom'] is None and r['premio'] == {'tipo': 'nada', 'texto': 'Quase!'}
    assert RoletaGiro.objects.filter(store=loja_quase).count() == 1
    assert StoreCoupon.objects.filter(store=loja_quase).count() == 0
    with pytest.raises(GiroRecusado) as e:
        girar(loja_quase, TEL, 'dev-1')
    assert e.value.motivo == 'ja_girou'


def test_bloqueio_por_telefone_em_outro_aparelho(loja):
    girar(loja, TEL, 'dev-1')
    with pytest.raises(GiroRecusado) as e:
        girar(loja, '63999996719', 'dev-2')
    assert e.value.motivo == 'ja_girou'


def test_bloqueio_por_aparelho_com_outro_telefone(loja):
    girar(loja, TEL, 'dev-1')
    with pytest.raises(GiroRecusado) as e:
        girar(loja, '63988881234', 'dev-1')
    assert e.value.motivo == 'ja_girou'


def test_aparelho_vazio_nao_bloqueia_outro_telefone(loja):
    girar(loja, TEL, '')
    girar(loja, '63988881234', '')
    assert RoletaGiro.objects.filter(store=loja).count() == 2


def _envelhecer(loja, dias):
    RoletaGiro.objects.filter(store=loja).update(criado_em=timezone.now() - timedelta(days=dias))


def test_libera_depois_do_periodo(loja):
    girar(loja, TEL, 'dev-1')
    _envelhecer(loja, 6)
    with pytest.raises(GiroRecusado) as e:
        girar(loja, TEL, 'dev-1')
    assert e.value.extra['pode_girar_em'] == (timezone.localdate() + timedelta(days=1)).isoformat()
    _envelhecer(loja, 7)
    girar(loja, TEL, 'dev-1')
    assert RoletaGiro.objects.filter(store=loja).count() == 2


def test_uma_vez_so_nunca_libera(db):
    loja = _loja('dono_uma_vez', 'loja-uma-vez', [_premio('p')], girar_de_novo_dias=0)
    girar(loja, TEL, 'dev-1')
    _envelhecer(loja, 400)
    with pytest.raises(GiroRecusado) as e:
        girar(loja, TEL, 'dev-1')
    assert e.value.extra['pode_girar_em'] is None


def test_ja_girou_devolve_cupom_ainda_valido(loja):
    codigo = girar(loja, TEL, 'dev-1')['cupom']['codigo']
    with pytest.raises(GiroRecusado) as e:
        girar(loja, TEL, 'dev-1')
    assert e.value.extra['cupom']['codigo'] == codigo
    StoreCoupon.objects.filter(code=codigo).update(used_count=1)
    with pytest.raises(GiroRecusado) as e:
        girar(loja, TEL, 'dev-1')
    assert e.value.extra['cupom'] is None


# ── quem pode girar ────────────────────────────────────────────────────

def test_roleta_desligada(loja):
    salvar_config(loja, {'ativo': False})
    with pytest.raises(GiroRecusado) as e:
        girar(loja, TEL, 'dev-1')
    assert e.value.motivo == 'roleta_desligada'


def test_sem_premio_ativo_conta_como_desligada(db):
    loja = _loja('dono_sem', 'loja-sem', [_premio('p', ativo=False)])
    with pytest.raises(GiroRecusado) as e:
        girar(loja, TEL, 'dev-1')
    assert e.value.motivo == 'roleta_desligada'


@pytest.mark.parametrize('telefone', ['', '123', 'abc', '63 9999'])
def test_telefone_invalido(loja, telefone):
    with pytest.raises(GiroRecusado) as e:
        girar(loja, telefone, 'dev-1')
    assert e.value.motivo == 'telefone_invalido'


def test_publico_sem_pedido_recusa_quem_ja_comprou(db):
    loja = _loja('dono_sp', 'loja-sem-pedido', [_premio('p')], publico='sem_pedido')
    StoreOrder.objects.create(store=loja, customer_name='C', customer_phone='63999996719', status='delivered',
                              payment_status='paid', subtotal=Decimal('40'), total=Decimal('40'))
    with pytest.raises(GiroRecusado) as e:
        girar(loja, TEL, 'dev-1')
    assert e.value.motivo == 'publico'
    girar(loja, '63988881234', 'dev-2')


def test_publico_sem_pedido_ignora_pedido_cancelado(db):
    loja = _loja('dono_sp2', 'loja-sem-pedido2', [_premio('p')], publico='sem_pedido')
    StoreOrder.objects.create(store=loja, customer_name='C', customer_phone=TEL_NORM, status='cancelled',
                              payment_status='pending', subtotal=Decimal('40'), total=Decimal('40'))
    assert girar(loja, TEL, 'dev-1')['cupom'] is not None


def test_publico_sem_conta_recusa_logado(db):
    loja = _loja('dono_sc', 'loja-sem-conta', [_premio('p')], publico='sem_conta')
    cliente = get_user_model().objects.create_user(username='cliente_logado', password='x')
    with pytest.raises(GiroRecusado) as e:
        girar(loja, TEL, 'dev-1', user=cliente)
    assert e.value.motivo == 'publico'


# ── corrida: clique duplo / duas abas ──────────────────────────────────

@pytest.mark.django_db(transaction=True)
def test_giro_concorrente_nao_duplica():
    loja = _loja('dono_corrida', 'loja-corrida', [_premio('p')])
    barreira = threading.Barrier(2)
    resultados = []

    def _tentar(aparelho):
        try:
            barreira.wait()
            girar(loja, TEL, aparelho)
            resultados.append('ok')
        except GiroRecusado as e:
            resultados.append(e.motivo)
        finally:
            connection.close()

    threads = [threading.Thread(target=_tentar, args=(f'dev-{i}',)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(resultados) == ['ja_girou', 'ok']
    assert RoletaGiro.objects.filter(store=loja).count() == 1
    assert StoreCoupon.objects.filter(store=loja).count() == 1
