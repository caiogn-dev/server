"""Achados da revisão final (09/12): cada teste reproduz um problema real antes da correção."""
import threading
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient

from apps.entregas.models import Parada, Rota
from apps.entregas.services import fluxo
from apps.entregas.services.acesso import gerar_codigo_app
from apps.entregas.services.andamento import iniciar_rota, marcar_entregue
from apps.entregas.services.fluxo import (
    RotaInvalida, cancelar_rota, editar_rota, enviar_rota, texto_da_rota, tirar_parada,
)
from apps.entregas.services.recomendacao import recomendar
from apps.entregas.tests.util import HOJE, _pedido
from apps.stores.models import StoreOrder
from apps.stores.services.order_service import OrderService


def _em_paralelo(n, func):
    barreira = threading.Barrier(n)
    resultados = [None] * n

    def rodar(i):
        try:
            barreira.wait()
            resultados[i] = ('ok', func(i))
        except Exception as exc:  # noqa: BLE001 — o teste olha o tipo
            resultados[i] = ('erro', exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=rodar, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return resultados


# 1 — transição de rota com objeto velho na memória / dois toques ao mesmo tempo

@pytest.mark.django_db
def test_iniciar_com_objeto_velho_nao_inicia_de_novo(ce, felipe):
    rota = enviar_rota(ce, felipe, [[_pedido(ce, status='ready')]])
    velha = Rota.objects.get(pk=rota.pk)
    iniciar_rota(rota)
    with pytest.raises(RotaInvalida, match='já saiu'):
        iniciar_rota(velha)


@pytest.mark.django_db
def test_editar_com_objeto_velho_de_rota_que_saiu(ce, felipe, guilhermy):
    rota = enviar_rota(ce, felipe, [[_pedido(ce, status='ready')]])
    velha = Rota.objects.get(pk=rota.pk)
    iniciar_rota(rota)
    with pytest.raises(RotaInvalida, match='já saiu'):
        editar_rota(velha, entregador=guilhermy)


@pytest.mark.django_db
def test_cancelar_com_objeto_velho_de_rota_concluida(ce, felipe):
    rota = enviar_rota(ce, felipe, [[_pedido(ce, status='ready')]])
    velha = Rota.objects.get(pk=rota.pk)
    iniciar_rota(rota)
    marcar_entregue(rota.paradas.get())
    with pytest.raises(RotaInvalida, match='já terminou'):
        cancelar_rota(velha)


@pytest.mark.django_db
def test_entregue_com_parada_velha(ce, felipe):
    rota = enviar_rota(ce, felipe, [[_pedido(ce, status='ready')], [_pedido(ce, status='ready')]])
    iniciar_rota(rota)
    velha = Parada.objects.get(rota=rota, ordem=1)
    marcar_entregue(Parada.objects.get(pk=velha.pk))
    with pytest.raises(RotaInvalida, match='já foi resolvida'):
        marcar_entregue(velha)


@pytest.mark.django_db(transaction=True)
def test_dois_toques_em_iniciar_avisam_o_cliente_uma_vez(ce, felipe):
    pedido = _pedido(ce, status='ready')
    rota = enviar_rota(ce, felipe, [[pedido]])
    original = OrderService.update_status
    chamadas = []

    def devagar(self, order, novo, *a, **k):
        chamadas.append((order.pk, novo))
        time.sleep(0.3)
        return original(self, order, novo, *a, **k)

    with patch.object(OrderService, 'update_status', devagar):
        res = _em_paralelo(2, lambda i: iniciar_rota(Rota.objects.get(pk=rota.pk)))
    assert sorted(r[0] for r in res) == ['erro', 'ok'] and chamadas == [(pedido.pk, 'out_for_delivery')]


# 2 — Google fora da transação (o pedido não fica travado esperando o Google)

@pytest.mark.django_db(transaction=True)
def test_google_nunca_e_chamado_dentro_da_transacao(ce, felipe, guilhermy):
    dentro = []
    original = fluxo.tracar

    def espiao(*a, **k):
        dentro.append(connection.in_atomic_block)
        return original(*a, **k)

    a, b, c = (_pedido(ce, status='ready') for _ in range(3))
    with patch.object(fluxo, 'tracar', espiao):
        r1 = enviar_rota(ce, felipe, [[a], [b]])
        r2 = enviar_rota(ce, guilhermy, [[c]])
        editar_rota(r2, paradas=[[c], [a]])
        tirar_parada(Parada.objects.get(rota=r2, ordem=2))
    assert dentro and not any(dentro)
    assert Rota.objects.get(pk=r1.pk).paradas.count() == 1


# 3 — numeração com envios em paralelo

@pytest.mark.django_db(transaction=True)
def test_tres_envios_ao_mesmo_tempo_numeram_1_2_3(ce, felipe, guilhermy):
    pedidos = [_pedido(ce, status='ready') for _ in range(3)]
    original = Rota.save

    def devagar(self, *a, **k):
        if self._state.adding:
            time.sleep(0.3)
        return original(self, *a, **k)

    with patch.object(Rota, 'save', devagar):
        res = _em_paralelo(3, lambda i: enviar_rota(ce, felipe, [[pedidos[i]]]).numero)
    assert sorted(r[1] for r in res if r[0] == 'ok') == [1, 2, 3], res


# 4 — rota aberta de ontem aparece no painel de hoje

@pytest.mark.django_db
def test_rota_esquecida_de_ontem_aparece_hoje(ce, felipe):
    ontem = timezone.now() - timedelta(days=1)
    rota = enviar_rota(ce, felipe, [[_pedido(ce, status='ready')]], agora=ontem)
    cli = APIClient()
    cli.force_authenticate(ce.owner)
    hoje = cli.get(f'/api/v1/stores/{ce.slug}/entregas/?dia=hoje').data
    assert [r['id'] for r in hoje['rotas']] == [str(rota.pk)]
    amanha = cli.get(f'/api/v1/stores/{ce.slug}/entregas/?dia=amanha').data
    assert amanha['rotas'] == []


# 5 — ETA depois de editar a rota enviada

@pytest.mark.django_db
def test_eta_nao_atrasa_depois_de_editar(ce, felipe):
    t0 = timezone.now() - timedelta(minutes=40)
    a, b = _pedido(ce, status='ready'), _pedido(ce, status='ready')
    rota = enviar_rota(ce, felipe, [[a], [b]], agora=t0)
    ida = rota.paradas.get(ordem=1).eta - t0
    editar_rota(rota, paradas=[[a]])  # agora ≈ t0 + 40 min
    saida = t0 + timedelta(minutes=50)
    iniciar_rota(Rota.objects.get(pk=rota.pk), agora=saida)
    assert rota.paradas.get(ordem=1).eta == saida + ida


# 6 — força bruta no código

@pytest.mark.django_db
def test_trocar_o_x_forwarded_for_nao_burla_o_limite():
    app = APIClient()
    for i in range(10):
        app.post('/api/v1/entregador/entrar/', {'codigo': '000000'}, format='json', HTTP_X_FORWARDED_FOR=f'1.1.1.{i}')
    r = app.post('/api/v1/entregador/entrar/', {'codigo': '000000'}, format='json', HTTP_X_FORWARDED_FOR='9.9.9.9')
    assert r.status_code == 429


@pytest.mark.django_db
def test_muitos_erros_de_ips_diferentes_travam_o_entrar(felipe):
    app = APIClient()
    for i in range(30):
        app.post('/api/v1/entregador/entrar/', {'codigo': '000000'}, format='json', REMOTE_ADDR=f'10.0.{i}.1')
    codigo, _ = gerar_codigo_app(felipe)
    r = app.post('/api/v1/entregador/entrar/', {'codigo': codigo}, format='json', REMOTE_ADDR='10.9.9.9')
    assert r.status_code == 429


# 7 — a mensagem da rota diz a marca e o número do iFood (spec §6.8)

@pytest.mark.django_db
def test_texto_da_rota_tem_a_marca_e_o_numero_do_ifood(ce, agriao, felipe):
    p = _pedido(agriao, status='ready', source='ifood', metadata={'ifood': {'marca': 'Santa Parmê', 'numero': '7657'}})
    texto = texto_da_rota(enviar_rota(ce, felipe, [[p], [_pedido(ce, status='ready')]]))
    assert 'Santa Parmê · iFood #7657' in texto and 'Cê Saladas' in texto


# 8 — pedido cancelado numa rota enviada: rota retraçada e o entregador avisado

@pytest.mark.django_db
def test_cancelado_na_rota_enviada_avisa_o_entregador(ce, felipe, sem_whatsapp, django_capture_on_commit_callbacks):
    a, b = _pedido(ce, status='ready'), _pedido(ce, status='ready')
    rota = enviar_rota(ce, felipe, [[a], [b]])
    sem_whatsapp.reset_mock()
    with django_capture_on_commit_callbacks(execute=True):
        OrderService().update_status(StoreOrder.objects.get(pk=a.pk), 'cancelled')
    texto = sem_whatsapp.call_args.args[2]
    assert texto.startswith('Rota 1 · 1 entrega') and b.order_number in texto and a.order_number not in texto


# 9 — erro no módulo não derruba a página do pedido

@pytest.mark.django_db
def test_erro_na_entrega_nao_derruba_a_pagina_do_pedido(client, ce):
    p = _pedido(ce)
    with patch('apps.entregas.services.cliente.entrega_para_cliente', side_effect=RuntimeError('quebrou')):
        r = client.get(f'/api/v1/stores/orders/by-token/{p.access_token}/')
    assert r.status_code == 200 and r.json()['entrega'] is None


# 10 — a recomendação não fica com ETA velho quando a fila não muda

@pytest.mark.django_db
def test_recomendacao_refaz_o_eta_depois_de_5_minutos(ce, felipe):
    _pedido(ce, status='ready')
    t0 = timezone.now()
    recomendar(ce, HOJE, agora=t0)
    assert recomendar(ce, HOJE, agora=t0 + timedelta(minutes=2))['calculada_em'] == t0.isoformat()
    depois = t0 + timedelta(minutes=6)
    assert recomendar(ce, HOJE, agora=depois)['calculada_em'] == depois.isoformat()
