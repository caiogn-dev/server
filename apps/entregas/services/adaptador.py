"""Do pedido (banco) para o pedido no mapa (montagem pura)."""
from apps.entregas.regras import FATOR_RUA
from apps.entregas.services.fila import janela_do_pedido
from apps.entregas.services.montagem import PedidoNoMapa, Ponto, haversine_m
from apps.stores.models import Store


def origem_da_base(base: Store) -> Ponto | None:
    if base.latitude is None or base.longitude is None:
        return None
    return Ponto(float(base.latitude), float(base.longitude))


def _metadata(pedido) -> dict:
    return pedido.metadata if isinstance(pedido.metadata, dict) else {}


def km_do_pedido(pedido, origem: Ponto | None) -> float | None:
    """O km da cotação do frete (pela rua, da sede ao cliente); sem ela, linha reta × fator."""
    cotacao = _metadata(pedido).get('delivery_quote')
    if isinstance(cotacao, dict) and cotacao.get('distance_km') not in (None, ''):
        try:
            return round(float(cotacao['distance_km']), 2)
        except (TypeError, ValueError):
            pass
    if origem is None or pedido.delivery_lat is None or pedido.delivery_lng is None:
        return None
    ponto = Ponto(float(pedido.delivery_lat), float(pedido.delivery_lng))
    return round(haversine_m(origem, ponto) * FATOR_RUA / 1000, 2)


def pedido_no_mapa(pedido, origem: Ponto | None) -> PedidoNoMapa:
    casa = _metadata(pedido).get('casa')
    janela = janela_do_pedido(pedido)
    tem_pino = pedido.delivery_lat is not None and pedido.delivery_lng is not None
    return PedidoNoMapa(
        id=str(pedido.pk),
        lat=float(pedido.delivery_lat) if tem_pino else None,
        lng=float(pedido.delivery_lng) if tem_pino else None,
        telefone=pedido.customer_phone or '',
        casa=str(casa.get('id') or '') if isinstance(casa, dict) else '',
        prazo=janela[1] if janela else None,
        km=km_do_pedido(pedido, origem),
    )
