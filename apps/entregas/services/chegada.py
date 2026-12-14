"""Aviso automático de que o entregador está chegando, pelo GPS (14/12).

Dono: "não é pro entregador marcar cheguei, é de acordo com a localização do
entregador com a localização da entrega — é automático tipo 99Food".

A cada posição gravada: se a PRÓXIMA parada da ordem está a até `RAIO_M` do
entregador, cada pedido dela recebe o aviso uma vez. Só a próxima: passar perto
da 2ª a caminho da 1ª não avisa ninguém antes da hora (o entregador reordena no
app quando muda o caminho). Pedido de marketplace não recebe — o cliente é do
iFood/99, que já avisam do jeito deles.
"""
import logging

from django.db import transaction
from django.utils import timezone

from apps.entregas.models import Parada, Rota

logger = logging.getLogger(__name__)

RAIO_M = 300
GPS_PRECISO_M = 100
CHAVE = 'entregador_chegando_em'
_DE_MARKETPLACE = ('ifood', '99food', '99', 'noventa_e_nove', 'rappi', 'aiqfome')


def avisar_se_chegando(rota: Rota) -> list[str]:
    """Ids dos pedidos avisados agora (a tarefa sai depois do commit)."""
    from apps.entregas.services.andamento import distancia_ate

    if rota.status != Rota.Status.EM_ANDAMENTO:
        return []
    if rota.pos_precisao_m is not None and rota.pos_precisao_m > GPS_PRECISO_M:
        return []
    proxima = (rota.paradas.filter(status=Parada.Status.PENDENTE, lat__isnull=False, lng__isnull=False)
               .order_by('ordem').first())
    if proxima is None:
        return []
    distancia = distancia_ate(rota, proxima)
    if distancia is None or distancia > RAIO_M:
        return []

    avisados = []
    with transaction.atomic():
        for pedido in proxima.pedidos.select_for_update(of=('self',)).order_by('pk'):
            if CHAVE in (pedido.metadata or {}) or (pedido.source or '').lower() in _DE_MARKETPLACE:
                continue
            pedido.metadata = {**(pedido.metadata or {}), CHAVE: timezone.now().isoformat()}
            pedido.save(update_fields=['metadata', 'updated_at'])
            avisados.append(str(pedido.pk))
    for pk in avisados:
        transaction.on_commit(lambda pk=pk: _agendar(pk))
    return avisados


def _agendar(pedido_id: str):
    from apps.entregas.tasks import avisar_que_o_entregador_esta_chegando
    avisar_que_o_entregador_esta_chegando.delay(pedido_id)
