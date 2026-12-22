"""A entrega na página do pedido do cliente (spec §6.9).

Privacidade: o cliente só vê o mapa do entregador quando é a vez dele (nenhuma
parada pendente antes da sua). Antes disso, só "faltam N entregas".
"""
from apps.entregas.models import Parada, Rota
from apps.stores.models import StoreOrder


def entrega_para_cliente(pedido: StoreOrder, *, agora=None) -> dict | None:
    parada = (Parada.objects.filter(pedidos=pedido).exclude(rota__status=Rota.Status.CANCELADA)
              .select_related('rota__entregador').order_by('-created_at').first())
    if parada is None:
        return None
    rota = parada.rota
    entrega = {
        'status': parada.status,
        'entregador_nome': (rota.entregador.nome or '').split()[0] if (rota.entregador.nome or '').strip() else '',
        'paradas_antes': None, 'posicao': None, 'posicao_em': None,
    }
    if parada.status != Parada.Status.PENDENTE:
        return entrega
    if rota.status != Rota.Status.EM_ANDAMENTO:  # enviada (concluída exige todas resolvidas)
        entrega['status'] = 'aguardando_saida'
        return entrega
    antes = rota.paradas.filter(status=Parada.Status.PENDENTE, ordem__lt=parada.ordem).count()
    entrega.update(status='a_caminho', paradas_antes=antes)
    if antes == 0 and rota.pos_lat is not None and rota.pos_lng is not None:
        entrega['posicao'] = {'lat': float(rota.pos_lat), 'lng': float(rota.pos_lng)}
        entrega['posicao_em'] = rota.pos_em.isoformat() if rota.pos_em else None
        # A casinha do cliente no mapa. Só junto com o mapa: o link do pedido
        # circula, e fora disso o pino da casa não sai (T12, 22/12).
        destino = _destino(parada, pedido)
        if destino:
            entrega['destino'] = destino
    return entrega


def _destino(parada, pedido) -> dict | None:
    """O ponto para onde o entregador vai (a parada), ou o pino do pedido."""
    for lat, lng in ((parada.lat, parada.lng), (pedido.delivery_lat, pedido.delivery_lng)):
        if lat is not None and lng is not None:
            return {'lat': float(lat), 'lng': float(lng)}
    endereco = pedido.delivery_address if isinstance(pedido.delivery_address, dict) else {}
    try:
        lat, lng = float(endereco['lat']), float(endereco['lng'])
    except (KeyError, TypeError, ValueError):
        return None
    return {'lat': lat, 'lng': lng} if (lat, lng) != (0.0, 0.0) else None
