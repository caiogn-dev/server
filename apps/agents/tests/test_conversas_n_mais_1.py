"""Listas de conversas do agente aninham `messages`: sem prefetch era 1 query por conversa."""
import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from apps.agents.models import Agent, AgentConversation, AgentMessage
from apps.automation.models import CompanyProfile
from apps.stores.models import Store


def _cenario(n_conversas):
    dono = get_user_model().objects.create_user(username=f'dono-cn{n_conversas}', password='x')
    loja = Store.objects.create(name='Loja CN', slug=f'loja-cn{n_conversas}', owner=dono, status='active')
    agente = Agent.objects.create(name='IA CN', provider=Agent.AgentProvider.NVIDIA)
    perfil = CompanyProfile.objects.get(store=loja)
    perfil.use_ai_agent = True
    perfil.default_agent = agente
    perfil.save()
    for i in range(n_conversas):
        conv = AgentConversation.objects.create(agent=agente, phone_number=f'5563990000{i:03d}')
        for j in range(2):
            AgentMessage.objects.create(conversation=conv, role='user', content=f'm{i}-{j}')
    c = APIClient()
    c.force_authenticate(dono)
    return c, agente


def _queries(client, url):
    with CaptureQueriesContext(connection) as ctx:
        r = client.get(url)
    assert r.status_code == 200, r.content
    return len(ctx), r.json()


@pytest.mark.django_db
@pytest.mark.parametrize('rota', ['agente', 'conversas'])
def test_numero_de_queries_nao_cresce_com_conversas(rota):
    def url(agente):
        if rota == 'agente':
            return f'/api/v1/agents/{agente.id}/conversations/'
        return '/api/v1/agents/conversations/'

    c1, ag1 = _cenario(2)
    q_pouco, _ = _queries(c1, url(ag1))
    c2, ag2 = _cenario(8)
    q_muito, dados = _queries(c2, url(ag2))
    assert q_muito == q_pouco
    lista = dados['results'] if isinstance(dados, dict) else dados
    assert len(lista) == 8 and all(len(x['messages']) == 2 for x in lista)
