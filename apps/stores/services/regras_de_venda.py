"""
Regras de venda do produto: quando vende, como sai e quanto por pedido.

Tirado do admin do Prefiro, onde o lojista marca "almoço só das 11h às 15h",
"feijoada só sábado", "bolo inteiro só retirada" e "mínimo 10 salgados".
Sem isto o dono desativava o item à mão todo dia e esquecia de reativar.

Formato em `StoreProduct.regras_de_venda` (tudo opcional; {} = sem regra):
    {
        'dias': [0, 1, 2, 3, 4],      # weekday() do Python; vazio = todo dia
        'de': '11:00', 'ate': '15:00',  # janela do dia; os dois ou nenhum
        'so_retirada': True,
        'so_hoje': True,               # só pedido para hoje (sobra do dia em promoção)
        'minimo': 10, 'maximo': 50,    # unidades do item por pedido
        'ate_dia': '2026-12-24',       # último dia no cardápio (inclusive); depois some sozinho
        'aviso': 'Só até domingo!',    # selo do produto na vitrine (até 80)
    }

A vitrine recebe as regras e desenha o aviso (o catálogo dela é cacheado, não
pode esconder por horário). Quem DECIDE é o servidor: `disponiveis()` para o
bot, `erros_do_carrinho()` para o checkout.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Iterable

from django.db.models import Q

HORA = re.compile(r'^([01]\d|2[0-3]):[0-5]\d$')
DIA = re.compile(r'^\d{4}-\d{2}-\d{2}$')
AVISO_MAX = 80
DIAS = ['segunda', 'terça', 'quarta', 'quinta', 'sexta', 'sábado', 'domingo']


class RegraInvalida(ValueError):
    pass


def normalizar(dados) -> dict:
    """Valida o que o painel mandou e devolve só as chaves com efeito."""
    if not dados:
        return {}
    if not isinstance(dados, dict):
        raise RegraInvalida('Regras de venda em formato inválido.')
    limpo: dict = {}

    dias = dados.get('dias') or []
    if not isinstance(dias, list) or any(not isinstance(d, int) or isinstance(d, bool) or not 0 <= d <= 6 for d in dias):
        raise RegraInvalida('Dias da semana inválidos.')
    if dias and len(set(dias)) < 7:
        limpo['dias'] = sorted(set(dias))

    de, ate = (dados.get('de') or '').strip(), (dados.get('ate') or '').strip()
    if de or ate:
        if not (HORA.match(de) and HORA.match(ate)):
            raise RegraInvalida('Use horário no formato 11:00, com início e fim.')
        if de == ate:
            raise RegraInvalida('O horário de início e o de fim são iguais.')
        if de > ate:
            raise RegraInvalida('A janela de venda não pode virar a meia-noite.')
        limpo['de'], limpo['ate'] = de, ate

    if dados.get('so_retirada') is True:
        limpo['so_retirada'] = True
    if dados.get('so_hoje') is True:
        limpo['so_hoje'] = True

    minimo, maximo = dados.get('minimo'), dados.get('maximo')
    for nome, v in (('mínima', minimo), ('máxima', maximo)):
        if v not in (None, '') and (not isinstance(v, int) or isinstance(v, bool) or v < 1 or v > 999):
            raise RegraInvalida(f'Quantidade {nome} deve ser um número de 1 a 999.')
    if minimo and minimo > 1:
        limpo['minimo'] = minimo
    if maximo:
        limpo['maximo'] = maximo
    if minimo and maximo and minimo > maximo:
        raise RegraInvalida('A quantidade mínima não pode passar da máxima.')

    ate_dia = str(dados.get('ate_dia') or '').strip()
    if ate_dia:
        try:
            if not DIA.match(ate_dia):
                raise ValueError
            date.fromisoformat(ate_dia)
        except ValueError:
            raise RegraInvalida('Data de "disponível até" inválida.')
        limpo['ate_dia'] = ate_dia

    aviso = str(dados.get('aviso') or '').strip()
    if len(aviso) > AVISO_MAX:
        raise RegraInvalida(f'O aviso cabe em até {AVISO_MAX} letras.')
    if aviso:
        limpo['aviso'] = aviso
    return limpo


def _dd_mm(iso: str) -> str:
    return f'{iso[8:10]}/{iso[5:7]}'


def filtro_no_prazo(agora: datetime) -> Q:
    """Produto cujo `ate_dia` ainda não passou (ISO compara certo como texto)."""
    hoje = agora.date().isoformat()
    return Q(regras_de_venda__ate_dia__isnull=True) | Q(regras_de_venda__ate_dia__gte=hoje)


def vende_agora(regras: dict | None, agora: datetime) -> bool:
    regras = regras or {}
    ate_dia = regras.get('ate_dia')
    if ate_dia and agora.date().isoformat() > ate_dia:
        return False
    dias = regras.get('dias')
    if dias and agora.weekday() not in dias:
        return False
    de, ate = regras.get('de'), regras.get('ate')
    if de and ate:
        hhmm = agora.strftime('%H:%M')
        return de <= hhmm < ate
    return True


def filtro_vende_agora(agora: datetime) -> Q:
    """`vende_agora` em SQL (jsonb), para `StoreProduct.disponiveis()`.

    Horário guardado como 'HH:MM' compara certo como texto — por isso o
    formato é validado com zero à esquerda.
    """
    hhmm = agora.strftime('%H:%M')
    no_dia = (
        Q(regras_de_venda__dias__isnull=True)
        | Q(regras_de_venda__dias=[])
        | Q(regras_de_venda__dias__contains=[agora.weekday()])
    )
    na_hora = Q(regras_de_venda__de__isnull=True) | Q(
        regras_de_venda__de__lte=hhmm, regras_de_venda__ate__gt=hhmm,
    )
    return no_dia & na_hora & filtro_no_prazo(agora)


def quando_vende(regras: dict | None) -> str:
    """'sábado e domingo, das 11:00 às 15:00' — para a mensagem de recusa."""
    regras = regras or {}
    partes = []
    dias = regras.get('dias')
    if dias:
        nomes = [DIAS[d] for d in dias]
        partes.append(nomes[0] if len(nomes) == 1 else ', '.join(nomes[:-1]) + ' e ' + nomes[-1])
    if regras.get('de'):
        partes.append(f"das {regras['de']} às {regras['ate']}")
    return ', '.join(partes)


def _como_data(valor):
    if not valor:
        return None
    if isinstance(valor, datetime):
        return valor.date()
    if hasattr(valor, 'year'):
        return valor
    try:
        return datetime.fromisoformat(str(valor)[:10]).date()
    except ValueError:
        return None


def erros_do_carrinho(itens: Iterable[tuple], metodo: str, agora: datetime, data_do_pedido=None) -> list[str]:
    """`itens` = (produto, quantidade). Uma frase por problema, para o cliente.

    `data_do_pedido` = data agendada (ou None = hoje). Sobra do dia em promoção
    não pode ir para amanhã com o preço de hoje (Cê, 26/11).
    """
    erros: list[str] = []
    data = _como_data(data_do_pedido)
    para_outro_dia = data is not None and data != agora.date()
    for produto, quantidade in itens:
        regras = getattr(produto, 'regras_de_venda', None) or {}
        if not regras:
            continue
        nome = produto.name
        ate_dia = regras.get('ate_dia')
        if ate_dia and agora.date().isoformat() > ate_dia:
            erros.append(f'{nome} ficou disponível só até {_dd_mm(ate_dia)}.')
            continue
        if ate_dia and data is not None and data.isoformat() > ate_dia:
            erros.append(f'{nome} vale só para pedidos até {_dd_mm(ate_dia)}.')
        if not vende_agora(regras, agora):
            erros.append(f'{nome} só é vendido {quando_vende(regras)}.')
        if regras.get('so_hoje') and para_outro_dia:
            erros.append(f'{nome} vale só para pedidos de hoje — tire o agendamento ou o item.')
        if regras.get('so_retirada') and metodo == 'delivery':
            erros.append(f'{nome} é só para retirada na loja.')
        if regras.get('minimo') and quantidade < regras['minimo']:
            erros.append(f"{nome}: o mínimo é {regras['minimo']} unidades.")
        if regras.get('maximo') and quantidade > regras['maximo']:
            erros.append(f"{nome}: o máximo é {regras['maximo']} unidades por pedido.")
    return erros
