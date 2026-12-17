"""GET /api/v1/stores/grupo/numeros/ — as lojas do dono somadas (17/12).

Query: `lojas=slug,slug` (vazio = todas), `marcas_fora=marca:1,loja:ce`,
`period=mes|hoje|ontem|7d|30d|90d|1y` (padrão `mes`) ou `start_date`/`end_date`.
Só lojas de que o usuário é DONO; slug alheio é ignorado.
"""
from datetime import datetime

from django.core.cache import cache
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.stores import metrics
from apps.stores.services import grupo

JANELAS = {
    'mes': metrics.mes_corrente,
    'hoje': metrics.hoje,
    'ontem': metrics.ontem,
    '7d': lambda: metrics.ultimos_dias(7),
    '30d': lambda: metrics.ultimos_dias(30),
    '90d': lambda: metrics.ultimos_dias(90),
    '1y': lambda: metrics.ultimos_dias(365),
}


def janela_do_pedido(params) -> metrics.Janela:
    inicio, fim = params.get('start_date'), params.get('end_date')
    if inicio and fim:
        try:
            return metrics.de_datas(datetime.strptime(inicio, '%Y-%m-%d').date(),
                                    datetime.strptime(fim, '%Y-%m-%d').date())
        except ValueError:
            pass
    return JANELAS.get(params.get('period') or 'mes', JANELAS['mes'])()


def _lista(valor) -> list:
    return [p.strip() for p in str(valor or '').split(',') if p.strip()]


class NumerosDoGrupoView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        janela = janela_do_pedido(request.query_params)
        lojas = sorted(_lista(request.query_params.get('lojas')))
        fora = sorted(_lista(request.query_params.get('marcas_fora')))
        chave = grupo.chave_do_cache(request.user.id, 'numeros', ','.join(lojas), ','.join(fora),
                                     janela.inicio, janela.fim)
        dados = cache.get(chave)
        if dados is None:
            dados = grupo.numeros_do_grupo(request.user, lojas, janela, marcas_fora=fora)
            cache.set(chave, dados, grupo.CACHE_SEGUNDOS)
        return Response(dados)
