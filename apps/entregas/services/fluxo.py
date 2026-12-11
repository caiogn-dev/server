"""Enviar, editar e cancelar rotas; avisar o entregador (spec §6.3, §6.8).

O status do pedido NÃO muda aqui: enviar só marca quem leva. A rota sai da loja
quando o entregador (ou o painel) toca "Iniciar" — ver `andamento.py`.
"""
import logging
from datetime import datetime, timedelta
from decimal import Decimal

import zlib

from django.db import connection, transaction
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


def _planejar(base: Store, grupos: list[list[StoreOrder]], entregador, inicio: datetime,
              partida: Ponto | None = None):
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
    # Km e estimativa contam da loja (é o repasse); o trajeto e o horário, de onde
    # o entregador está quando a rota já está na rua.
    tracado = tracar(partida or origem, [p['ponto'] for p in no_mapa], otimizar=False)
    for parada, eta in zip(no_mapa, etas(inicio, tracado.duracoes_s)):
        parada['eta'] = eta
    return paradas, tracado


def _decimal(valor, casas=6):
    return Decimal(str(round(valor, casas))) if valor is not None else None


# Travas. Ordem sempre: casa (advisory) → rota → parada → pedidos (por pk). O Google
# nunca é chamado com trava na mão: o plano é feito antes, a transação só grava.

_TRAVA_ENTREGAS = 7_209  # namespace do pg_advisory_xact_lock deste módulo


def _travar_a_casa(base: Store) -> None:
    """Serializa envio e edição de rotas da casa (numeração do dia e pedidos trocando de rota)."""
    chave = zlib.crc32(str(base.pk).encode()) - 2 ** 31
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(%s, %s)', [_TRAVA_ENTREGAS, chave])


def _rota_travada(rota_pk) -> Rota:
    return (Rota.objects.select_for_update(of=('self',)).select_related('loja', 'entregador')
            .get(pk=rota_pk))


def _travar(pedidos) -> dict:
    """Trava os pedidos (sempre na mesma ordem) e devolve o status atual de cada um."""
    return dict(StoreOrder.objects.select_for_update(of=('self',)).filter(pk__in=[p.pk for p in pedidos])
                .order_by('pk').values_list('pk', 'status'))


def _conferir_status(pedidos, status_atual: dict) -> None:
    for p in pedidos:
        if status_atual.get(p.pk) in _NAO_SAEM:
            raise RotaInvalida(f'O pedido {_numero(p)} não pode sair.')


def _grupos_da_rota(rota: Rota) -> tuple[list[Parada], list[list[StoreOrder]]]:
    paradas = list(rota.paradas.order_by('ordem').prefetch_related('pedidos'))
    return paradas, [sorted(p.pedidos.all(), key=lambda x: x.created_at) for p in paradas]


def _aplicar(rota: Rota, paradas: list[Parada], planejadas, tracado: Tracado) -> None:
    """Grava o plano já calculado (sem Google): ordem, ponto, km, estimativa, ETA e o traçado."""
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


def _criar_paradas(rota: Rota, grupos: list[list[StoreOrder]]) -> list[Parada]:
    criadas = []
    for ordem, grupo in enumerate(grupos, start=1):
        parada = Parada.objects.create(rota=rota, ordem=ordem)
        parada.pedidos.set(grupo)
        criadas.append(parada)
    return criadas


def _retracar(rota_pk) -> None:
    """Refaz traçado/ETA de uma rota `enviada` que perdeu parada, fora de qualquer trava, e avisa o entregador.

    ETA a partir do envio: `iniciar_rota` desloca tudo pela demora em sair.
    """
    rota = Rota.objects.select_related('loja', 'entregador').get(pk=rota_pk)
    if rota.status != Rota.Status.ENVIADA:
        return
    paradas, grupos = _grupos_da_rota(rota)
    planejadas, tracado = _planejar(rota.loja, grupos, rota.entregador, rota.enviada_em)
    with transaction.atomic():
        atual = _rota_travada(rota_pk)
        atuais = list(atual.paradas.order_by('ordem'))
        if atual.status != Rota.Status.ENVIADA or [p.pk for p in atuais] != [p.pk for p in paradas]:
            return  # mudou no meio: quem mudou refaz
        _aplicar(atual, atuais, planejadas, tracado)
    _avisar_depois(atual)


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
    pedidos = _validar_pedidos(base, paradas)
    _validar_entregador(base, entregador)
    planejadas, tracado = _planejar(base, paradas, entregador, agora)  # Google antes das travas
    with transaction.atomic():
        _travar_a_casa(base)
        _conferir_status(pedidos, _travar(pedidos))
        for p in pedidos:
            ocupada = _paradas_ocupadas(p).first()
            if ocupada is not None:
                raise RotaInvalida(f'O pedido {_numero(p)} já está na rota {ocupada.rota.numero}.')
        dia = timezone.localdate(agora)
        numero = (Rota.objects.filter(loja=base, dia=dia).aggregate(n=Max('numero'))['n'] or 0) + 1
        rota = Rota.objects.create(loja=base, entregador=entregador, dia=dia, numero=numero,
                                   criada_por=por, enviada_em=agora)
        _aplicar(rota, _criar_paradas(rota, paradas), planejadas, tracado)
        _marcar_quem_leva(pedidos, entregador)
        _avisar_depois(rota)
    return rota


def _tirar_pedido_de(parada: Parada, pedido: StoreOrder) -> Rota | None:
    """Tira o pedido de uma parada de rota `enviada` (ele foi para outra rota).

    Devolve a rota se ela ainda tem paradas (precisa retraçar depois da transação).
    """
    rota = parada.rota
    parada.pedidos.remove(pedido)
    if not parada.pedidos.exists():
        parada.delete()
    if not rota.paradas.exists():
        _cancelar(rota)
        return None
    return rota


def editar_rota(rota: Rota, *, entregador: Entregador | None = None,
                paradas: list[list[StoreOrder]] | None = None) -> Rota:
    if rota.status != Rota.Status.ENVIADA:
        raise RotaInvalida('A rota já saiu.')
    base = rota.loja
    pedidos = _validar_pedidos(base, paradas) if paradas is not None else []
    if entregador is not None:
        _validar_entregador(base, entregador)
    quem = entregador or rota.entregador
    # Plano (Google) antes das travas; ETA a partir do envio.
    plano = _planejar(base, paradas, quem, rota.enviada_em) if paradas is not None else None
    retracar_depois = []
    with transaction.atomic():
        _travar_a_casa(base)
        atual = _rota_travada(rota.pk)
        if atual.status != Rota.Status.ENVIADA:
            raise RotaInvalida('A rota já saiu.')
        antigo = atual.entregador_id
        if entregador is not None and entregador.pk != antigo:
            atual.entregador = entregador
            atual.save(update_fields=['entregador', 'updated_at'])
        if paradas is not None:
            _conferir_status(pedidos, _travar(pedidos))
            for p in pedidos:
                for ocupada in _paradas_ocupadas(p, exceto=atual):
                    if ocupada.rota.status != Rota.Status.ENVIADA:
                        raise RotaInvalida(f'O pedido {_numero(p)} já saiu na rota {ocupada.rota.numero}.')
                    outra = _tirar_pedido_de(ocupada, p)
                    if outra is not None and outra.pk not in retracar_depois:
                        retracar_depois.append(outra.pk)
            novos = {p.pk for p in pedidos}
            sairam = StoreOrder.objects.filter(paradas_de_entrega__rota=atual).exclude(pk__in=novos).distinct()
            _marcar_quem_leva(sairam.filter(entregador=antigo), None)
            atual.paradas.all().delete()
            _aplicar(atual, _criar_paradas(atual, paradas), *plano)
        elif atual.entregador_id != antigo:
            regra = regra_de_pagamento(base.metadata)
            for parada in atual.paradas.all():
                parada.estimativa = estimativa_ao_entregador(atual.entregador, parada.km, regra)
                parada.save(update_fields=['estimativa', 'updated_at'])
        _marcar_quem_leva(StoreOrder.objects.filter(paradas_de_entrega__rota=atual).distinct(), atual.entregador)
        _avisar_depois(atual)
    for pk in retracar_depois:
        _retracar(pk)
    rota.refresh_from_db()
    return atual


def cancelar_rota(rota: Rota) -> Rota:
    with transaction.atomic():
        atual = _rota_travada(rota.pk)
        if atual.status not in Rota.ATIVAS:
            raise RotaInvalida('A rota já terminou.')
        _cancelar(atual)
        pendentes = StoreOrder.objects.filter(
            paradas_de_entrega__rota=atual, paradas_de_entrega__status=Parada.Status.PENDENTE,
            entregador=atual.entregador_id,
        ).distinct()
        _marcar_quem_leva(pendentes, None)
    rota.refresh_from_db()
    return atual


def tirar_parada(parada: Parada) -> None:
    with transaction.atomic():
        rota = _rota_travada(parada.rota_id)
        parada = Parada.objects.select_for_update(of=('self',)).select_related('rota').get(pk=parada.pk)
        if parada.status != Parada.Status.PENDENTE:
            raise RotaInvalida('Essa entrega já foi resolvida.')
        if rota.status == Rota.Status.EM_ANDAMENTO:
            # Na rua o pedido já saiu: vira "não entregue" e volta para a fila.
            from apps.entregas.services.andamento import marcar_nao_entregue
            marcar_nao_entregue(parada, 'Tirada da rota pelo painel')
            return
        if rota.status != Rota.Status.ENVIADA:
            raise RotaInvalida('A rota já terminou.')
        _marcar_quem_leva(parada.pedidos.filter(entregador=rota.entregador_id), None)
        parada.delete()
        if not rota.paradas.exists():
            _cancelar(rota)
            return
    _retracar(rota.pk)


# Posição do GPS mais velha que isto não serve de partida: o celular pode ter
# ficado sem sinal num lugar que o entregador já deixou.
_POSICAO_VALE = timedelta(minutes=10)


def _partida_na_rua(rota: Rota, agora: datetime) -> Ponto | None:
    if rota.pos_lat is None or rota.pos_lng is None or rota.pos_em is None:
        return None
    if agora - rota.pos_em > _POSICAO_VALE:
        return None
    return Ponto(float(rota.pos_lat), float(rota.pos_lng))


def reordenar_paradas(rota: Rota, ids_pendentes: list, *, agora: datetime | None = None) -> Rota:
    """Nova ordem do que falta entregar, pedida pelo entregador (app) ou pela loja (painel).

    Vale na hora: as paradas já resolvidas ficam na frente, como foram; as
    pendentes seguem a lista recebida, que precisa ser exatamente o que falta.
    Na rua, trajeto e previsões partem de onde o entregador está (GPS recente)
    e de agora; ainda na loja, do envio, como no envio.
    """
    agora = agora or timezone.now()
    rota = Rota.objects.select_related('loja', 'entregador').get(pk=rota.pk)
    if rota.status not in Rota.ATIVAS:
        raise RotaInvalida('A rota já terminou.')
    paradas = list(rota.paradas.order_by('ordem').prefetch_related('pedidos'))
    pendentes = {str(p.pk): p for p in paradas if p.status == Parada.Status.PENDENTE}
    ids = [str(i) for i in (ids_pendentes or [])]
    if not ids or len(ids) != len(set(ids)) or set(ids) != set(pendentes):
        raise RotaInvalida('A rota mudou. Atualize e tente de novo.')
    novas = [pendentes[i] for i in ids]
    grupos = [sorted(p.pedidos.all(), key=lambda x: x.created_at) for p in novas]
    na_rua = rota.status == Rota.Status.EM_ANDAMENTO
    planejadas, tracado = _planejar(  # Google antes das travas
        rota.loja, grupos, rota.entregador, agora if na_rua else rota.enviada_em,
        partida=_partida_na_rua(rota, agora) if na_rua else None,
    )
    with transaction.atomic():
        atual = _rota_travada(rota.pk)
        agora_pendentes = set(atual.paradas.filter(status=Parada.Status.PENDENTE).values_list('pk', flat=True))
        if atual.status != rota.status or {str(pk) for pk in agora_pendentes} != set(ids):
            raise RotaInvalida('A rota mudou. Atualize e tente de novo.')
        feitas = list(atual.paradas.exclude(status=Parada.Status.PENDENTE).order_by('ordem'))
        for ordem, parada in enumerate(feitas, start=1):
            if parada.ordem != ordem:
                parada.ordem = ordem
                parada.save(update_fields=['ordem', 'updated_at'])
        for ordem, (parada, plano) in enumerate(zip(novas, planejadas), start=len(feitas) + 1):
            parada.ordem, parada.eta = ordem, plano['eta']
            parada.save(update_fields=['ordem', 'eta', 'updated_at'])
        atual.polyline, atual.distancia_m = tracado.polyline, tracado.distancia_m
        atual.duracao_s, atual.aproximado = tracado.duracao_s, tracado.aproximado
        atual.save(update_fields=['polyline', 'distancia_m', 'duracao_s', 'aproximado', 'updated_at'])
    return atual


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


_CANAL_NO_TEXTO = {'ifood': 'iFood', '99food': '99'}


def _cabecalho_da_marca(pedido) -> str:
    """Qual sacola é: a marca e, no iFood/99, o número que está na comanda e no app (spec §6.8)."""
    marca = marca_do_pedido(pedido)
    canal = _CANAL_NO_TEXTO.get(marca['canal'])
    return f"*{marca['nome']} · {canal} #{marca['numero_no_canal']}*" if canal else f"*{marca['nome']}*"


def texto_da_rota(rota: Rota) -> str:
    # `.all()` + ordenação aqui: aproveita o prefetch do painel (sem consulta por rota).
    paradas = sorted(rota.paradas.all(), key=lambda p: p.ordem)
    n = len(paradas)
    blocos = [f'Rota {rota.numero} · {n} entrega' + ('' if n == 1 else 's')]
    for parada in paradas:
        textos = [f'{_cabecalho_da_marca(p)}\n{texto_para_entregador(p)}'
                  for p in sorted(parada.pedidos.all(), key=lambda p: p.created_at)]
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
