from unittest.mock import Mock

import pytest

from apps.entregas.models import Rota
from apps.entregas.services import fluxo
from apps.entregas.services.fila import fila_para_sair
from apps.entregas.services.fluxo import (
    RotaInvalida, cancelar_rota, editar_rota, enviar_rota, previa_da_rota, texto_da_rota, tirar_parada,
)
from apps.entregas.tests.util import HOJE, _pedido
from apps.stores.models import Entregador
from apps.stores.services.mensagem_do_entregador import NaoEnviado, texto_para_entregador

pytestmark = pytest.mark.django_db


@pytest.fixture
def pronto_ce(ce):
    return _pedido(ce, status='ready')


@pytest.fixture
def pronto_agriao(agriao):
    return _pedido(agriao, status='ready')


def test_envia_rota_numerada_e_marca_quem_leva(ce, agriao, felipe, pronto_ce, pronto_agriao):
    r1 = enviar_rota(ce, felipe, [[pronto_ce], [pronto_agriao]])
    r2 = enviar_rota(ce, felipe, [[_pedido(ce, status='ready')]])
    assert (r1.numero, r2.numero, r1.dia, r1.status) == (1, 2, HOJE, 'enviada')
    assert [p.ordem for p in r1.paradas.all()] == [1, 2]
    assert [list(p.pedidos.all()) for p in r1.paradas.all()] == [[pronto_ce], [pronto_agriao]]
    pronto_ce.refresh_from_db()
    assert (pronto_ce.entregador, pronto_ce.status) == (felipe, 'ready')


def test_parada_guarda_endereco_km_e_estimativa(ce, felipe):
    p = _pedido(ce, status='ready', metadata={'delivery_quote': {'distance_km': 5.4}})
    parada = enviar_rota(ce, felipe, [[p]]).paradas.get()
    assert str(parada.km) == '5.40' and str(parada.estimativa) == '8.00'  # R$ 8 fixo (dono 22/12)
    assert parada.endereco.startswith('Quadra') and parada.lat == p.delivery_lat


def test_pedido_em_outra_rota(ce, felipe, pronto_ce):
    r = enviar_rota(ce, felipe, [[pronto_ce]])
    with pytest.raises(RotaInvalida, match=f'já está na rota {r.numero}'):
        enviar_rota(ce, felipe, [[pronto_ce]])


def test_pedido_de_outro_dono(ce, felipe, vizinha):
    with pytest.raises(RotaInvalida, match='outra loja'):
        enviar_rota(ce, felipe, [[_pedido(vizinha, status='ready')]])


def test_pedido_entregue_nao_sai(ce, felipe):
    with pytest.raises(RotaInvalida, match='não pode sair'):
        enviar_rota(ce, felipe, [[_pedido(ce, status='delivered')]])


def test_entregador_de_outro_dono(ce, vizinha, pronto_ce):
    alheio = Entregador.objects.create(store=vizinha, nome='Alheio', telefone='63977770000')
    with pytest.raises(RotaInvalida, match='não é desta casa'):
        enviar_rota(ce, alheio, [[pronto_ce]])


def test_rota_vazia(ce, felipe):
    with pytest.raises(RotaInvalida, match='pelo menos uma parada'):
        enviar_rota(ce, felipe, [])


def test_sede_sem_localizacao_envia_aproximado(ce, felipe, pronto_ce):  # Review Focus 2
    ce.latitude = ce.longitude = None
    ce.save()
    r = enviar_rota(ce, felipe, [[pronto_ce]])
    assert r.aproximado and r.polyline == '' and r.paradas.get().eta is None


def test_parada_sem_pino_vai_sem_eta(ce, felipe, pronto_ce):
    sem = _pedido(ce, status='ready', delivery_lat=None, delivery_lng=None)
    r = enviar_rota(ce, felipe, [[pronto_ce], [sem]])
    assert r.paradas.get(ordem=2).eta is None and r.paradas.get(ordem=1).eta is not None


def test_aviso_que_falhou_fica_na_rota(ce, felipe, pronto_ce, monkeypatch, django_capture_on_commit_callbacks):
    monkeypatch.setattr(fluxo, 'enviar_texto_ao_entregador',
                        Mock(side_effect=NaoEnviado('Felipe não mandou mensagem para a loja nas últimas 24 h')))
    with django_capture_on_commit_callbacks(execute=True):
        r = enviar_rota(ce, felipe, [[pronto_ce]])
    r.refresh_from_db()
    assert 'últimas 24 h' in r.aviso_erro


def test_aviso_leva_a_rota_inteira(ce, felipe, pronto_ce, pronto_agriao, sem_whatsapp,
                                   django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        r = enviar_rota(ce, felipe, [[pronto_ce], [pronto_agriao]])
    loja, entregador, texto, _ = sem_whatsapp.call_args.args
    assert (loja, entregador) == (ce, felipe)
    assert texto.startswith('Rota 1 · 2 entregas') and texto_para_entregador(pronto_agriao) in texto
    r.refresh_from_db()
    assert r.aviso_erro == ''


def test_texto_no_singular(ce, felipe, pronto_ce):
    assert texto_da_rota(enviar_rota(ce, felipe, [[pronto_ce]])).splitlines()[0] == 'Rota 1 · 1 entrega'


def test_previa_nao_grava(ce, pronto_ce, pronto_agriao):
    prev = previa_da_rota(ce, [[pronto_agriao], [pronto_ce]])
    assert [p['pedidos'] for p in prev['paradas']] == [[str(pronto_agriao.pk)], [str(pronto_ce.pk)]]
    assert prev['paradas'][0]['eta'] is not None and not Rota.objects.exists()


def test_mover_parada_entre_rotas_enviadas(ce, felipe, guilhermy, pronto_ce):
    a = enviar_rota(ce, felipe, [[pronto_ce]])
    outro = _pedido(ce, status='ready')
    b = enviar_rota(ce, guilhermy, [[outro]])
    editar_rota(b, paradas=[[outro], [pronto_ce]])
    a.refresh_from_db()
    pronto_ce.refresh_from_db()
    assert a.status == 'cancelada' and pronto_ce.entregador == guilhermy
    assert [list(p.pedidos.all()) for p in b.paradas.all()] == [[outro], [pronto_ce]]


def test_tirar_um_de_varios_retraca_a_outra_rota(ce, felipe, guilhermy, pronto_ce, pronto_agriao):
    a = enviar_rota(ce, felipe, [[pronto_ce], [pronto_agriao]])
    b = enviar_rota(ce, guilhermy, [[_pedido(ce, status='ready')]])
    editar_rota(b, paradas=[*[[*p.pedidos.all()] for p in b.paradas.all()], [pronto_ce]])
    a.refresh_from_db()
    assert a.status == 'enviada' and [(p.ordem, list(p.pedidos.all())) for p in a.paradas.all()] == [(1, [pronto_agriao])]


def test_trocar_entregador(ce, felipe, guilhermy, pronto_ce):
    r = enviar_rota(ce, felipe, [[pronto_ce]])
    editar_rota(r, entregador=guilhermy)
    pronto_ce.refresh_from_db()
    assert Rota.objects.get(pk=r.pk).entregador == guilhermy and pronto_ce.entregador == guilhermy


def test_pedido_que_saiu_da_rota_editada_fica_sem_entregador(ce, felipe, pronto_ce, pronto_agriao):
    r = enviar_rota(ce, felipe, [[pronto_ce], [pronto_agriao]])
    editar_rota(r, paradas=[[pronto_agriao]])
    pronto_ce.refresh_from_db()
    assert pronto_ce.entregador is None and [p.pk for p in fila_para_sair(ce, HOJE)[0]] == [pronto_ce.pk]


def test_rota_que_saiu_nao_edita(ce, felipe, pronto_ce):
    r = enviar_rota(ce, felipe, [[pronto_ce]])
    Rota.objects.filter(pk=r.pk).update(status='em_andamento')
    r.refresh_from_db()
    with pytest.raises(RotaInvalida, match='já saiu'):
        editar_rota(r, entregador=felipe)


def test_nao_puxa_pedido_de_rota_na_rua(ce, felipe, guilhermy, pronto_ce):
    a = enviar_rota(ce, felipe, [[pronto_ce]])
    Rota.objects.filter(pk=a.pk).update(status='em_andamento')
    b = enviar_rota(ce, guilhermy, [[_pedido(ce, status='ready')]])
    with pytest.raises(RotaInvalida, match=f'já saiu na rota {a.numero}'):
        editar_rota(b, paradas=[[pronto_ce]])


def test_cancelar_devolve_para_a_fila(ce, felipe, pronto_ce):
    r = enviar_rota(ce, felipe, [[pronto_ce]])
    cancelar_rota(r)
    pronto_ce.refresh_from_db()
    assert Rota.objects.get(pk=r.pk).status == 'cancelada' and pronto_ce.entregador is None
    assert [p.pk for p in fila_para_sair(ce, HOJE)[0]] == [pronto_ce.pk]


def test_cancelar_rota_concluida_nao_pode(ce, felipe, pronto_ce):
    r = enviar_rota(ce, felipe, [[pronto_ce]])
    Rota.objects.filter(pk=r.pk).update(status='concluida')
    r.refresh_from_db()
    with pytest.raises(RotaInvalida, match='já terminou'):
        cancelar_rota(r)


def test_tirar_parada_de_rota_enviada_renumera(ce, felipe, pronto_ce, pronto_agriao):
    r = enviar_rota(ce, felipe, [[pronto_ce], [pronto_agriao]])
    tirar_parada(r.paradas.get(ordem=1))
    pronto_ce.refresh_from_db()
    assert [(p.ordem, list(p.pedidos.all())) for p in r.paradas.all()] == [(1, [pronto_agriao])]
    assert pronto_ce.entregador is None


def test_tirar_a_ultima_parada_cancela(ce, felipe, pronto_ce):
    r = enviar_rota(ce, felipe, [[pronto_ce]])
    tirar_parada(r.paradas.get())
    assert Rota.objects.get(pk=r.pk).status == 'cancelada'
