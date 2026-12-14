from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.utils import timezone

from apps.entregas.models import Parada, Rota
from apps.entregas.services.andamento import (
    ForaDeRota, concluir_se_acabou, iniciar_rota, marcar_entregue, marcar_nao_entregue, registrar_posicao,
)
from apps.entregas.services.fila import fila_para_sair
from apps.entregas.services.fluxo import RotaInvalida, enviar_rota, tirar_parada
from apps.entregas.tests.util import HOJE, _pedido
from apps.stores.models import StoreOrder
from apps.stores.services.order_service import OrderService

pytestmark = pytest.mark.django_db


@pytest.fixture
def rota_enviada_com_um_pedido(ce, felipe):
    pedido = _pedido(ce, status='ready')
    rota = enviar_rota(ce, felipe, [[pedido]])
    return rota, rota.paradas.get(), pedido


@pytest.fixture
def rota_na_rua_com_um_pedido(rota_enviada_com_um_pedido):
    rota, parada, pedido = rota_enviada_com_um_pedido
    iniciar_rota(rota)
    rota.refresh_from_db()
    # Na porta do cliente: é dali que se marca entregue (trava de distância, 14/12).
    registrar_posicao(rota, lat=float(parada.lat), lng=float(parada.lng), precisao_m=8,
                      em=timezone.now() - timedelta(seconds=5))
    rota.refresh_from_db()
    pedido.refresh_from_db()
    return rota, parada, pedido


@pytest.fixture
def rota_na_rua_com_dois_pedidos_na_mesma_parada(ce, felipe):
    a, b = _pedido(ce, status='ready'), _pedido(ce, status='ready')
    rota = enviar_rota(ce, felipe, [[a, b]])
    iniciar_rota(rota)
    a.refresh_from_db()
    b.refresh_from_db()
    return rota, rota.paradas.get(), (a, b)


def test_iniciar_passa_os_pedidos_pelo_caminho_normal(ce, felipe, django_capture_on_commit_callbacks):
    pronto, cozinha = _pedido(ce, status='ready'), _pedido(ce, status='preparing')
    rota = enviar_rota(ce, felipe, [[pronto], [cozinha]])
    with django_capture_on_commit_callbacks(execute=True):
        assert iniciar_rota(rota) == 1
    assert set(StoreOrder.objects.filter(pk__in=[pronto.pk, cozinha.pk]).values_list('status', flat=True)) == {
        'out_for_delivery'}
    rota.refresh_from_db()
    assert rota.status == 'em_andamento' and rota.iniciada_em is not None


def test_iniciar_avisa_o_ifood_da_entrega_propria(ce, felipe, monkeypatch, django_capture_on_commit_callbacks):
    aviso = Mock()
    monkeypatch.setattr('apps.stores.services.pedidos_do_ifood.avisar_status_depois', aviso)
    p = _pedido(ce, status='ready', source='ifood', metadata={'ifood': {'entrega_do_ifood': False, 'numero': '7'}})
    rota = enviar_rota(ce, felipe, [[p]])
    with django_capture_on_commit_callbacks(execute=True):
        iniciar_rota(rota)
    assert aviso.call_args.args[1] == 'out_for_delivery'


def test_iniciar_desloca_o_eta(ce, felipe):
    p = _pedido(ce, status='ready')
    rota = enviar_rota(ce, felipe, [[p]])
    eta_antes = rota.paradas.get().eta
    iniciar_rota(rota, agora=rota.enviada_em + timedelta(minutes=10))
    assert rota.paradas.get().eta == eta_antes + timedelta(minutes=10)


def test_iniciar_duas_vezes(rota_na_rua_com_um_pedido):
    with pytest.raises(RotaInvalida, match='já saiu'):
        iniciar_rota(rota_na_rua_com_um_pedido[0])


def test_entregue_antes_de_iniciar(rota_enviada_com_um_pedido):
    with pytest.raises(RotaInvalida, match='Inicie a rota'):
        marcar_entregue(rota_enviada_com_um_pedido[1])


def test_ultima_entrega_conclui_e_apaga_posicao(rota_na_rua_com_um_pedido):
    rota, parada, pedido = rota_na_rua_com_um_pedido
    assert rota.pos_lat is not None
    marcar_entregue(parada)
    rota.refresh_from_db()
    pedido.refresh_from_db()
    parada.refresh_from_db()
    assert (pedido.status, parada.status, rota.status, rota.pos_lat) == ('delivered', 'entregue', 'concluida', None)


def test_entrega_resolvida_nao_resolve_de_novo(rota_na_rua_com_dois_pedidos_na_mesma_parada, ce, felipe):
    rota, parada, _ = rota_na_rua_com_dois_pedidos_na_mesma_parada
    marcar_entregue(parada)
    with pytest.raises(RotaInvalida, match='já foi resolvida'):
        marcar_nao_entregue(Parada.objects.get(pk=parada.pk), 'Cliente sumiu')


def test_nao_entregue_pede_motivo_e_devolve_a_fila(rota_na_rua_com_um_pedido, ce):
    rota, parada, pedido = rota_na_rua_com_um_pedido
    with pytest.raises(RotaInvalida, match='motivo'):
        marcar_nao_entregue(parada, '  ')
    marcar_nao_entregue(parada, 'Cliente não atende')
    pedido.refresh_from_db()
    rota.refresh_from_db()
    fila, _ = fila_para_sair(ce, HOJE)
    assert pedido.status == 'out_for_delivery' and rota.status == 'concluida'
    assert [(p.pk, p.voltou) for p in fila] == [(pedido.pk, True)]


def test_entregue_a_mao_resolve_a_parada_de_dois_pedidos(rota_na_rua_com_dois_pedidos_na_mesma_parada):
    rota, parada, (a, b) = rota_na_rua_com_dois_pedidos_na_mesma_parada
    OrderService().update_status(a, 'delivered')
    parada.refresh_from_db()
    assert parada.status == 'pendente'
    OrderService().update_status(b, 'delivered')
    parada.refresh_from_db()
    rota.refresh_from_db()
    assert (parada.status, rota.status) == ('entregue', 'concluida')


def test_cancelado_pelo_ifood_sai_da_rota(rota_enviada_com_um_pedido):
    rota, parada, pedido = rota_enviada_com_um_pedido
    OrderService().update_status(pedido, 'cancelled')
    rota.refresh_from_db()
    assert rota.status == 'cancelada' and not Parada.objects.filter(pk=parada.pk).exists()


def test_cancelado_no_meio_renumera_e_conclui_se_o_resto_acabou(ce, felipe):
    a, b = _pedido(ce, status='ready'), _pedido(ce, status='ready')
    rota = enviar_rota(ce, felipe, [[a], [b]])
    iniciar_rota(rota)
    marcar_entregue(rota.paradas.get(ordem=1))
    b.refresh_from_db()
    OrderService().update_status(b, 'cancelled')
    rota.refresh_from_db()
    assert rota.status == 'concluida' and list(rota.paradas.values_list('ordem', flat=True)) == [1]


def test_concluir_com_parada_pendente_nao_conclui(rota_na_rua_com_um_pedido):
    assert concluir_se_acabou(rota_na_rua_com_um_pedido[0]) is False


def test_tirar_parada_na_rua_vira_nao_entregue(rota_na_rua_com_dois_pedidos_na_mesma_parada):
    rota, parada, _ = rota_na_rua_com_dois_pedidos_na_mesma_parada
    tirar_parada(parada)
    parada.refresh_from_db()
    rota.refresh_from_db()
    assert (parada.status, parada.motivo, rota.status) == ('nao_entregue', 'Tirada da rota pelo painel', 'concluida')


def test_posicao_so_na_rua(rota_enviada_com_um_pedido):
    with pytest.raises(ForaDeRota):
        registrar_posicao(rota_enviada_com_um_pedido[0], lat=-10.2, lng=-48.3, precisao_m=5, em=timezone.now())


def test_ponto_mais_velho_e_ignorado(rota_na_rua_com_um_pedido):
    rota = rota_na_rua_com_um_pedido[0]
    t = timezone.now()
    assert registrar_posicao(rota, lat=-10.2, lng=-48.3, precisao_m=5, em=t, agora=t) is True
    assert registrar_posicao(rota, lat=-10.9, lng=-48.9, precisao_m=5, em=t - timedelta(seconds=30), agora=t) is False
    rota.refresh_from_db()
    assert (float(rota.pos_lat), rota.pos_recebida_em) == (-10.2, t)


def test_relogio_adiantado_nao_trava_posicao(rota_na_rua_com_um_pedido):  # Review Focus 5
    rota = rota_na_rua_com_um_pedido[0]
    t = timezone.now()
    registrar_posicao(rota, lat=-10.2, lng=-48.3, precisao_m=5, em=t + timedelta(hours=3), agora=t)
    assert registrar_posicao(rota, lat=-10.21, lng=-48.3, precisao_m=5, em=t + timedelta(seconds=15),
                             agora=t + timedelta(seconds=15)) is True


def test_posicao_depois_de_concluida_e_recusada(rota_na_rua_com_um_pedido):
    rota, parada, _ = rota_na_rua_com_um_pedido
    marcar_entregue(parada)
    rota.refresh_from_db()
    with pytest.raises(ForaDeRota):
        registrar_posicao(rota, lat=-10.2, lng=-48.3, precisao_m=5, em=timezone.now())
