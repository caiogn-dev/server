"""Configuração da roleta de descontos por loja (11/12).

Vive em `store.metadata['roleta']`, nasce desligada e a vitrine nunca recebe
os pesos: quem decide o prêmio é o servidor.
"""
import pytest
from django.contrib.auth import get_user_model
from rest_framework.exceptions import ValidationError

from apps.stores.models import Store
from apps.stores.services.roleta_config import (
    SUGESTOES, aplicar_sugestoes, config_da_roleta, roleta_para_vitrine, salvar_config,
)


@pytest.fixture
def loja(db):
    dono = get_user_model().objects.create_user(username='dono_roleta_cfg', password='x')
    return Store.objects.create(owner=dono, name='Loja Roleta', slug='loja-roleta-cfg', status='active',
                                metadata={'frete_gratis': {'ativo': True}})


def _premio(**extra):
    p = {'tipo': 'percentual', 'valor': 10, 'texto_fatia': '10% OFF', 'pedido_minimo': 40,
         'desconto_maximo': None, 'peso': 15, 'ativo': True}
    p.update(extra)
    return p


def test_padrao_nasce_desligado(loja):
    cfg = config_da_roleta(loja)
    assert cfg['ativo'] is False
    assert cfg['abrir_depois_min'] == 2
    assert cfg['cupom_dias'] == 1
    assert cfg['girar_de_novo_dias'] == 7
    assert cfg['publico'] == 'todos'
    assert cfg['titulo'] == 'Gire e ganhe um desconto'
    assert cfg['texto'] == 'Todo giro pode valer um prêmio. Boa sorte!'
    assert cfg['premios'] == []


def test_salvar_gera_id_e_preserva_outras_chaves(loja):
    cfg = salvar_config(loja, {'ativo': True, 'premios': [_premio()]})
    assert cfg['ativo'] is True
    assert cfg['premios'][0]['id']
    loja.refresh_from_db()
    assert loja.metadata['frete_gratis'] == {'ativo': True}
    assert loja.metadata['roleta']['premios'][0]['id'] == cfg['premios'][0]['id']


def test_salvar_mantem_id_existente(loja):
    cfg = salvar_config(loja, {'premios': [_premio(id='abc')]})
    assert cfg['premios'][0]['id'] == 'abc'


def test_vitrine_nao_expoe_peso(loja):
    salvar_config(loja, {'ativo': True, 'premios': [_premio(id='p1'), _premio(id='p2', tipo='nada', valor=0,
                                                                                texto_fatia='Quase!')]})
    v = roleta_para_vitrine(loja)
    assert v['fatias'] == [{'id': 'p1', 'texto': '10% OFF'}, {'id': 'p2', 'texto': 'Quase!'}]
    assert set(v) == {'titulo', 'texto', 'abrir_depois_min', 'publico', 'girar_de_novo_dias',
                      'cupom_dias', 'fatias'}


def test_vitrine_none_quando_desligada_ou_sem_premio_ativo(loja):
    assert roleta_para_vitrine(loja) is None
    salvar_config(loja, {'ativo': True, 'premios': [_premio(ativo=False)]})
    assert roleta_para_vitrine(loja) is None
    salvar_config(loja, {'ativo': False, 'premios': [_premio()]})
    assert roleta_para_vitrine(loja) is None


def test_vitrine_esconde_premio_inativo(loja):
    salvar_config(loja, {'ativo': True, 'premios': [_premio(id='p1'), _premio(id='p2', ativo=False)]})
    assert [f['id'] for f in roleta_para_vitrine(loja)['fatias']] == ['p1']


def test_texto_da_fatia_ate_16(loja):
    with pytest.raises(ValidationError):
        salvar_config(loja, {'premios': [_premio(texto_fatia='x' * 17)]})
    salvar_config(loja, {'premios': [_premio(texto_fatia='x' * 16)]})


@pytest.mark.parametrize('premio', [
    _premio(peso=0), _premio(peso=-1), _premio(valor=101), _premio(valor=0),
    _premio(tipo='valor', valor=0), _premio(tipo='bonus'), _premio(texto_fatia=''),
])
def test_premio_invalido(loja, premio):
    with pytest.raises(ValidationError):
        salvar_config(loja, {'premios': [premio]})


def test_frete_e_nada_aceitam_valor_zero(loja):
    cfg = salvar_config(loja, {'premios': [_premio(tipo='frete', valor=0, texto_fatia='Frete grátis'),
                                           _premio(tipo='nada', valor=0, texto_fatia='Quase!')]})
    assert len(cfg['premios']) == 2


@pytest.mark.parametrize('dados', [
    {'publico': 'vip'}, {'girar_de_novo_dias': 3}, {'cupom_dias': 0}, {'cupom_dias': 31},
    {'abrir_depois_min': -1}, {'abrir_depois_min': 61},
])
def test_campos_fora_da_faixa(loja, dados):
    with pytest.raises(ValidationError):
        salvar_config(loja, dados)


def test_campo_desconhecido_e_ignorado(loja):
    cfg = salvar_config(loja, {'qualquer': 1, 'titulo': 'Gira aí'})
    assert 'qualquer' not in cfg and cfg['titulo'] == 'Gira aí'


def test_sugestoes_so_entram_com_lista_vazia(loja):
    cfg = aplicar_sugestoes(loja)
    assert len(cfg['premios']) == 6
    assert [p['peso'] for p in cfg['premios']] == [30, 15, 20, 15, 15, 5]
    assert all(p['id'] for p in cfg['premios'])
    salvar_config(loja, {'premios': [_premio()]})
    assert len(aplicar_sugestoes(loja)['premios']) == 1


def test_sugestoes_do_prefiro():
    textos = [(p['tipo'], p['valor'], p['texto_fatia'], p['pedido_minimo'], p['desconto_maximo'], p['peso'])
              for p in SUGESTOES]
    assert textos == [
        ('percentual', 5, '5% OFF', None, None, 30),
        ('frete', 0, 'Frete grátis', 40, None, 15),
        ('valor', 5, 'R$ 5 OFF', 40, None, 20),
        ('percentual', 10, '10% OFF', 40, None, 15),
        ('nada', 0, 'Quase!', None, None, 15),
        ('percentual', 15, '15% OFF', 60, 20, 5),
    ]
