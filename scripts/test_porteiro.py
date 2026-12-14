"""O porteiro decide sozinho: mergeia, fecha ou espera. Nada fica parado no dono.

Roda com `cd scripts && python3 -m pytest test_porteiro.py -q --noconftest -c /dev/null --rootdir .`
(só biblioteca padrão; dentro do container a suíte inteira também o coleta).
"""
import pytest

import porteiro as p

SERVER = p.REPOS['server']
DASH = p.REPOS['dash']


# --- o que falhou em cada ferramenta ---------------------------------------

def test_pytest_lista_falhas_e_erros_sem_a_mensagem():
    saida = (
        'apps/x/tests/test_a.py ....F\n'
        'FAILED apps/x/tests/test_a.py::T::test_um - AssertionError: 5 != 4\n'
        'ERROR apps/y/tests/test_b.py::test_dois - django.db.Error\n'
        'FAILED apps/z/tests/test_c.py::test_param[a-b]\n'
        '1 failed, 10 passed in 3.2s\n'
    )
    assert p.falhas_pytest(saida) == {
        'apps/x/tests/test_a.py::T::test_um',
        'apps/y/tests/test_b.py::test_dois',
        'apps/z/tests/test_c.py::test_param[a-b]',
    }


def test_jest_lista_arquivos_que_falharam():
    saida = 'PASS src/a.test.ts\nFAIL src/styles/__tests__/superficie.test.ts\nFAIL src/b.test.tsx\nTests: 2 failed'
    assert p.falhas_jest(saida) == {'src/styles/__tests__/superficie.test.ts', 'src/b.test.tsx'}


def test_tsc_ignora_linha_e_coluna_para_comparar_com_o_trunk():
    pr = "src/a.ts(10,5): error TS2322: Type 'x' is not assignable.\n"
    trunk = "src/a.ts(12,5): error TS2322: Type 'x' is not assignable.\n"
    assert p.erros_tsc(pr) == p.erros_tsc(trunk) == {"src/a.ts: TS2322: Type 'x' is not assignable."}


def test_so_conta_o_que_passa_no_trunk_e_falha_de_novo_no_pr():
    no_pr = {'velho', 'instavel', 'quebrado'}
    no_trunk = {'velho'}
    de_novo_no_pr = {'quebrado'}
    assert p.novas_falhas(no_pr, no_trunk, de_novo_no_pr) == ['quebrado']


# --- áreas do PR -------------------------------------------------------------

def test_infra_e_migracao_separadas_de_dinheiro():
    infra, dinheiro = p.areas(SERVER, [
        'apps/stores/migrations/0117_x.py',
        'requirements.txt',
        'apps/stores/services/checkout.py',
        'apps/stores/tests/test_checkout.py',
        'apps/core/utils.py',
    ])
    assert infra == ['apps/stores/migrations/0117_x.py', 'requirements.txt']
    assert dinheiro == ['apps/stores/services/checkout.py']


def test_dash_package_json_e_infra():
    infra, dinheiro = p.areas(DASH, ['package.json', 'src/pages/orders/NotaFiscalPedido.tsx'])
    assert infra == ['package.json']
    assert dinheiro == ['src/pages/orders/NotaFiscalPedido.tsx']


def test_arquivo_em_obra_no_pc_inclui_novo_e_renomeado():
    status = ' M apps/a.py\n?? apps/novo.py\nR  apps/velho.py -> apps/renomeado.py\n'
    assert p.em_obra(status, ['apps/a.py', 'apps/b.py', 'apps/novo.py', 'apps/renomeado.py']) == [
        'apps/a.py', 'apps/novo.py', 'apps/renomeado.py',
    ]


# --- decisão: nunca "aguarda o dono" ----------------------------------------

def test_conflito_fecha_para_o_loop_refazer():
    acao, motivo = p.barreira(merge_ok=False, infra=[], ocupados=[], idade_dias=1)
    assert acao == 'FECHAR' and 'conflito' in motivo


def test_infra_fecha():
    acao, _ = p.barreira(merge_ok=True, infra=['requirements.txt'], ocupados=[], idade_dias=1)
    assert acao == 'FECHAR'


def test_arquivo_em_obra_espera_e_fecha_depois_do_prazo():
    assert p.barreira(merge_ok=True, infra=[], ocupados=['a.py'], idade_dias=2)[0] == 'ESPERAR'
    assert p.barreira(merge_ok=True, infra=[], ocupados=['a.py'], idade_dias=p.PRAZO_OBRA)[0] == 'FECHAR'


def test_sem_barreira_segue_para_teste_e_revisor():
    assert p.barreira(merge_ok=True, infra=[], ocupados=[], idade_dias=30) is None


def test_falha_nova_fecha_mesmo_com_revisor_aprovando():
    acao, motivo = p.decidir(novas=['apps/x::t'], decisao='MERGEAR')
    assert acao == 'FECHAR' and 'apps/x::t' in motivo


@pytest.mark.parametrize('decisao,esperado', [
    ('MERGEAR', 'MERGEAR'),
    ('FECHAR', 'FECHAR'),
    ('DONO', 'FECHAR'),   # revisor antigo pedindo o dono: o porteiro decide e fecha
    ('ERRO', 'ERRO'),     # revisor caiu: não mexe no PR, tenta amanhã
])
def test_veredito_do_revisor(decisao, esperado):
    assert p.decidir(novas=[], decisao=decisao)[0] == esperado


def test_nenhuma_saida_manda_para_o_dono():
    acoes = {p.decidir(novas=n, decisao=d)[0] for n in ([], ['x']) for d in ('MERGEAR', 'FECHAR', 'DONO', 'ERRO')}
    acoes |= {
        p.barreira(merge_ok=m, infra=i, ocupados=o, idade_dias=d)[0]
        for m in (True, False) for i in ([], ['x']) for o in ([], ['y']) for d in (0, 99)
        if p.barreira(merge_ok=m, infra=i, ocupados=o, idade_dias=d)
    }
    assert 'DONO' not in acoes
