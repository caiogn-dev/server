"""API do app do entregador (spec §6.6). Prefixo /api/v1/entregador/. Só `TokenDoEntregador`."""
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.entregas.api.serializacao import rota_do_app, rotas_com_tudo
from apps.entregas.autenticacao import EhEntregador, EntrarThrottle, TokenDoEntregador
from apps.entregas.models import Parada, Rota
from apps.entregas.services.acesso import entrar_com_codigo
from apps.entregas.services.andamento import (
    ForaDeRota, iniciar_rota, marcar_entregue, marcar_nao_entregue, registrar_posicao,
)
from apps.entregas.services.fluxo import RotaInvalida
from apps.entregas.services.grupo import registros_do_entregador


class EntrarView(APIView):
    authentication_classes = []
    permission_classes = []
    throttle_classes = [EntrarThrottle]

    def post(self, request):
        achou = entrar_com_codigo(request.data.get('codigo'))
        if achou is None:
            return Response({'detail': 'Código inválido ou vencido.'}, status=400)
        entregador, token = achou
        return Response({'token': token, 'entregador': {'id': str(entregador.pk), 'nome': entregador.nome},
                         'loja': {'nome': entregador.store.name}})


class _DoEntregador(APIView):
    authentication_classes = [TokenDoEntregador]
    permission_classes = [EhEntregador]

    def registros(self, request):
        return registros_do_entregador(request.auth)

    def minhas_rotas(self, request):
        return rotas_com_tudo().filter(entregador__in=self.registros(request))

    def rota(self, request, pk) -> Rota:
        return get_object_or_404(self.minhas_rotas(request), pk=pk)

    def parada(self, request, pk) -> Parada:
        return get_object_or_404(Parada.objects.select_related('rota__loja'),
                                 pk=pk, rota__entregador__in=self.registros(request))

    def rota_do_app(self, request, pk) -> dict:
        return rota_do_app(self.rota(request, pk))


def _acao(func):
    def envolta(self, request, *args, **kwargs):
        try:
            return func(self, request, *args, **kwargs)
        except RotaInvalida as exc:
            return Response({'detail': str(exc)}, status=400)
    return envolta


class RotasView(_DoEntregador):
    def get(self, request):
        # Ativas de qualquer dia: rota esquecida aberta aparece para ser resolvida.
        rotas = self.minhas_rotas(request).filter(status__in=Rota.ATIVAS).order_by('dia', 'numero')
        return Response({'rotas': [rota_do_app(r) for r in rotas]})


class IniciarView(_DoEntregador):
    @_acao
    def post(self, request, pk):
        em_preparo = iniciar_rota(self.rota(request, pk))
        return Response({'rota': self.rota_do_app(request, pk), 'em_preparo': em_preparo})


class EntregueView(_DoEntregador):
    @_acao
    def post(self, request, pk):
        parada = self.parada(request, pk)
        marcar_entregue(parada)
        return Response({'rota': self.rota_do_app(request, parada.rota_id)})


class NaoEntregueView(_DoEntregador):
    @_acao
    def post(self, request, pk):
        parada = self.parada(request, pk)
        marcar_nao_entregue(parada, str(request.data.get('motivo') or ''))
        return Response({'rota': self.rota_do_app(request, parada.rota_id)})


class _Posicao(serializers.Serializer):
    lat = serializers.FloatField(min_value=-90, max_value=90)
    lng = serializers.FloatField(min_value=-180, max_value=180)
    precisao_m = serializers.IntegerField(min_value=0, required=False, allow_null=True)
    em = serializers.DateTimeField()


class PosicaoView(_DoEntregador):
    def post(self, request):
        dados = _Posicao(data=request.data)
        dados.is_valid(raise_exception=True)
        rota = (Rota.objects.filter(entregador__in=self.registros(request), status=Rota.Status.EM_ANDAMENTO)
                .order_by('-iniciada_em').first())
        try:
            if rota is None:
                raise ForaDeRota
            registrar_posicao(rota, **dados.validated_data)
        except ForaDeRota:
            return Response({'detail': 'Nenhuma rota em andamento.'}, status=409)
        return Response(status=204)
