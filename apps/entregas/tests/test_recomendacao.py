from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.entregas.models import Rota
from apps.entregas.services import recomendacao
from apps.entregas.services.recomendacao import recomendar
from apps.entregas.services.tracado import Tracado
from apps.entregas.tests.util import HOJE, _pedido

pytestmark = pytest.mark.django_db


class _TracarFalso:
    """Ordem natural, `trecho_s` por trecho; com otimizar, `por_ultimo` vai para o fim."""

    def __init__(self):
        self.chamadas, self.ultima_chamada_otimizar, self.trecho_s, self.por_ultimo = 0, None, 600, None

    def __call__(self, origem, pontos, *, otimizar):
        self.chamadas += 1
        self.ultima_chamada_otimizar = otimizar
        ordem = list(range(len(pontos)))
        if otimizar and self.por_ultimo is not None:
            alvo = [i for i, p in enumerate(pontos) if (round(p.lat, 6), round(p.lng, 6)) == self.por_ultimo]
            ordem = [i for i in ordem if i not in alvo] + alvo
        n = len(pontos)
        return Tracado(ordem, [self.trecho_s] * n, [1000] * n, 'poli', 1000 * n, self.trecho_s * n, False)


@pytest.fixture
def tracar_falso(monkeypatch):
    falso = _TracarFalso()
    monkeypatch.setattr(recomendacao, 'tracar', falso)
    return falso


@pytest.fixture
def pedidos_norte(ce):
    return [_pedido(ce, status='ready', delivery_lat=Decimal('-10.150000'), delivery_lng=Decimal(str(-48.30 + i * 0.002)))
            for i in range(3)]


@pytest.fixture
def pedidos_sul(ce):
    return [_pedido(ce, status='ready', delivery_lat=Decimal('-10.220000'), delivery_lng=Decimal(str(-48.30 + i * 0.002)))
            for i in range(3)]


@pytest.fixture
def rota_ativa_de(ce):
    def fazer(entregador):
        n = Rota.objects.filter(loja=ce, dia=HOJE).count() + 1
        return Rota.objects.create(loja=ce, entregador=entregador, dia=HOJE, numero=n)
    return fazer


def _ids_nas_rotas(r):
    return [i for rota in r['rotas'] for p in rota['paradas'] for i in p['pedidos']]


def test_ninguem_no_turno(ce, felipe, pedidos_norte):
    felipe.no_turno = False
    felipe.save()
    r = recomendar(ce, HOJE)
    assert (r['rotas'], r['aviso']) == ([], 'Ninguém no turno')


def test_fila_vazia(ce, felipe):
    r = recomendar(ce, HOJE)
    assert (r['rotas'], r['aviso'], r['sem_localizacao']) == ([], '', [])


def test_sede_sem_localizacao(ce, felipe, pedidos_norte):  # Review Focus 2
    ce.latitude = ce.longitude = None
    ce.save()
    r = recomendar(ce, HOJE)
    assert (r['rotas'], r['aviso']) == ([], 'Sede sem localização no cadastro')


def test_dois_livres_dois_aglomerados(ce, felipe, guilhermy, pedidos_norte, pedidos_sul):
    r = recomendar(ce, HOJE)
    assert sorted(x['entregador']['nome'] for x in r['rotas']) == ['Felipe', 'Guilhermy']
    assert sorted(_ids_nas_rotas(r)) == sorted(str(p.pk) for p in pedidos_norte + pedidos_sul)
    por_rota = [{i for p in rota['paradas'] for i in p['pedidos']} for rota in r['rotas']]
    assert sorted(map(sorted, por_rota)) == sorted([sorted(str(p.pk) for p in pedidos_norte),
                                                    sorted(str(p.pk) for p in pedidos_sul)])


def test_rota_traz_eta_km_estimativa_e_tracado(ce, felipe, tracar_falso):
    p = _pedido(ce, status='ready', metadata={'delivery_quote': {'distance_km': 2}})
    agora = timezone.now()
    rota = recomendar(ce, HOJE, agora=agora)['rotas'][0]
    parada = rota['paradas'][0]
    assert parada['pedidos'] == [str(p.pk)] and parada['km'] == 2 and parada['estimativa'] == '8.00'
    assert parada['eta'] == (agora + timedelta(seconds=600)).isoformat()
    assert (rota['polyline'], rota['distancia_m'], rota['aproximado']) == ('poli', 1000, False)


def test_sem_pino_vai_para_sem_localizacao(ce, felipe):
    p = _pedido(ce, status='ready', delivery_lat=None, delivery_lng=None)
    r = recomendar(ce, HOJE)
    assert r['sem_localizacao'] == [str(p.pk)] and _ids_nas_rotas(r) == []


def test_quem_esta_na_rua_nao_recebe(ce, felipe, guilhermy, pedidos_norte, rota_ativa_de):
    rota_ativa_de(felipe)
    assert {x['entregador']['nome'] for x in recomendar(ce, HOJE)['rotas']} == {'Guilhermy'}


def test_todos_na_rua_vira_uma_rota_sem_entregador(ce, felipe, pedidos_norte, rota_ativa_de):
    rota_ativa_de(felipe)
    r = recomendar(ce, HOJE)
    assert [x['entregador'] for x in r['rotas']] == [None]


def test_mesmo_estado_nao_recalcula(ce, felipe, pedidos_norte, tracar_falso):
    recomendar(ce, HOJE)
    recomendar(ce, HOJE)
    assert tracar_falso.chamadas == 1


def test_mudou_ha_menos_de_20s_devolve_o_anterior(ce, felipe, pedidos_norte, tracar_falso):
    t0 = timezone.now()
    assert recomendar(ce, HOJE, agora=t0)['desatualizada'] is False
    _pedido(ce, status='ready')
    assert recomendar(ce, HOJE, agora=t0 + timedelta(seconds=5))['desatualizada'] is True
    assert recomendar(ce, HOJE, agora=t0 + timedelta(seconds=25))['desatualizada'] is False
    assert tracar_falso.chamadas == 2


def test_forcar_recalcula(ce, felipe, pedidos_norte, tracar_falso):
    recomendar(ce, HOJE)
    recomendar(ce, HOJE, forcar=True)
    assert tracar_falso.chamadas == 2


def test_parada_que_atrasaria_vai_para_a_frente(ce, felipe, tracar_falso):
    agora = timezone.localtime(timezone.now()).replace(second=0, microsecond=0)
    fim = agora + timedelta(minutes=40)
    if fim.date() != agora.date():
        pytest.skip('janela atravessaria a meia-noite')
    _pedido(ce, status='ready')
    _pedido(ce, status='ready')
    programado = _pedido(ce, status='ready', scheduled_date=HOJE,
                         scheduled_time=f'{(fim - timedelta(minutes=30)):%H:%M}-{fim:%H:%M}')
    tracar_falso.trecho_s = 1800
    tracar_falso.por_ultimo = (round(float(programado.delivery_lat), 6), round(float(programado.delivery_lng), 6))
    r = recomendar(ce, HOJE, agora=agora)
    paradas = r['rotas'][0]['paradas']
    assert paradas[0]['pedidos'] == [str(programado.pk)] and paradas[0]['atrasa'] is False
    assert tracar_falso.ultima_chamada_otimizar is False


def test_estimativa_usa_a_regra_da_base(ce, felipe):
    ce.metadata['entregas'] = {'pagamento': {'base': '10', 'por_km': '1', 'km_incluidos': '3'}}
    ce.save()
    _pedido(ce, status='ready', metadata={'delivery_quote': {'distance_km': 5}})
    assert recomendar(ce, HOJE)['rotas'][0]['paradas'][0]['estimativa'] == '12.00'


def test_30_paradas_um_entregador_vira_duas_rotas(ce, felipe):
    for _ in range(30):
        _pedido(ce, status='ready')
    rotas = recomendar(ce, HOJE)['rotas']
    assert [len(r['paradas']) for r in rotas] == [25, 5] and rotas[1]['entregador'] is None
