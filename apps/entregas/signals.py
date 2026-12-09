"""Status mudado à mão (quadro, Expedição, iFood) mantém as rotas em dia (spec §6.3).

Olha só o status atual: o dicionário de status anterior dos receivers de
`apps.stores.signals` já foi esvaziado quando este roda.
"""
import logging

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

logger = logging.getLogger(__name__)

_ENTREGUES = ('delivered', 'completed')


@receiver(post_save, sender='stores.StoreOrder', dispatch_uid='entregas_acompanhar_status_a_mao')
def acompanhar_status_a_mao(sender, instance, created, **kwargs):
    if created or instance.status not in ('delivered', 'cancelled'):
        return
    try:
        with transaction.atomic():
            _acompanhar(instance)
    except Exception:
        logger.exception('entregas: status à mão do pedido %s', instance.pk)


def _acompanhar(pedido):
    from apps.entregas.models import Parada, Rota
    from apps.entregas.services.andamento import concluir_se_acabou
    from apps.entregas.services.fluxo import _cancelar, _retracar, avisar_entregador

    paradas = Parada.objects.filter(pedidos=pedido, status=Parada.Status.PENDENTE,
                                    rota__status__in=Rota.ATIVAS).select_related('rota')
    for parada in paradas:
        rota = parada.rota
        if pedido.status == 'delivered':
            status = list(parada.pedidos.values_list('status', flat=True))
            if all(s in (*_ENTREGUES, 'cancelled') for s in status) and any(s in _ENTREGUES for s in status):
                parada.status, parada.resolvida_em = Parada.Status.ENTREGUE, timezone.now()
                parada.save(update_fields=['status', 'resolvida_em', 'updated_at'])
                concluir_se_acabou(rota)
            continue
        parada.pedidos.remove(pedido)
        if not parada.pedidos.exists():
            parada.delete()
            for ordem, resto in enumerate(rota.paradas.order_by('ordem'), start=1):
                if resto.ordem != ordem:
                    resto.ordem = ordem
                    resto.save(update_fields=['ordem', 'updated_at'])
        if not rota.paradas.exists():
            _cancelar(rota)
        elif not concluir_se_acabou(rota):
            # O entregador precisa saber que esse pedido não vai mais (antes do app, só tem o WhatsApp).
            rota_pk = rota.pk
            if rota.status == Rota.Status.ENVIADA:
                transaction.on_commit(lambda: _retracar(rota_pk))
            else:
                transaction.on_commit(lambda: avisar_entregador(Rota.objects.get(pk=rota_pk)))
