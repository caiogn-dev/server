"""Ferramentas do Dex na LIGAÇÃO (agente de voz da ElevenLabs).

    POST /api/v1/whatsapp/ligacao/<slug>/inicio/    {"caller_id"}  ← webhook de início
    GET  /api/v1/whatsapp/ligacao/<slug>/cardapio/
    POST /api/v1/whatsapp/ligacao/<slug>/entrega/   {"endereco"} ou {"usar_endereco_salvo", "cliente_ref"}
    POST /api/v1/whatsapp/ligacao/<slug>/pedido/    {"telefone", "nome", "itens", "entrega", "endereco", "observacoes"}

Sem login: quem chama é a ElevenLabs, com a chave da loja no cabeçalho
`X-Dex-Chave` (o hash fica em `metadata.atendimento.ligacao_chave_sha256`).
Recusa de negócio (loja fechada, fora da área, item que acabou) volta 200 com
`ok: false` e uma frase: é o agente quem precisa ler o motivo, e erro HTTP ele
trata como falha da ferramenta. A regra toda mora em
`services/pedido_por_ligacao.py`.
"""
import logging

from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.stores.models import Store
from apps.whatsapp.services import cliente_da_ligacao
from apps.whatsapp.services import pedido_por_ligacao as ligacao

logger = logging.getLogger(__name__)


class _FerramentaDaLigacao(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        loja = Store.objects.filter(slug=kwargs.get('store_slug'), is_active=True).first()
        if loja is None or not ligacao.chave_confere(loja, request.headers.get('X-Dex-Chave', '')):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Chave da ligação inválida.')
        self.loja = loja


class CardapioDaLigacaoView(_FerramentaDaLigacao):
    def get(self, request, store_slug):
        return Response(ligacao.cardapio(self.loja))


class EntregaDaLigacaoView(_FerramentaDaLigacao):
    def post(self, request, store_slug):
        endereco = str(request.data.get('endereco') or '').strip()
        salvo = request.data.get('usar_endereco_salvo')
        if not endereco and not ligacao._sim(salvo):
            return Response({'detail': 'Informe o endereco.'}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ligacao.cotar_entrega(
            self.loja, endereco, cliente_ref=request.data.get('cliente_ref'), usar_endereco_salvo=salvo,
        ))


class InicioDaLigacaoView(_FerramentaDaLigacao):
    """Webhook de início da ElevenLabs: quem está ligando, antes de atender."""

    def post(self, request, store_slug):
        return Response(cliente_da_ligacao.inicio(self.loja, request.data))


class PedidoDaLigacaoView(_FerramentaDaLigacao):
    def post(self, request, store_slug):
        return Response(ligacao.lancar_pedido(self.loja, request.data))
