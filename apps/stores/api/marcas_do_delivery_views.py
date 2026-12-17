"""Marcas do delivery (17/12) — só o DONO da loja cadastra.

GET/POST   /api/v1/stores/marcas-do-delivery/?store=<slug>
GET        /api/v1/stores/marcas-do-delivery/sugestoes/?store=<slug>
PATCH/DEL  /api/v1/stores/marcas-do-delivery/<id>/

Loja de outro dono responde 404 (não confirma que existe); equipe da loja,
que enxerga a loja mas não é dona, recebe 403.
"""
import json

from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import user_can_access_store
from apps.stores.models import MarcaDaLoja, Store
from apps.stores.services import marcas_do_delivery as servico
from apps.stores.services.grupo import _cor_da_loja, e_dono_da_loja

CAMPOS = ('nome', 'cor', 'codigos', 'ordem')


def _do_dono(user, store):
    if e_dono_da_loja(user, store):
        return store
    if user_can_access_store(user, store):
        raise PermissionDenied('Só o dono da loja cadastra as marcas.')
    raise NotFound()


def _loja(request) -> Store:
    store = Store.objects.filter(slug=request.query_params.get('store') or '').first()
    if store is None:
        raise NotFound()
    return _do_dono(request.user, store)


def _codigos(valor) -> list:
    if isinstance(valor, (list, tuple)):
        return list(valor)
    texto = str(valor or '').strip()
    if texto.startswith('['):
        try:
            lido = json.loads(texto)
        except ValueError:
            raise servico.MarcasErro('Códigos inválidos.')
        return lido if isinstance(lido, list) else []
    return [p for p in texto.split(',')]


def _dados(request) -> dict:
    dados = {k: request.data.get(k) for k in CAMPOS if k in request.data}
    if 'codigos' in dados:
        dados['codigos'] = _codigos(dados['codigos'])
    return dados


def _erro(e) -> Response:
    return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)


class MarcasDoDeliveryView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        loja = _loja(request)
        return Response({
            'loja': {'slug': loja.slug, 'nome': loja.name, 'logo_url': loja.get_logo_url() or '',
                     'cor': _cor_da_loja(loja)},
            'marcas': servico.listar(loja),
        })

    def post(self, request):
        loja = _loja(request)
        try:
            marca = servico.aplicar(MarcaDaLoja(store=loja), _dados(request), request.FILES.get('logo'))
        except servico.MarcasErro as e:
            return _erro(e)
        return Response(servico.descrever(marca, {}, set(), {}), status=status.HTTP_201_CREATED)


class MarcaDoDeliveryView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def _marca(self, request, pk) -> MarcaDaLoja:
        marca = MarcaDaLoja.objects.select_related('store').filter(pk=pk).first()
        if marca is None:
            raise NotFound()
        _do_dono(request.user, marca.store)
        return marca

    def patch(self, request, pk):
        marca = self._marca(request, pk)
        try:
            servico.aplicar(marca, _dados(request), request.FILES.get('logo'))
        except servico.MarcasErro as e:
            return _erro(e)
        return Response(next(m for m in servico.listar(marca.store) if m['id'] == marca.pk))

    def delete(self, request, pk):
        servico.apagar(self._marca(request, pk))
        return Response(status=status.HTTP_204_NO_CONTENT)


class SugestoesDeMarcasView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(servico.sugestoes(_loja(request)))
