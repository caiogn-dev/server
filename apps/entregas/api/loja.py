"""API do lojista: fila, recomendação, rotas e turno (spec §6.6). Prefixo /api/v1/stores/{slug}/."""
import uuid
from datetime import date, timedelta

from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.response import Response

from apps.entregas.api.serializacao import pedido_resumo, rota_dict, rotas_com_tudo
from apps.entregas.models import Parada, Rota
from apps.entregas.services.acesso import gerar_codigo_app
from apps.entregas.services.adaptador import origem_da_base
from apps.entregas.services.andamento import iniciar_rota, marcar_entregue, marcar_nao_entregue
from apps.entregas.services.fila import fila_para_sair
from apps.entregas.services.fluxo import (
    RotaInvalida, cancelar_rota, editar_rota, enviar_rota, previa_da_rota, reordenar_paradas, tirar_parada,
)
from apps.entregas.services.grupo import entregadores_do_grupo, loja_base, lojas_do_grupo, registros_do_entregador
from apps.entregas.services.montagem import regra_de_pagamento
from apps.entregas.services.recomendacao import recomendar
from apps.stores.api.views.operacao_views import _DaLoja
from apps.stores.models import Entregador, StoreOrder


class _PedidoNaoEncontrado(Exception):
    pass


def _erro(texto: str, status: int = 400) -> Response:
    return Response({'detail': texto}, status=status)


def _dia(valor) -> date:
    hoje = timezone.localdate()
    return hoje + timedelta(days=1) if valor == 'amanha' else hoje


class _DaCasa(_DaLoja):
    """A página Entregas é sempre a casa inteira, a partir da loja-base."""

    def base(self, request, store_slug):
        return loja_base(self.loja(request, store_slug))

    def rota(self, base, pk) -> Rota:
        return get_object_or_404(rotas_com_tudo(), pk=pk, loja=base)

    def rota_dict(self, base, pk) -> dict:
        return rota_dict(self.rota(base, pk), origem_da_base(base))

    def parada(self, base, pk) -> Parada:
        return get_object_or_404(Parada.objects.select_related('rota__loja', 'rota__entregador'),
                                 pk=pk, rota__loja=base)

    def entregador(self, base, pk) -> Entregador:
        return get_object_or_404(Entregador, pk=pk, store__in=lojas_do_grupo(base))

    def grupos(self, base, paradas) -> list[list[StoreOrder]]:
        if not isinstance(paradas, list) or not all(isinstance(g, list) for g in paradas):
            raise RotaInvalida('Monte pelo menos uma parada.')
        ids = [str(i) for grupo in paradas for i in grupo]
        try:
            [uuid.UUID(i) for i in ids]
        except ValueError:
            raise _PedidoNaoEncontrado
        achados = {str(p.pk): p for p in StoreOrder.objects.filter(
            pk__in=ids, store__in=lojas_do_grupo(base)).select_related('store')}
        if len(achados) != len(set(ids)):
            raise _PedidoNaoEncontrado
        return [[achados[str(i)] for i in grupo] for grupo in paradas]


def _acao(func):
    """RotaInvalida → 400 com a frase; pedido fora da casa → 400 'Pedido não encontrado.'."""
    def envolta(self, request, *args, **kwargs):
        try:
            return func(self, request, *args, **kwargs)
        except RotaInvalida as exc:
            return _erro(str(exc))
        except _PedidoNaoEncontrado:
            return _erro('Pedido não encontrado.')
    return envolta


class EntregasView(_DaCasa):
    def get(self, request, store_slug):
        base = self.base(request, store_slug)
        dia = _dia(request.query_params.get('dia'))
        origem = origem_da_base(base)
        fila, pelo_app = fila_para_sair(base, dia)
        do_dia = Q(dia=dia)
        if dia == timezone.localdate():
            # Rota esquecida aberta (celular morreu) aparece para ser resolvida ou cancelada.
            do_dia |= Q(dia__lt=dia, status__in=Rota.ATIVAS)
        rotas = (rotas_com_tudo().filter(do_dia, loja=base).exclude(status=Rota.Status.CANCELADA)
                 .order_by('dia', 'numero'))
        ocupados = set(Rota.objects.filter(loja=base, status__in=Rota.ATIVAS).values_list('entregador_id', flat=True))
        entregadores = [{
            'id': str(e.pk), 'nome': e.nome, 'telefone': e.telefone, 'no_turno': e.no_turno,
            'ocupado': any(r.pk in ocupados for r in registros_do_entregador(e)),
            'app_ultimo_acesso': e.app_ultimo_acesso.isoformat() if e.app_ultimo_acesso else None,
        } for e in entregadores_do_grupo(base)]
        return Response({
            'dia': dia.isoformat(),
            'pode_enviar': dia == timezone.localdate(),
            'loja_base': {'slug': base.slug, 'nome': base.name,
                          'lat': origem.lat if origem else None, 'lng': origem.lng if origem else None},
            'fila': [pedido_resumo(p, origem) for p in fila],
            'levados_pelo_app': pelo_app,
            'entregadores': entregadores,
            'rotas': [rota_dict(r, origem) for r in rotas],
            'recomendacao': recomendar(base, dia),
        })


class RepasseView(_DaCasa):
    """Quanto o entregador da casa recebe por parada — o painel compara com o
    preço da entrega (22/12: Cê cobrava base R$ 7 e pagava R$ 8). Loja sem
    entregador próprio não tem repasse."""

    def get(self, request, store_slug):
        base = self.base(request, store_slug)
        if not entregadores_do_grupo(base):
            return Response({'repasse': None})
        return Response({'repasse': regra_de_pagamento(base.metadata)})


class RecomendarView(_DaCasa):
    def post(self, request, store_slug):
        base = self.base(request, store_slug)
        return Response(recomendar(base, _dia(request.data.get('dia')), forcar=True))


class PreviaView(_DaCasa):
    @_acao
    def post(self, request, store_slug):
        base = self.base(request, store_slug)
        return Response(previa_da_rota(base, self.grupos(base, request.data.get('paradas'))))


class RotasView(_DaCasa):
    @_acao
    def post(self, request, store_slug):
        base = self.base(request, store_slug)
        entregador = self.entregador(base, request.data.get('entregador'))
        rota = enviar_rota(base, entregador, self.grupos(base, request.data.get('paradas')), por=request.user)
        return Response(self.rota_dict(base, rota.pk), status=201)


class RotaView(_DaCasa):
    @_acao
    def patch(self, request, store_slug, pk):
        base = self.base(request, store_slug)
        rota = self.rota(base, pk)
        entregador = self.entregador(base, request.data['entregador']) if request.data.get('entregador') else None
        paradas = self.grupos(base, request.data['paradas']) if 'paradas' in request.data else None
        editar_rota(rota, entregador=entregador, paradas=paradas)
        return Response(self.rota_dict(base, pk))


class OrdemDaRotaView(_DaCasa):
    """POST {paradas: [ids do que falta, na ordem nova]} — vale para rota enviada ou na rua."""

    @_acao
    def post(self, request, store_slug, pk):
        base = self.base(request, store_slug)
        reordenar_paradas(self.rota(base, pk), request.data.get('paradas') or [])
        return Response(self.rota_dict(base, pk))


class CancelarRotaView(_DaCasa):
    @_acao
    def post(self, request, store_slug, pk):
        base = self.base(request, store_slug)
        cancelar_rota(self.rota(base, pk))
        return Response(self.rota_dict(base, pk))


class IniciarRotaView(_DaCasa):
    @_acao
    def post(self, request, store_slug, pk):
        base = self.base(request, store_slug)
        em_preparo = iniciar_rota(self.rota(base, pk))
        return Response({'rota': self.rota_dict(base, pk), 'em_preparo': em_preparo})


class ParadaView(_DaCasa):
    @_acao
    def delete(self, request, store_slug, pk):
        tirar_parada(self.parada(self.base(request, store_slug), pk))
        return Response(status=204)


class ParadaEntregueView(_DaCasa):
    @_acao
    def post(self, request, store_slug, pk):
        base = self.base(request, store_slug)
        parada = self.parada(base, pk)
        marcar_entregue(parada)
        return Response(self.rota_dict(base, parada.rota_id))


class ParadaNaoEntregueView(_DaCasa):
    @_acao
    def post(self, request, store_slug, pk):
        base = self.base(request, store_slug)
        parada = self.parada(base, pk)
        marcar_nao_entregue(parada, str(request.data.get('motivo') or ''))
        return Response(self.rota_dict(base, parada.rota_id))


class TurnoView(_DaCasa):
    def post(self, request, store_slug, pk):
        base = self.base(request, store_slug)
        entregador = self.entregador(base, pk)
        no_turno = request.data.get('no_turno')
        if not isinstance(no_turno, bool):
            return _erro('Informe se está no turno.')
        entregador.no_turno = no_turno
        entregador.save(update_fields=['no_turno', 'updated_at'])
        return Response({'id': str(entregador.pk), 'nome': entregador.nome, 'no_turno': entregador.no_turno})


class CodigoAppView(_DaCasa):
    """Código de 6 dígitos para o entregador entrar no app (vale 30 min, uma vez)."""

    def post(self, request, store_slug, pk):
        entregador = self.entregador(self.base(request, store_slug), pk)
        if not entregador.is_active:
            return _erro('Entregador desligado.')
        codigo, expira = gerar_codigo_app(entregador)
        return Response({'codigo': codigo, 'expira_em': expira.isoformat()})
