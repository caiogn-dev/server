"""API do app do entregador (spec §6.6). Prefixo /api/v1/entregador/. Só `TokenDoEntregador`."""
import logging

from django.core.cache import cache
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.entregas.api.serializacao import rota_do_app, rotas_com_tudo
from apps.entregas.autenticacao import EhEntregador, EntrarThrottle, TokenDoEntregador
from apps.entregas.models import Parada, Rota
from apps.entregas.regras import ERROS_DE_CODIGO_POR_MINUTO
from apps.entregas.services.acesso import entrar_com_codigo
from apps.entregas.services.andamento import (
    ForaDeRota, Longe, iniciar_rota, marcar_entregue, marcar_nao_entregue, registrar_posicao,
)
from apps.entregas.services.chegada import avisar_se_chegando
from apps.entregas.services.fluxo import RotaInvalida, reordenar_paradas
from apps.entregas.services.ganhos import ganhos_do_entregador
from apps.entregas.services import desvio, pelo_whatsapp
from apps.entregas.services.grupo import registros_do_entregador

logger = logging.getLogger(__name__)


_ERROS_KEY = 'entregas:entrar:erros'


class EntrarView(APIView):
    authentication_classes = []
    permission_classes = []
    throttle_classes = [EntrarThrottle]

    def post(self, request):
        # Teto global de erros: trocar de IP não dá mais chutes (código de 6 dígitos, 30 min).
        if (cache.get(_ERROS_KEY) or 0) >= ERROS_DE_CODIGO_POR_MINUTO:
            return Response({'detail': 'Muitas tentativas. Espere um minuto.'}, status=429)
        achou = entrar_com_codigo(request.data.get('codigo'))
        if achou is None:
            cache.add(_ERROS_KEY, 0, 60)
            try:
                cache.incr(_ERROS_KEY)
            except ValueError:  # venceu entre o add e o incr
                cache.set(_ERROS_KEY, 1, 60)
            return Response({'detail': 'Código inválido ou vencido.'}, status=400)
        entregador, token = achou
        return Response({'token': token, 'entregador': {'id': str(entregador.pk), 'nome': entregador.nome},
                         'loja': {'nome': entregador.store.name}})


def _sessao(entregador, token) -> dict:
    return {'token': token, 'entregador': {'id': str(entregador.pk), 'nome': entregador.nome},
            'loja': {'nome': entregador.store.name}}


_NAO_CADASTRADO = 'Esse número não está cadastrado como entregador. Peça para a loja cadastrar o seu WhatsApp.'


class _PeloWhatsApp(APIView):
    authentication_classes = []
    permission_classes = []
    throttle_classes = [EntrarThrottle]

    def erro(self, exc):
        if isinstance(exc, pelo_whatsapp.NumeroInvalido):
            return Response({'detail': 'Digite o seu WhatsApp com DDD.'}, status=400)
        if isinstance(exc, pelo_whatsapp.NaoCadastrado):
            return Response({'detail': _NAO_CADASTRADO}, status=404)
        if isinstance(exc, pelo_whatsapp.Espere):
            return Response({'detail': str(exc), 'retry_after': exc.segundos}, status=429)
        if isinstance(exc, pelo_whatsapp.EnvioFalhou):
            return Response({'detail': 'Não deu para enviar pelo WhatsApp agora. Peça um código da loja.'}, status=503)
        return Response({'detail': str(exc)}, status=400)


class WhatsAppEnviarView(_PeloWhatsApp):
    """Manda o código para o WhatsApp do entregador cadastrado."""

    def post(self, request):
        try:
            pelo_whatsapp.enviar_codigo(request.data.get('telefone'))
        except (pelo_whatsapp.NumeroInvalido, pelo_whatsapp.NaoCadastrado, pelo_whatsapp.Espere,
                pelo_whatsapp.EnvioFalhou) as exc:
            return self.erro(exc)
        return Response({'enviado': True})


class WhatsAppEntrarView(_PeloWhatsApp):
    def post(self, request):
        try:
            entregador, token = pelo_whatsapp.entrar(request.data.get('telefone'), request.data.get('codigo'))
        except (pelo_whatsapp.NumeroInvalido, pelo_whatsapp.NaoCadastrado, pelo_whatsapp.CodigoRecusado) as exc:
            return self.erro(exc)
        return Response(_sessao(entregador, token))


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


class GanhosView(_DoEntregador):
    """Hoje, semana, mês e os últimos dias: o frete das entregas dele."""

    def get(self, request):
        return Response(ganhos_do_entregador(self.registros(request)))


class IniciarView(_DoEntregador):
    @_acao
    def post(self, request, pk):
        em_preparo = iniciar_rota(self.rota(request, pk))
        return Response({'rota': self.rota_do_app(request, pk), 'em_preparo': em_preparo})


class OrdemView(_DoEntregador):
    """POST {paradas: [ids do que falta, na ordem nova]} — o entregador decide a ordem."""

    @_acao
    def post(self, request, pk):
        reordenar_paradas(self.rota(request, pk), request.data.get('paradas') or [])
        return Response({'rota': self.rota_do_app(request, pk)})


class EntregueView(_DoEntregador):
    @_acao
    def post(self, request, pk):
        parada = self.parada(request, pk)
        mesmo_longe = str(request.data.get('mesmo_longe', '')).lower() in ('1', 'true', 'sim')
        try:
            marcar_entregue(parada, conferir_distancia=not mesmo_longe)
        except Longe as longe:
            # O app pergunta "Entregou mesmo assim?" e reenvia com mesmo_longe.
            return Response({'detail': str(longe), 'codigo': 'longe', 'distancia_m': longe.distancia_m},
                            status=409)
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
            gravou = registrar_posicao(rota, **dados.validated_data)
        except ForaDeRota:
            return Response({'detail': 'Nenhuma rota em andamento.'}, status=409)
        if gravou:
            try:
                avisar_se_chegando(rota)
            except Exception:  # noqa: BLE001 — o aviso nunca derruba o GPS
                logger.exception('[chegando] rota %s', rota.pk)
            try:
                desvio.reagir_a_posicao(rota)
            except Exception:  # noqa: BLE001 — a detecção de desvio também não
                logger.exception('[desvio] rota %s', rota.pk)
        return Response(status=204)
