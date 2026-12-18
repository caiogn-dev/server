"""Núcleo de métricas — a fonte de verdade única sobre faturamento.

Toda tela, relatório e export que fale de DINHEIRO importa daqui. Nenhuma view
deve conter `Sum('total')`, `payment_status='paid'` ou cálculo de início de dia:
se precisar de um número novo, o número nasce aqui.

    from apps.stores import metrics

    janela = metrics.hoje()
    total = metrics.totais(loja, janela)['receita']
    grafico = metrics.serie_completa(loja, metrics.ultimos_dias(30))

Três responsabilidades, três módulos:

- `definicoes`  o que conta como receita, quanto dela é venda (sem frete) e por qual data
- `janelas`     que intervalo é esse, sempre no fuso da loja
- `series`      como isso se distribui no tempo e entre produtos
- `indicadores` os números que várias telas mostram (clientes novos, esperando
                resposta, itens para repor, entrega de campanha, média de
                referência, ranking de produtos, tempos de operação)

Por que existe: seis arquivos calculavam faturamento por conta própria e
davam respostas diferentes para o mesmo dia. O card da home chegou a mostrar
mais que o dobro da receita real, e depois das 21h mostrava quase zero. O
histórico completo está em `docs/superpowers/specs/2026-08-06-nucleo-de-metricas-design.md`.
"""
from .definicoes import (
    FLAG_PEDIDO_TESTE,
    PEDIDOS_VIP,
    STATUS_SEM_RECEITA,
    apenas_receita,
    eh_pedido_de_teste,
    eixo_de_receita,
    itens_de_receita,
    marcar_como_teste,
    media_de_venda,
    pedidos_de_receita,
    soma_de_venda,
    valor_de_venda,
)
from .janelas import (
    Janela,
    agora_local,
    de_datas,
    hoje,
    hoje_local,
    inicio_do_dia,
    janela_anterior,
    mes_corrente,
    ontem,
    ultimos_dias,
)
from . import indicadores
from .indicadores import (
    clientes_novos,
    esperando_resposta,
    itens_para_repor,
    media_de_referencia,
    percentil,
    ranking_de_produtos,
    receita_pedidos,
    taxa_de_entrega,
)
from .series import (
    clientes_de_lista,
    comparar_periodo,
    contagem_operacional,
    quebra_de_lista,
    resumo_de_lista,
    serie_completa,
    serie_temporal,
    top_produtos,
    totais,
    variacao_pct,
)
from .vendas import recorte_do_historico, vendas_do_periodo

__all__ = [
    # definições
    'FLAG_PEDIDO_TESTE',
    'PEDIDOS_VIP',
    'STATUS_SEM_RECEITA',
    'apenas_receita',
    'eh_pedido_de_teste',
    'eixo_de_receita',
    'itens_de_receita',
    'marcar_como_teste',
    'pedidos_de_receita',
    'valor_de_venda',
    'soma_de_venda',
    'media_de_venda',
    # janelas
    'Janela',
    'agora_local',
    'de_datas',
    'hoje',
    'hoje_local',
    'inicio_do_dia',
    'janela_anterior',
    'mes_corrente',
    'ontem',
    'ultimos_dias',
    # indicadores (uma definição por número que aparece em mais de uma tela)
    'indicadores',
    'clientes_novos',
    'esperando_resposta',
    'itens_para_repor',
    'media_de_referencia',
    'percentil',
    'ranking_de_produtos',
    'receita_pedidos',
    'taxa_de_entrega',
    # séries
    'comparar_periodo',
    'contagem_operacional',
    'quebra_de_lista',
    'resumo_de_lista',
    'serie_completa',
    'serie_temporal',
    'top_produtos',
    'totais',
    'variacao_pct',
    'clientes_de_lista',
    # vendas do período (relatório de Vendas, mesma régua do Histórico)
    'recorte_do_historico',
    'vendas_do_periodo',
]
