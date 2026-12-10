"""Entrar no app pelo WhatsApp do entregador (10/12).

O dono pediu: o entregador entra sozinho, sem esperar a loja gerar código.
Reusa o OTP do login do cliente (WhatsAppAuthService, template
codigo_verificacao, número oficial do Cardapidex). Só número cadastrado como
entregador ativo recebe código.
"""
import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from apps.core.auth.whatsapp_auth import WhatsAppAuthError, WhatsAppAuthService
from apps.entregas.services.acesso import entregador_do_token
from apps.stores.models import Entregador

pytestmark = pytest.mark.django_db

APP = '/api/v1/entregador/whatsapp/'


@pytest.fixture
def enviados(monkeypatch):
    """Não chama a Meta: guarda o código que iria pelo WhatsApp."""
    caixa = []

    def enviar(cls, phone_number, whatsapp_account_id, user_name=None, store_name=None):
        telefone = cls._normalize_phone(phone_number)
        codigo = '123456'
        cache.set(cls._get_cache_key(telefone), {
            'code_hash': cls._hash_code(codigo), 'attempts': 0, 'phone': telefone,
            'created_at': __import__('django.utils.timezone', fromlist=['now']).now().isoformat(),
            'whatsapp_account_id': whatsapp_account_id,
        }, timeout=900)
        caixa.append({'telefone': telefone, 'loja': store_name})
        return {'success': True}

    monkeypatch.setattr(WhatsAppAuthService, 'send_auth_code', classmethod(enviar))
    monkeypatch.setattr('apps.entregas.services.pelo_whatsapp._conta_do_codigo', lambda: 'conta-oficial')
    return caixa


@pytest.fixture
def app():
    return APIClient()


def test_numero_cadastrado_recebe_o_codigo_e_entra(app, enviados, ce, felipe):
    r = app.post(APP + 'enviar/', {'telefone': '(63) 98888-0000'}, format='json')
    assert r.status_code == 200, r.data
    assert enviados == [{'telefone': '5563988880000', 'loja': ce.name}]
    r = app.post(APP + 'entrar/', {'telefone': '63 98888-0000', 'codigo': '123456'}, format='json')
    assert r.status_code == 200, r.data
    assert r.data['entregador']['nome'] == 'Felipe' and r.data['loja']['nome'] == ce.name
    assert entregador_do_token(r.data['token']) == felipe


def test_numero_fora_do_cadastro_nao_recebe(app, enviados, felipe):
    r = app.post(APP + 'enviar/', {'telefone': '63 97777-1234'}, format='json')
    assert r.status_code == 404
    assert 'cadastrado' in r.data['detail']
    assert enviados == []


def test_entregador_desligado_nao_recebe(app, enviados, felipe):
    Entregador.objects.filter(pk=felipe.pk).update(is_active=False)
    assert app.post(APP + 'enviar/', {'telefone': '63988880000'}, format='json').status_code == 404
    assert enviados == []


def test_cadastro_sem_o_nove_acha_o_mesmo_entregador(app, enviados, ce):
    sem_nove = Entregador.objects.create(store=ce, nome='Antigo', telefone='6388880000')
    assert app.post(APP + 'enviar/', {'telefone': '63 98888-0000'}, format='json').status_code == 200
    r = app.post(APP + 'entrar/', {'telefone': '63 98888-0000', 'codigo': '123456'}, format='json')
    assert entregador_do_token(r.data['token']) == sem_nove


def test_codigo_errado_nao_entra(app, enviados, felipe):
    app.post(APP + 'enviar/', {'telefone': '63988880000'}, format='json')
    r = app.post(APP + 'entrar/', {'telefone': '63988880000', 'codigo': '000000'}, format='json')
    assert r.status_code == 400 and 'incorreto' in r.data['detail']


def test_entrar_de_novo_pelo_whatsapp_derruba_o_celular_antigo(app, enviados, felipe):
    app.post(APP + 'enviar/', {'telefone': '63988880000'}, format='json')
    antigo = app.post(APP + 'entrar/', {'telefone': '63988880000', 'codigo': '123456'}, format='json').data['token']
    cache.clear()
    app.post(APP + 'enviar/', {'telefone': '63988880000'}, format='json')
    novo = app.post(APP + 'entrar/', {'telefone': '63988880000', 'codigo': '123456'}, format='json').data['token']
    assert entregador_do_token(antigo) is None and entregador_do_token(novo) == felipe


def test_pedir_de_novo_antes_de_60s_espera(app, enviados, felipe):
    assert app.post(APP + 'enviar/', {'telefone': '63988880000'}, format='json').status_code == 200
    r = app.post(APP + 'enviar/', {'telefone': '63988880000'}, format='json')
    assert r.status_code == 429 and r.data['retry_after'] > 0
    assert len(enviados) == 1


def test_whatsapp_fora_do_ar_avisa_sem_500(app, monkeypatch, felipe):
    def quebra(cls, *a, **k):
        raise WhatsAppAuthError('meta caiu')
    monkeypatch.setattr(WhatsAppAuthService, 'send_auth_code', classmethod(quebra))
    monkeypatch.setattr('apps.entregas.services.pelo_whatsapp._conta_do_codigo', lambda: 'conta-oficial')
    r = app.post(APP + 'enviar/', {'telefone': '63988880000'}, format='json')
    assert r.status_code == 503 and 'código da loja' in r.data['detail']
