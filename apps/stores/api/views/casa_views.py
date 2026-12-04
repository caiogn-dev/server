"""Sacola da casa no storefront (03/12): as marcas da sede e o checkout único."""
import logging

from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .storefront_views import CheckoutThrottle, PublicWriteThrottle, StoreCheckoutView, get_active_store

logger = logging.getLogger(__name__)


class CasaView(APIView):
    """GET — as marcas da casa desta loja (vazio quando ela não está numa)."""
    permission_classes = [AllowAny]
    throttle_classes = [PublicWriteThrottle]

    def get(self, request, store_slug):
        from apps.stores.services.sacola_da_casa import SacolaDaCasa

        loja = get_active_store(store_slug)
        lojas = SacolaDaCasa.lojas(loja)
        recebe = SacolaDaCasa.loja_que_recebe(lojas)
        return Response({
            'marcas': [
                {
                    'slug': s.slug, 'nome': s.name,
                    'descricao': (s.description or '')[:140],
                    'logo_url': s.get_logo_url() or '',
                    'capa_url': s.get_banner_url() or '',
                }
                for s in lojas
            ] if recebe else [],
            # Formas da sacola: as da loja que recebe (PIX e cartão online).
            'pagamento': SacolaDaCasa.formas(recebe),
        })


class CasaCheckoutView(StoreCheckoutView):
    """POST {partes: [{loja, sacola}], customer_*, delivery_*} — um pedido por
    marca e um PIX só, na conta da loja que recebe."""
    permission_classes = [AllowAny]
    throttle_classes = [CheckoutThrottle]

    def post(self, request, store_slug):
        from apps.stores.services.carteira_service import telefone_comprovado
        from apps.stores.services.sacola_da_casa import SacolaDaCasa, SacolaInvalida

        loja = get_active_store(store_slug)
        partes = request.data.get('partes')
        if not isinstance(partes, list) or not 1 <= len(partes) <= 10:
            return Response({'error': 'Sacola inválida.'}, status=status.HTTP_400_BAD_REQUEST)
        customer = self._extract_customer_data(request)
        metodo = request.data.get('delivery_method') or 'delivery'
        try:
            resultado = SacolaDaCasa.fechar(
                loja, partes,
                customer_data=customer,
                delivery_data=self._extract_delivery_data(request, metodo),
                notes=str(request.data.get('customer_notes') or request.data.get('notes') or '')[:500],
                telefone_verificado=telefone_comprovado(request, customer.get('phone') or ''),
                payment_method=self._resolve_payment_method(request.data.get('payment_method') or 'pix'),
                payment=self._build_payment_payload(request),
                usuario=request.user,
            )
        except (SacolaInvalida, ValueError) as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception:
            logger.exception('casa: falha no checkout em %s', loja.slug)
            return Response({'error': 'Não foi possível fechar o pedido agora. Tente de novo.'},
                            status=status.HTTP_502_BAD_GATEWAY)
        resultado['total'] = str(resultado['total'])
        for p in resultado['pedidos']:
            p['total'] = str(p['total'])
        return Response(resultado, status=status.HTTP_201_CREATED)


class CasaPagamentoView(APIView):
    """GET ?token=<access_token de um dos pedidos> — PIX e situação da casa."""
    permission_classes = [AllowAny]
    throttle_classes = [PublicWriteThrottle]

    def get(self, request, store_slug, casa_id):
        from apps.stores.services.sacola_da_casa import SacolaDaCasa

        situacao = SacolaDaCasa.situacao(str(casa_id)[:32], str(request.query_params.get('token') or ''))
        if situacao is None:
            return Response({'error': 'Pedido não encontrado.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(situacao)
