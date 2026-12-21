"""A landing mostra a taxa do Cardapidex lendo GET /public/plans/.

21/12: a landing e as páginas /para/ prometiam "0% de comissão", mas
PLATFORM_APPLICATION_FEE_PERCENT=2 em produção — 2% do pagamento online
(Pix e cartão pelo Mercado Pago) vai para a plataforma. O número precisa sair
da MESMA configuração que cobra, para a página nunca mais divergir do caixa.
"""
from decimal import Decimal

import pytest
from django.test import override_settings
from rest_framework.test import APIClient

URL = '/api/v1/public/plans/'


@pytest.mark.django_db
@override_settings(PLATFORM_APPLICATION_FEE_PERCENT=Decimal('2'))
def test_planos_informam_a_taxa_do_pagamento_online():
    resposta = APIClient().get(URL)
    assert resposta.status_code == 200
    assert resposta.json()['comissao_pagamento_online'] == 2


@pytest.mark.django_db
@override_settings(PLATFORM_APPLICATION_FEE_PERCENT=Decimal('1.5'))
def test_taxa_quebrada_vem_como_numero_e_nao_texto():
    assert APIClient().get(URL).json()['comissao_pagamento_online'] == 1.5


@pytest.mark.django_db
@override_settings(PLATFORM_APPLICATION_FEE_PERCENT=Decimal('0'))
def test_sem_taxa_configurada_informa_zero():
    assert APIClient().get(URL).json()['comissao_pagamento_online'] == 0
