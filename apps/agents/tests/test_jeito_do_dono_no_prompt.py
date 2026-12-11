"""O bot escreve como o dono e consulta as respostas dele pelo assunto (11/12).

O estilo vem do estudo do atendimento real (painel + celular) e mora em
`store.metadata['bot_estilo']`. As respostas ensinadas entram pelas mais
parecidas com o que o cliente acabou de escrever — antes eram as 12 de
maior confiança, qualquer que fosse a pergunta.
"""
import pytest
from langchain_core.messages import AIMessage, HumanMessage

from apps.agents.graph.nodes import _build_system_prompt, _load_knowledge_context, ultima_mensagem_do_cliente
from apps.agents.models import Agent, AgentKnowledgeEntry
from apps.stores.tests.factories import make_store

pytestmark = pytest.mark.django_db


@pytest.fixture
def agent():
    return Agent.objects.create(name='Atendente', provider=Agent.AgentProvider.NVIDIA, system_prompt='')


def _state(store, **extra):
    return {'store': store, 'messages': [], 'store_context': 'Itens', 'delivery_info': 'Taxa varia.',
            'customer_context': '', 'knowledge_context': '', **extra}


def _ensinar(agent, store, pergunta, resposta, n=0):
    return AgentKnowledgeEntry.objects.create(
        agent=agent, store=store, topic='custom', example_input=pergunta, example_response=resposta,
        source='manual', is_active=True, confidence=1.0 - n * 0.01)


def test_estilo_do_dono_entra_no_prompt(agent):
    store = make_store()
    store.metadata = {**(store.metadata or {}), 'bot_estilo': 'Mensagens curtas. Abre com "oii". Sem ponto final.'}
    store.save(update_fields=['metadata'])
    prompt = _build_system_prompt(_state(store), agent)
    assert 'SEU JEITO DE ESCREVER' in prompt
    assert 'Abre com "oii"' in prompt


def test_sem_estilo_nao_tem_secao_vazia(agent):
    assert 'SEU JEITO DE ESCREVER' not in _build_system_prompt(_state(make_store()), agent)


def test_nao_se_anuncia_robo_e_nao_mente_se_perguntarem(agent):
    prompt = _build_system_prompt(_state(make_store()), agent)
    assert 'Nunca diga que é humano' in prompt


def test_respostas_ensinadas_vem_pelo_assunto(agent):
    store = make_store()
    for i in range(14):
        _ensinar(agent, store, f'pergunta qualquer {i} sobre sobremesa', f'resposta {i}', n=0)
    _ensinar(agent, store, 'quanto fica a taxa de entrega pro taquaralto?', 'pra lá fica R$ 15', n=50)
    contexto = _load_knowledge_context(agent=agent, store=store, mensagem='qual a taxa de entrega no taquaralto')
    assert contexto.splitlines()[0].endswith('"pra lá fica R$ 15"')


def test_sem_mensagem_continua_como_antes(agent):
    store = make_store()
    _ensinar(agent, store, 'oi', 'oii')
    assert 'oii' in _load_knowledge_context(agent=agent, store=store)


def test_ultima_mensagem_do_cliente():
    estado = {'messages': [HumanMessage('oi'), AIMessage('oii'), HumanMessage('tem frango hoje?')]}
    assert ultima_mensagem_do_cliente(estado) == 'tem frango hoje?'
    assert ultima_mensagem_do_cliente({'messages': []}) == ''
