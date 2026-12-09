import pytest

from apps.entregas.services.grupo import (
    entregadores_do_grupo, loja_base, lojas_do_grupo, registros_do_entregador,
)
from apps.stores.models import Entregador

pytestmark = pytest.mark.django_db


def test_grupo_nao_mistura_dono(ce, agriao, vizinha):
    assert {s.slug for s in lojas_do_grupo(agriao)} == {ce.slug, agriao.slug}


def test_loja_sem_grupo_e_grupo_de_uma(ce):
    ce.metadata = {}
    ce.save()
    assert lojas_do_grupo(ce) == [ce]


def test_loja_base_configurada(ce, agriao):
    assert loja_base(agriao) == ce


def test_loja_base_de_outro_dono_e_ignorada(agriao, vizinha):
    agriao.metadata['entregas'] = {'loja_base': vizinha.slug}
    agriao.save()
    assert loja_base(agriao) == agriao


def test_sem_configuracao_a_base_e_a_propria(ce):
    assert loja_base(ce) == ce


def test_entregador_em_duas_lojas_aparece_uma_vez_pela_base(ce, agriao):
    g_ce = Entregador.objects.create(store=ce, nome='Guilhermy', telefone='63999990000')
    Entregador.objects.create(store=agriao, nome='Guilhermy', telefone='(63) 99999-0000')
    assert entregadores_do_grupo(ce) == [g_ce]


def test_inativo_e_de_outro_dono_ficam_fora(ce, vizinha):
    Entregador.objects.create(store=ce, nome='Antigo', telefone='63911110000', is_active=False)
    Entregador.objects.create(store=vizinha, nome='Alheio', telefone='63922220000')
    assert entregadores_do_grupo(ce) == []


def test_sem_telefone_nao_deduplica(ce, agriao):
    a = Entregador.objects.create(store=ce, nome='Ana', telefone='')
    b = Entregador.objects.create(store=agriao, nome='Bia', telefone='')
    assert entregadores_do_grupo(ce) == [a, b]


def test_registros_do_mesmo_telefone(ce, agriao):
    a = Entregador.objects.create(store=ce, nome='G', telefone='63999990000')
    b = Entregador.objects.create(store=agriao, nome='G', telefone='63999990000')
    assert set(registros_do_entregador(a)) == {a, b}
