"""O comando que ensina o jeito do dono é idempotente e não atropela edição (11/12)."""
from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command

from apps.agents.jeito_do_dono import ENSINADAS_POR_LOJA, ESTILO
from apps.agents.models import Agent, AgentKnowledgeEntry
from apps.stores.models import Store


@pytest.fixture
def loja(db):
    dono = get_user_model().objects.create_user(username='dono-ensina', password='x')
    return Store.objects.create(billing_exempt=True, name='Cê Saladas', slug='ce-saladas', owner=dono)


@pytest.fixture
def agente(db):
    return Agent.objects.create(name='Atendente Cê', provider=Agent.AgentProvider.NVIDIA, system_prompt='')


def _rodar(*extra):
    saida = StringIO()
    call_command('ensinar_jeito_do_dono', '--loja', 'ce-saladas', *extra, stdout=saida)
    return saida.getvalue()


def test_grava_estilo_e_ensinadas_uma_vez_so(loja, agente):
    with patch('apps.automation.services.context_service.AutomationContextService.get_default_agent', return_value=agente):
        _rodar()
        _rodar()
    loja.refresh_from_db()
    assert loja.metadata['bot_estilo'] == ESTILO
    entradas = AgentKnowledgeEntry.objects.filter(agent=agente, store=loja)
    assert entradas.count() == len(ENSINADAS_POR_LOJA['ce-saladas'])
    assert set(entradas.values_list('source', flat=True)) == {'manual'}


def test_nao_troca_estilo_editado_nem_reativa_o_que_o_dono_desligou(loja, agente):
    loja.metadata = {'bot_estilo': 'meu jeito editado'}
    loja.save(update_fields=['metadata'])
    with patch('apps.automation.services.context_service.AutomationContextService.get_default_agent', return_value=agente):
        _rodar()
        AgentKnowledgeEntry.objects.filter(agent=agente).update(is_active=False)
        _rodar()
    loja.refresh_from_db()
    assert loja.metadata['bot_estilo'] == 'meu jeito editado'
    assert not AgentKnowledgeEntry.objects.filter(agent=agente, is_active=True).exists()


def test_dry_run_nao_grava(loja, agente):
    with patch('apps.automation.services.context_service.AutomationContextService.get_default_agent', return_value=agente):
        assert 'DRY-RUN' in _rodar('--dry-run')
    loja.refresh_from_db()
    assert not (loja.metadata or {}).get('bot_estilo')
    assert not AgentKnowledgeEntry.objects.exists()


def test_ensinadas_sem_dado_de_cliente():
    """Nada de telefone, e-mail ou CPF no que vai para o git."""
    import re
    for lista in ENSINADAS_POR_LOJA.values():
        for _t, cliente, resposta, nota in lista:
            texto = ' '.join([cliente, resposta, nota])
            assert not re.search(r'\d{8,}|@\w+\.|\d{3}\.\d{3}\.\d{3}', texto), texto
