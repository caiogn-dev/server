"""Enviar, editar e cancelar rotas; avisar o entregador (spec §6.3, §6.8).

O status do pedido NÃO muda aqui: enviar só marca quem leva. A rota sai da loja
quando o entregador (ou o painel) toca "Iniciar" — ver `andamento.py`.
"""
import logging
from datetime import datetime
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from apps.entregas.models import Parada, Rota
from apps.entregas.services.adaptador import km_do_pedido, origem_da_base
from apps.entregas.services.grupo import lojas_do_grupo
from apps.entregas.services.marca import marca_do_pedido
from apps.entregas.services.montagem import Ponto, estimativa_ao_entregador, etas, regra_de_pagamento
from apps.entregas.services.tracado import Tracado, tracar
from apps.stores.models import Entregador, Store, StoreOrder
from apps.stores.services.mensagem_do_entregador import (
    NaoEnviado, _endereco, enviar_texto_ao_entregador, texto_para_entregador,
)

logger = logging.getLogger(__name__)

_NAO_SAEM = ('delivered', 'completed', 'cancelled', 'refunded', 'failed')


class RotaInvalida(Exception):
    """Motivo em português; vai direto para o painel."""


def _numero(pedido) -> str:
    return marca_do_pedido(pedido)['numero_no_canal']


def _travar(pedidos) -> None:
    list(StoreOrder.objects.select_for_update().filter(pk__in=[p.pk for p in pedidos]).values_list('pk', flat=True))


def _validar_entregador(base: Store, entregador: Entregador) -> None:
    if not entregador.is_active or entregador.store_id not in {s.pk for s in lojas_do_grupo(base)}:
        raise RotaInvalida('Entregador não é desta casa.')


def _validar_pedidos(base: Store, grupos: list[list[StoreOrder]]) -> list[StoreOrder]:
    pedidos = [p for grupo in grupos or [] for p in grupo]
    if not grupos or any(not grupo for grupo in grupos):
        raise RotaInvalida('Monte pelo menos uma parada.')
    if len({p.pk for p in pedidos}) != len(pedidos):
        raise RotaInvalida('Pedido repetido na rota.')
    lojas = {s.pk for s in lojas_do_grupo(base)}
    for p in pedidos:
        if p.store_id not in lojas:
            raise RotaInvalida('Pedido de outra loja.')
        if p.delivery_method != 'delivery' or p.status in _NAO_SAEM:
            raise RotaInvalida(f'O pedido {_numero(p)} não pode sair.')
    return pedidos


def _paradas_ocupadas(pedido, exceto: Rota | None = None):
    qs = Parada.objects.filter(pedidos=pedido, status__in=('pendente', 'entregue'),
                               rota__status__in=Rota.ATIVAS).select_related('rota')
    return qs.exclude(rota=exceto) if exceto is not None else qs


def _planejar(base: Store, grupos: list[list[StoreOrder]], entregador, inicio: datetime):
    """Ponto, endereço, km, estimativa e ETA de cada parada na ordem dada + o traçado pela rua."""
    origem = origem_da_base(base)
    regra = regra_de_pagamento(base.metadata)
    paradas = []
    for grupo in grupos:
        com_pino = next((p for p in grupo if p.delivery_lat is not None and p.delivery_lng is not None), None)
        kms = [k for k in (km_do_pedido(p, origem) for p in grupo) if k is not None]
        km = max(kms) if kms else None
        paradas.append({
            'pedidos': grupo,
            'ponto': Ponto(float(com_pino.delivery_lat), float(com_pino.delivery_lng)) if com_pino else None,
            'endereco': (_endereco(grupo[0])[0] or '')[:300],
            'km': km,
            'estimativa': estimativa_ao_entregador(entregador, km, regra),
            'eta': None,
        })
    if origem is None:
        return paradas, Tracado([], [], [], '', 0, 0, True)
    no_mapa = [p for p in paradas if p['ponto'] is not None]
    tracado = tracar(origem, [p['ponto'] for p in no_mapa], otimizar=False)
    for parada, eta in zip(no_mapa, etas(inicio, tracado.duracoes_s)):
        parada['eta'] = eta
    return paradas, tracado


def _decimal(valor, casas=6):
    return Decimal(str(round(valor, casas))) if valor is not None else None


def _retracar(rota: Rota, agora: datetime | None = None) -> None:
    """Renumera as paradas na ordem atual e refaz traçado, ETA, km e estimativa."""
    paradas = list(rota.paradas.order_by('ordem').prefetch_related('pedidos'))
    grupos = [list(p.pedidos.order_by('created_at')) for p in paradas]
    planejadas, tracado = _planejar(rota.loja, grupos, rota.entregador, rota.iniciada_em or agora or timezone.now())
    for ordem, (parada, plano) in enumerate(zip(paradas, planejadas), start=1):
        parada.ordem = ordem
        parada.lat = _decimal(plano['ponto'].lat) if plano['ponto'] else None
        parada.lng = _decimal(plano['ponto'].lng) if plano['ponto'] else None
        parada.endereco = plano['endereco']
        parada.km = _decimal(plano['km'], 2)
        parada.estimativa = plano['estimativa']
        parada.eta = plano['eta']
        parada.save(update_fields=['ordem', 'lat', 'lng', 'endereco', 'km', 'estimativa', 'eta', 'updated_at'])
    rota.polyline, rota.distancia_m = tracado.polyline, tracado.distancia_m
    rota.duracao_s, rota.aproximado = tracado.duracao_s, tracado.aproximado
    rota.save(update_fields=['polyline', 'distancia_m', 'duracao_s', 'aproximado', 'updated_at'])


def _gravar_paradas(rota: Rota, grupos: list[list[StoreOrder]], agora: datetime) -> None:
    for ordem, grupo in enumerate(grupos, start=1):
        parada = Parada.objects.create(rota=rota, ordem=ordem)
        parada.pedidos.set(grupo)
    _retracar(rota, agora)


def _marcar_quem_leva(pedidos, entregador) -> None:
    for p in pedidos:
        if p.entregador_id != (entregador.pk if entregador else None):
            p.entregador = entregador
            p.save(update_fields=['entregador', 'updated_at'])


def _cancelar(rota: Rota) -> None:
    rota.status = Rota.Status.CANCELADA
    rota.pos_lat = rota.pos_lng = rota.pos_precisao_m = rota.pos_em = rota.pos_recebida_em = None
    rota.save(update_fields=['status', 'pos_lat', 'pos_lng', 'pos_precisao_m', 'pos_em', 'pos_recebida_em',
                             'updated_at'])


def _avisar_depois(rota: Rota) -> None:
    transaction.on_commit(lambda: avisar_entregador(rota))


def enviar_rota(base: Store, entregador: Entregador, paradas: list[list[StoreOrder]], *, por=None,
                agora: datetime | None = None) -> Rota:
    agora = agora or timezone.now()
    with transaction.atomic():
        pedidos = _validar_pedidos(base, paradas)
        _travar(pedidos)
        _validar_entregador(base, entregador)
        for p in pedidos:
            ocupada = _paradas_ocupadas(p).first()
            if ocupada is not None:
                raise RotaInvalida(f'O pedido {_numero(p)} já está na rota {ocupada.rota.numero}.')
        dia = timezone.localdate(agora)
        rota = None
        for tentativa in range(2):
            numero = (Rota.objects.filter(loja=base, dia=dia).aggregate(n=Max('numero'))['n'] or 0) + 1
            try:
                with transaction.atomic():
                    rota = Rota.objects.create(loja=base, entregador=entregador, dia=dia, numero=numero,
                                               criada_por=por, enviada_em=agora)
                break
            except IntegrityError:
                if tentativa:
                    raise
        _gravar_paradas(rota, paradas, agora)
        _marcar_quem_leva(pedidos, entregador)
        _avisar_depois(rota)
    return rota


def _tirar_pedido_de(parada: Parada, pedido: StoreOrder) -> None:
    """Tira o pedido de uma parada de rota `enviada` (ele foi para outra rota)."""
    rota = parada.rota
    parada.pedidos.remove(pedido)
    if not parada.pedidos.exists():
        parada.delete()
    if not rota.paradas.exists():
        _cancelar(rota)
        return
    _retracar(rota)
    _avisar_depois(rota)


def editar_rota(rota: Rota, *, entregador: Entregador | None = None,
                paradas: list[list[StoreOrder]] | None = None) -> Rota:
    if rota.status != Rota.Status.ENVIADA:
        raise RotaInvalida('A rota já saiu.')
    base = rota.loja
    agora = timezone.now()
    with transaction.atomic():
        if entregador is not None and entregador.pk != rota.entregador_id:
            _validar_entregador(base, entregador)
            rota.entregador = entregador
            rota.save(update_fields=['entregador', 'updated_at'])
        if paradas is not None:
            pedidos = _validar_pedidos(base, paradas)
            _travar(pedidos)
            for p in pedidos:
                for ocupada in _paradas_ocupadas(p, exceto=rota):
                    if ocupada.rota.status != Rota.Status.ENVIADA:
                        raise RotaInvalida(f'O pedido {_numero(p)} já saiu na rota {ocupada.rota.numero}.')
                    _tirar_pedido_de(ocupada, p)
            novos = {p.pk for p in pedidos}
            sairam = StoreOrder.objects.filter(paradas_de_entrega__rota=rota).exclude(pk__in=novos).distinct()
            _marcar_quem_leva(sairam.filter(entregador=rota.entregador_id), None)
            rota.paradas.all().delete()
            _gravar_paradas(rota, paradas, agora)
        _marcar_quem_leva(StoreOrder.objects.filter(paradas_de_entrega__rota=rota).distinct(), rota.entregador)
        _avisar_depois(rota)
    return rota


def cancelar_rota(rota: Rota) -> Rota:
    if rota.status not in Rota.ATIVAS:
        raise RotaInvalida('A rota já terminou.')
    with transaction.atomic():
        _cancelar(rota)
        pendentes = StoreOrder.objects.filter(
            paradas_de_entrega__rota=rota, paradas_de_entrega__status=Parada.Status.PENDENTE,
            entregador=rota.entregador_id,
        ).distinct()
        _marcar_quem_leva(pendentes, None)
    return rota


def tirar_parada(parada: Parada) -> None:
    if parada.status != Parada.Status.PENDENTE:
        raise RotaInvalida('Essa entrega já foi resolvida.')
    rota = parada.rota
    if rota.status == Rota.Status.EM_ANDAMENTO:
        # Na rua o pedido já saiu: vira "não entregue" e volta para a fila.
        from apps.entregas.services.andamento import marcar_nao_entregue
        marcar_nao_entregue(parada, 'Tirada da rota pelo painel')
        return
    if rota.status != Rota.Status.ENVIADA:
        raise RotaInvalida('A rota já terminou.')
    with transaction.atomic():
        _marcar_quem_leva(parada.pedidos.filter(entregador=rota.entregador_id), None)
        parada.delete()
        if not rota.paradas.exists():
            _cancelar(rota)
            return
        _retracar(rota)
        _avisar_depois(rota)


def previa_da_rota(base: Store, paradas: list[list[StoreOrder]], *, agora: datetime | None = None) -> dict:
    """O traçado pela rua de uma rota ainda não enviada (o lojista arrastou uma parada). Não grava nada."""
    planejadas, tracado = _planejar(base, paradas, None, agora or timezone.now())
    return {
        'polyline': tracado.polyline, 'distancia_m': tracado.distancia_m,
        'duracao_s': tracado.duracao_s, 'aproximado': tracado.aproximado,
        'paradas': [{
            'pedidos': [str(p.pk) for p in plano['pedidos']],
            'eta': plano['eta'].isoformat() if plano['eta'] else None,
            'km': plano['km'],
            'estimativa': str(plano['estimativa']) if plano['estimativa'] is not None else None,
        } for plano in planejadas],
    }


def texto_da_rota(rota: Rota) -> str:
    # `.all()` + ordenação aqui: aproveita o prefetch do painel (sem consulta por rota).
    paradas = sorted(rota.paradas.all(), key=lambda p: p.ordem)
    n = len(paradas)
    blocos = [f'Rota {rota.numero} · {n} entrega' + ('' if n == 1 else 's')]
    for parada in paradas:
        textos = [texto_para_entregador(p) for p in sorted(parada.pedidos.all(), key=lambda p: p.created_at)]
        blocos.append(f'{parada.ordem}. ' + '\n\n'.join(textos))
    return '\n\n'.join(blocos)


def avisar_entregador(rota: Rota) -> None:
    """Manda a rota inteira no WhatsApp do entregador; a falha fica em `aviso_erro` para o painel."""
    try:
        enviar_texto_ao_entregador(rota.loja, rota.entregador, texto_da_rota(rota),
                                   {'automatico': True, 'evento': 'rota', 'rota': str(rota.pk)})
        erro = ''
    except NaoEnviado as exc:
        erro = str(exc)[:255]
    except Exception:
        logger.exception('entregas: aviso da rota %s', rota.pk)
        erro = 'O WhatsApp recusou o envio.'
    Rota.objects.filter(pk=rota.pk).update(aviso_erro=erro)
