import pytest
from datetime import timedelta

from apps.entregas.services.fila import fila_para_sair, janela_do_pedido
from apps.entregas.tests.util import AMANHA, HOJE, _local, _pedido
from apps.stores.models import StoreOrder

pytestmark = pytest.mark.django_db


def _ids(fila):
    return {p.pk for p in fila}


def test_entram_os_da_casa_prontos_ou_em_preparo(ce, agriao):
    a = _pedido(ce, status='ready')
    b = _pedido(agriao, status='preparing')
    c = _pedido(ce, status='confirmed')
    fila, _ = fila_para_sair(ce, HOJE)
    assert _ids(fila) == {a.pk, b.pk, c.pk}


def test_ficam_fora_retirada_entregue_nao_aceito_e_outro_dono(ce, vizinha):
    _pedido(ce, delivery_method='pickup')
    _pedido(ce, status='delivered')
    _pedido(ce, status='pending')
    _pedido(vizinha, status='ready')
    assert fila_para_sair(ce, HOJE)[0] == []


def test_levados_pelo_app_so_contam(ce):
    _pedido(ce, source='ifood', metadata={'ifood': {'entrega_do_ifood': True}})
    _pedido(ce, source='99food', metadata={'99food': {'delivery_type': 1}})
    _pedido(ce, source='web', external_delivery_provider='uber')
    proprio = _pedido(ce, source='ifood', metadata={'ifood': {'entrega_do_ifood': False}})
    toca = _pedido(ce, source='web', external_delivery_provider='toca')
    fila, app = fila_para_sair(ce, HOJE)
    assert (_ids(fila), app) == ({proprio.pk, toca.pk}, 3)


def test_99_entrega_da_loja_entra(ce):
    p = _pedido(ce, source='99food', external_delivery_provider='99food', metadata={'99food': {'delivery_type': 2}})
    assert _ids(fila_para_sair(ce, HOJE)[0]) == {p.pk}


def test_pedido_em_rota_ativa_sai_da_fila(ce, rota_com_parada):
    p = _pedido(ce, status='ready')
    rota_com_parada(p, status_parada='pendente', status_rota='enviada')
    assert fila_para_sair(ce, HOJE)[0] == []


def test_nao_entregue_volta_marcado(ce, rota_com_parada):
    p = _pedido(ce, status='out_for_delivery')
    rota_com_parada(p, status_parada='nao_entregue', status_rota='em_andamento')
    fila, _ = fila_para_sair(ce, HOJE)
    assert [(x.pk, x.voltou) for x in fila] == [(p.pk, True)]


def test_pendente_de_rota_cancelada_volta(ce, rota_com_parada):
    p = _pedido(ce, status='out_for_delivery')
    rota_com_parada(p, status_parada='pendente', status_rota='cancelada')
    assert fila_para_sair(ce, HOJE)[0][0].voltou is True


def test_pronto_de_rota_cancelada_volta_sem_marca(ce, rota_com_parada):
    p = _pedido(ce, status='ready')
    rota_com_parada(p, status_parada='pendente', status_rota='cancelada')
    assert [(x.pk, x.voltou) for x in fila_para_sair(ce, HOJE)[0]] == [(p.pk, False)]


def test_saiu_a_mao_sem_rota_nao_aparece(ce):
    _pedido(ce, status='out_for_delivery')
    assert fila_para_sair(ce, HOJE)[0] == []


def test_amanha_so_programados(ce):
    prog = _pedido(ce, scheduled_date=AMANHA, scheduled_time='10:00-12:00')
    _pedido(ce)
    assert [p.pk for p in fila_para_sair(ce, AMANHA)[0]] == [prog.pk]


def test_programado_para_amanha_nao_entra_hoje(ce):
    _pedido(ce, scheduled_date=AMANHA, scheduled_time='10:00-12:00')
    assert fila_para_sair(ce, HOJE)[0] == []


def test_ordem_por_horario(ce):
    tarde = _pedido(ce, scheduled_date=HOJE, scheduled_time='15:00-16:00')
    cedo = _pedido(ce, scheduled_date=HOJE, scheduled_time='10:00-10:30')
    assert [p.pk for p in fila_para_sair(ce, HOJE)[0]] == [cedo.pk, tarde.pk]


def test_pedido_das_22h_e_de_hoje(ce):  # Review Focus 1
    p = _pedido(ce)
    StoreOrder.objects.filter(pk=p.pk).update(created_at=_local(HOJE, 22, 30))
    assert [x.pk for x in fila_para_sair(ce, HOJE)[0]] == [p.pk]


def test_pedido_de_ontem_nao_e_de_hoje(ce):
    p = _pedido(ce)
    StoreOrder.objects.filter(pk=p.pk).update(created_at=_local(HOJE, 0, 0) - timedelta(minutes=30))
    assert fila_para_sair(ce, HOJE)[0] == []


def test_janela(ce):
    ini, fim = janela_do_pedido(_pedido(ce, scheduled_date=AMANHA, scheduled_time='10:30 - 11:00'))
    assert (ini, fim) == (_local(AMANHA, 10, 30), _local(AMANHA, 11, 0))


def test_sem_programacao_nao_tem_janela(ce):
    assert janela_do_pedido(_pedido(ce)) is None


def test_horario_estranho_vira_sem_janela(ce):  # Review Focus 4
    assert janela_do_pedido(_pedido(ce, scheduled_date=AMANHA, scheduled_time='depois do almoço')) is None
