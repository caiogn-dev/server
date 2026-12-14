"""Mensagens automáticas no jeito do dono (11/12).

Dono: "a formatação 'oi cliente', <br> <br> está ruim, feia... quero
humanizar". Sem nome saía "Olá cliente,"; cada aviso tinha título em negrito
e linhas em branco. Agora: "Oii Ana!" (ou só "Oii!"), curto, negrito só no
valor, e a migração troca o padrão antigo sem tocar no texto editado.
"""
import importlib
import re
from decimal import Decimal

import pytest
from django.apps import apps as django_apps
from django.contrib.auth import get_user_model

from apps.automation.textos_de_aviso import TEXTOS_PADRAO, oi, renderizar_aviso, variaveis_do_pedido
from apps.automation.variaveis import preencher


@pytest.mark.parametrize('nome,esperado', [
    ('', 'Oii'), ('  ', 'Oii'), ('Cliente', 'Oii'), ('ana paula', 'Oii Ana'), ('MARIA', 'Oii Maria'), ('63999', 'Oii'),
])
def test_oi(nome, esperado):
    assert oi(nome) == esperado


@pytest.mark.parametrize('evento', sorted(TEXTOS_PADRAO))
def test_texto_padrao_curto_e_sem_cara_de_robo(evento):
    texto = TEXTOS_PADRAO[evento]
    assert '\n\n' not in texto, 'linha em branco no meio'
    assert 'Olá' not in texto and 'cliente' not in texto.lower()
    assert '#{order_number}' not in texto
    # negrito só no valor
    for negrito in re.findall(r'\*([^*]+)\*', texto):
        assert negrito.startswith('R$') or negrito == 'Ver catálogo', negrito
    assert texto.count('\n') <= 2


def test_sem_nome_nao_vira_ola_cliente():
    assert preencher('{oi}! Qual seria o pedido hoje?', {}) == 'Oii! Qual seria o pedido hoje?'
    assert preencher('{oi}! Qual seria o pedido hoje?', {'customer_name': 'ana souza'}) == 'Oii Ana! Qual seria o pedido hoje?'


@pytest.mark.django_db
def test_aviso_de_pedido_sem_nome():
    from apps.stores.models import Store, StoreOrder
    dono = get_user_model().objects.create_user(username='dono-aviso', password='x')
    loja = Store.objects.create(billing_exempt=True, name='Cê', slug='ce-aviso', owner=dono)
    pedido = StoreOrder.objects.create(store=loja, customer_name='', customer_phone='63999990000',
                                       subtotal=Decimal('29.68'), total=Decimal('29.68'), prep_minutes=40)
    texto = renderizar_aviso(TEXTOS_PADRAO['order_confirmed'], variaveis_do_pedido(pedido))
    assert texto == 'Oii! Recebemos seu pedido 🫶\nTotal: *R$ 29,68*\nFica pronto em uns 40 min'


@pytest.mark.django_db
def test_migracao_troca_o_padrao_antigo_e_preserva_o_editado():
    from apps.automation.models import AutoMessage, CompanyProfile
    from apps.stores.models import Store
    migracao = importlib.import_module('apps.automation.migrations.0019_mensagens_no_jeito_do_dono')
    dono = get_user_model().objects.create_user(username='dono-mig', password='x')
    loja = Store.objects.create(billing_exempt=True, name='Cê Saladas', slug='ce-mig', owner=dono)
    perfil = CompanyProfile.objects.get(store=loja)
    AutoMessage.objects.filter(company=perfil).delete()
    padrao = AutoMessage.objects.create(company=perfil, event_type='order_confirmed', name='a',
                                        message_text=migracao.ANTIGOS['order_confirmed'])
    boas_vindas = AutoMessage.objects.create(
        company=perfil, event_type='welcome', name='b',
        message_text="Olá {customer_name}! 👋\n\nBem-vindo(a) à *Cê Saladas*!\nComo posso ajudar você hoje?",
    )
    editada = AutoMessage.objects.create(company=perfil, event_type='order_ready', name='c',
                                         message_text='Pronto! Pode vir 😋')

    migracao.trocar(django_apps, None)

    for msg in (padrao, boas_vindas, editada):
        msg.refresh_from_db()
    assert padrao.message_text == TEXTOS_PADRAO['order_confirmed']
    assert boas_vindas.message_text == TEXTOS_PADRAO['welcome']
    assert editada.message_text == 'Pronto! Pode vir 😋'


def test_migracao_congelou_o_texto_de_hoje():
    """Os textos da migração são cópia: se TEXTOS_PADRAO mudar, ela não muda junto."""
    migracao = importlib.import_module('apps.automation.migrations.0019_mensagens_no_jeito_do_dono')
    for evento, texto in migracao.NOVOS.items():
        assert texto == TEXTOS_PADRAO[evento], evento
