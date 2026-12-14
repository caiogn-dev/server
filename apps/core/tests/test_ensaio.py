"""Modo ensaio: o painel testa o robô sem mandar WhatsApp, sem cobrar e sem gravar.

A tela de teste antiga (apagada em 26/10) chamava o mesmo caminho do WhatsApp:
no fluxo do Pix criava pedido e cobrança de verdade e mandava mensagem para o
número digitado. Estes testes garantem que nada disso sai do ensaio.
"""
import threading
from unittest import mock

import requests
from celery import shared_task
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase

from apps.core.ensaio import EnsaioBloqueado, ensaio

User = get_user_model()
RODOU = []


@shared_task(name='tests.ensaio.tarefa_que_marca')
def tarefa_que_marca():
    RODOU.append(1)


def _resposta_ok(*args, **kwargs):
    r = requests.Response()
    r.status_code = 200
    r._content = b'{}'
    return r


class EnsaioTest(TransactionTestCase):
    def setUp(self):
        RODOU.clear()
        patcher = mock.patch('requests.adapters.HTTPAdapter.send', side_effect=_resposta_ok)
        self.rede = patcher.start()
        self.addCleanup(patcher.stop)

    def test_desfaz_o_que_gravou(self):
        with ensaio():
            User.objects.create_user(username='so-no-ensaio', password='x')
            self.assertTrue(User.objects.filter(username='so-no-ensaio').exists())
        self.assertFalse(User.objects.filter(username='so-no-ensaio').exists())

    def test_whatsapp_fica_guardado_e_nao_sai(self):
        corpo = {'to': '5563999990000', 'type': 'text', 'text': {'body': 'Oii!'}}
        with ensaio() as registro:
            r = requests.post('https://graph.facebook.com/v21.0/123/messages', json=corpo, timeout=5)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['messages'][0]['id'], 'wamid.ENSAIO')
        self.assertEqual(registro['enviados'], [corpo])
        self.rede.assert_not_called()

    def test_pagamento_e_qualquer_outro_endereco_sao_recusados(self):
        with ensaio() as registro:
            with self.assertRaises(EnsaioBloqueado):
                requests.post('https://api.mercadopago.com/v1/payments', json={}, timeout=5)
        self.assertEqual(registro['bloqueados'], ['POST api.mercadopago.com'])
        self.rede.assert_not_called()

    def test_modelo_de_linguagem_e_mapa_passam(self):
        with ensaio():
            requests.post('https://integrate.api.nvidia.com/v1/chat/completions', json={}, timeout=5)
            requests.get('https://maps.googleapis.com/maps/api/geocode/json', timeout=5)
        self.assertEqual(self.rede.call_count, 2)

    def test_celery_nao_enfileira(self):
        with ensaio() as registro:
            resultado = tarefa_que_marca.delay()
        self.assertEqual(RODOU, [])
        self.assertEqual(registro['tarefas'], ['tests.ensaio.tarefa_que_marca'])
        self.assertEqual(resultado.id, 'ensaio')

    def test_fora_do_ensaio_tudo_normal(self):
        with ensaio():
            pass
        requests.post('https://graph.facebook.com/v21.0/123/messages', json={}, timeout=5)
        tarefa_que_marca.delay()
        self.assertEqual(self.rede.call_count, 1)
        self.assertEqual(RODOU, [1])

    def test_outra_requisicao_do_mesmo_processo_nao_e_afetada(self):
        """O ensaio vale para quem abriu: o atendimento real continua mandando."""
        def cliente_real():
            requests.post('https://graph.facebook.com/v21.0/123/messages', json={}, timeout=5)

        with ensaio() as registro:
            t = threading.Thread(target=cliente_real)
            t.start()
            t.join()
        self.assertEqual(self.rede.call_count, 1)
        self.assertEqual(registro['enviados'], [])
