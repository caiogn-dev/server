"""Metas do mês (17/12) — do dono, por grupo, loja e marca.

GET /api/v1/stores/metas/?mes=AAAA-MM   (padrão: mês corrente)
PUT /api/v1/stores/metas/  {"mes","loja","marca","campo","valor"} → a meta do escopo
`valor` null/"" apaga o campo; meta sem nada some.
"""
from datetime import date, datetime

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.stores.services import grupo


def _mes(texto):
    try:
        return datetime.strptime(str(texto or '')[:7], '%Y-%m').date()
    except ValueError:
        return None


class MetasView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(grupo.metas_do_mes(request.user, _mes(request.query_params.get('mes'))))

    def put(self, request):
        dados = request.data
        mes: date | None = _mes(dados.get('mes'))
        if mes is None:
            return Response({'detail': 'Mês inválido.'}, status=status.HTTP_400_BAD_REQUEST)
        loja, marca = dados.get('loja') or None, dados.get('marca') or None
        try:
            grupo.salvar_meta(request.user, {'mes': mes, 'loja': loja, 'marca': marca},
                              dados.get('campo'), dados.get('valor'))
        except grupo.MetaInvalida as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        metas = grupo.metas_do_mes(request.user, mes)
        if marca:
            return Response(metas['marcas'][marca])
        if loja:
            return Response(metas['lojas'][loja])
        return Response(metas['grupo'])
