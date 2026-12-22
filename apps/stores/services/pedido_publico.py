"""O que a página pública do pedido pode mostrar (plano 21/12, T12 e T13).

O link do pedido não expira e circula (o cliente encaminha, tira print). Então:
- endereço só em texto: o pino da casa, o CEP e o link do Maps não saem;
- a coordenada da casa só sai quando o mapa aparece (é a vez do cliente na
  rota), e quem decide isso é `apps.entregas.services.cliente`;
- PIX só enquanto falta pagar;
- pedido encerrado há mais de 7 dias mostra só o resumo e a avaliação.
"""
from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

DIAS_DE_DETALHE = 7

CAMPOS_DO_ENDERECO = ('street', 'number', 'complement', 'neighborhood', 'city', 'state')
# Só quando não há rua: o texto que o cliente digitou é o que dá para mostrar.
CAMPOS_DE_RESERVA = ('raw_address', 'label')
CAMPOS_DA_COTACAO = ('zone_name', 'fee', 'delivery_fee', 'estimated_minutes', 'duration_minutes',
                     'frete_gratis', 'gratis_por_cupom', 'gratis_por_pacote', 'rain_surcharge_applied')
PAGAMENTO_RESOLVIDO = frozenset({'paid', 'refunded', 'partially_refunded', 'cancelled'})


def endereco_publico(endereco, destino: dict | None = None):
    """Endereço em texto. `destino` ({lat, lng}) só quando é a vez do cliente na rota.

    A coordenada vai também aqui enquanto o web lê a casinha de
    `delivery_address.lat/lng`; o lugar certo é `entrega.destino`.
    """
    if not endereco or not isinstance(endereco, dict):
        return endereco or None
    texto = {campo: endereco[campo] for campo in CAMPOS_DO_ENDERECO if campo in endereco}
    if not texto.get('street'):
        texto.update({campo: endereco[campo] for campo in CAMPOS_DE_RESERVA if endereco.get(campo)})
    if destino:
        texto.update(lat=destino['lat'], lng=destino['lng'])
    return texto


CAMPOS_DA_ESCOLHA = ('group_name', 'product_name', 'variant_name', 'quantity')


def escolhas_do_combo(item) -> list:
    """Pratos escolhidos no combo deste item, só com o que se lê (sem sku nem ids).

    Lista vazia quando o item não é combo. Usa `item.combo_selections`
    (prefetch no by-token).
    """
    escolhas = []
    for selecao in item.combo_selections.all():
        for linha in selecao.selected_variants_data or []:
            if isinstance(linha, dict):
                escolhas.append({campo: linha.get(campo, '') for campo in CAMPOS_DA_ESCOLHA})
    return escolhas


def cotacao_publica(cotacao) -> dict:
    if not isinstance(cotacao, dict):
        return {}
    return {campo: cotacao[campo] for campo in CAMPOS_DA_COTACAO if campo in cotacao}


def mostra_pix(pedido) -> bool:
    return (
        pedido.payment_method == 'pix'
        and pedido.payment_status not in PAGAMENTO_RESOLVIDO
        and pedido.status != 'cancelled'
    )


def encerrado_ha_tempo(pedido, *, agora=None) -> bool:
    """Entregue, retirado ou cancelado há mais de 7 dias: só resumo e avaliação."""
    fim = pedido.delivered_at or pedido.picked_up_at or pedido.cancelled_at
    return bool(fim) and fim < (agora or timezone.now()) - timedelta(days=DIAS_DE_DETALHE)
