"""Ajudas dos testes de entregas: datas no fuso da loja e pedidos de entrega."""
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.utils import timezone

from apps.stores.models import StoreOrder

TZ = ZoneInfo('America/Sao_Paulo')
HOJE = timezone.localdate()
AMANHA = HOJE + timedelta(days=1)

_contador = [0]


def _local(dia, hora, minuto=0):
    return datetime.combine(dia, time(hora, minuto), tzinfo=TZ)


def _pedido(loja, **campos):
    """Pedido de entrega com telefone, número e pino únicos — nada se junta sem querer."""
    _contador[0] += 1
    n = _contador[0]
    lat = Decimal(str(round(-10.2 - n * 0.001, 6)))
    dados = {
        'order_number': f'TE-{n:06d}', 'customer_name': f'Cliente {n}', 'customer_phone': f'6399{n:07d}',
        'total': Decimal('50.00'), 'subtotal': Decimal('45.00'), 'delivery_fee': Decimal('5.00'),
        'status': 'confirmed', 'payment_status': 'pending', 'delivery_method': 'delivery',
        'payment_method': 'card_on_delivery',
        'delivery_address': {
            'street': f'Quadra {100 + n} Sul, Alameda 1', 'number': str(n), 'complement': '',
            'neighborhood': 'Plano Diretor Sul', 'city': 'Palmas', 'state': 'TO', 'zip_code': '77016458',
        },
        'delivery_lat': lat, 'delivery_lng': Decimal('-48.330000'),
        **campos,
    }
    return StoreOrder.objects.create(store=loja, **dados)
