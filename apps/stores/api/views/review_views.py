"""Avaliação de pedido — endpoint público via access_token + listagem do lojista."""
from rest_framework import permissions, serializers, status
from rest_framework.generics import ListAPIView
from rest_framework.response import Response
from decimal import Decimal, ROUND_HALF_UP

from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from django.db import transaction
from django.db.models import Avg, Count, Q
from django.http import Http404
from apps.core.permissions import user_can_access_store
from apps.stores.models import Store, StoreOrder, StoreProductReview, StoreReview
from .base import IsStoreOwnerOrStaff

# Pedido só pode ser avaliado depois de chegar ao cliente
REVIEWABLE_STATUSES = ('delivered', 'completed')


class StoreProductReviewItemSerializer(serializers.ModelSerializer):
    """Nota individual de um produto do pedido (mockup 'avaliações por produto')."""

    # O painel desenha "Salada Camarão 3★" em cada avaliação: com só o id do
    # produto, os pratos nunca apareciam (21/12).
    product_name = serializers.CharField(source='product.name', read_only=True)

    class Meta:
        model = StoreProductReview
        fields = ['product', 'product_name', 'rating']


class StoreReviewSerializer(serializers.ModelSerializer):
    order_number = serializers.CharField(source='order.order_number', read_only=True)
    items = StoreProductReviewItemSerializer(many=True, required=False)

    class Meta:
        model = StoreReview
        fields = [
            'id', 'order', 'order_number', 'rating', 'comment',
            'rating_comida', 'rating_entrega', 'rating_atendimento',
            'customer_name', 'is_public', 'created_at', 'items',
        ]
        read_only_fields = ['id', 'order', 'is_public', 'created_at']
        extra_kwargs = {
            # A nota geral deixa de ser obrigatória no payload: quem responde
            # só os pilares tem a geral DERIVADA deles (validate). Continua
            # obrigatória no banco — a média da loja depende dela.
            'rating': {'required': False},
        }

    PILARES = ('rating_comida', 'rating_entrega', 'rating_atendimento')

    def validate(self, attrs):
        pilares = [attrs.get(campo) for campo in self.PILARES]
        informados = [n for n in pilares if n is not None]

        if attrs.get('rating') is None:
            if not informados:
                # Comentário sem nota nenhuma não vira avaliação: a média da
                # loja é justamente o que esta tela alimenta.
                raise serializers.ValidationError(
                    {'rating': 'Dê ao menos uma nota — geral ou por item avaliado.'}
                )
            # Arredonda para CIMA no meio (4,5 → 5): para baixo puniria uma
            # avaliação que o cliente deu como boa.
            media = sum(informados) / len(informados)
            attrs['rating'] = int(Decimal(str(media)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))

        return attrs


class _ReviewWriteThrottle(AnonRateThrottle):
    scope = 'review_create'
    rate = '10/hour'


class OrderReviewByTokenView(APIView):
    """GET/POST /api/v1/stores/orders/by-token/{access_token}/review/ (AllowAny)."""

    permission_classes = [permissions.AllowAny]
    throttle_classes = [_ReviewWriteThrottle]

    def _get_order(self, access_token):
        try:
            return StoreOrder.objects.select_related('store').get(access_token=access_token)
        except StoreOrder.DoesNotExist:
            return None

    def get(self, request, access_token):
        order = self._get_order(access_token)
        if not order:
            return Response({'detail': 'Pedido não encontrado.'}, status=status.HTTP_404_NOT_FOUND)
        review = getattr(order, 'review', None)
        if not review:
            return Response({'detail': 'Pedido ainda não avaliado.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(StoreReviewSerializer(review).data)

    def post(self, request, access_token):
        order = self._get_order(access_token)
        if not order:
            return Response({'detail': 'Pedido não encontrado.'}, status=status.HTTP_404_NOT_FOUND)

        if order.status not in REVIEWABLE_STATUSES:
            return Response(
                {'detail': 'O pedido só pode ser avaliado após a entrega.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if hasattr(order, 'review'):
            return Response(
                {'detail': 'Este pedido já foi avaliado.'},
                status=status.HTTP_409_CONFLICT,
            )

        # Retirada no balcão não tem o que avaliar em "entrega". A checagem
        # mora aqui, e não no serializer, porque depende do PEDIDO — que o
        # serializer não conhece. Aceitar a nota produziria média inventada num
        # pilar que existe para orientar decisão (contratar entregador ou não).
        if (
            order.delivery_method == StoreOrder.DeliveryMethod.PICKUP
            and request.data.get('rating_entrega') is not None
        ):
            return Response(
                {'rating_entrega': 'Este pedido foi retirado no balcão — não há entrega para avaliar.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = StoreReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Notas por produto: só itens que realmente estão no pedido, sem repetição.
        items = serializer.validated_data.pop('items', [])
        order_product_ids = {
            pid for pid in order.items.values_list('product_id', flat=True) if pid
        }
        seen = set()
        for item in items:
            pid = item['product'].id
            if pid in seen:
                return Response(
                    {'detail': 'Produto repetido na avaliação.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            seen.add(pid)
            if pid not in order_product_ids:
                return Response(
                    {'detail': 'Só é possível avaliar produtos deste pedido.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        with transaction.atomic():
            review = serializer.save(store=order.store, order=order)
            StoreProductReview.objects.bulk_create([
                StoreProductReview(review=review, product=item['product'], rating=item['rating'])
                for item in items
            ])
        return Response(StoreReviewSerializer(review).data, status=status.HTTP_201_CREATED)


# Segmentos do NPS na régua de 1 a 5 estrelas (Onda 2, 21/12): 5 promove,
# 4 é neutro, 1 a 3 detrata. Uma fonte só para o filtro da lista e o resumo.
SEGMENTOS_DO_NPS = {
    'promotores': Q(rating=5),
    'neutros': Q(rating=4),
    'detratores': Q(rating__lte=3),
}
# Comentário só de espaço não é comentário.
COM_COMENTARIO = Q(comment__regex=r'\S')


def _loja_do_lojista(request, store_slug):
    store = Store.objects.filter(slug=store_slug).first()
    if not store or not user_can_access_store(request.user, store):
        # 404 para não revelar se a loja existe (info-hiding, mesmo padrão das cash views).
        # IsStoreOwnerOrStaff.has_permission() não verifica ownership quando o kwarg é
        # store_slug em vez de store_pk, portanto o gate precisa ser explícito aqui.
        raise Http404
    return store


class StoreReviewListView(ListAPIView):
    """GET /api/v1/stores/{store_slug}/reviews/ — listagem autenticada do lojista.

    Filtros: ``rating`` (estrela exata), ``segmento`` (promotores, neutros,
    detratores) e ``com_comentario=1``.
    """

    serializer_class = StoreReviewSerializer
    permission_classes = [permissions.IsAuthenticated, IsStoreOwnerOrStaff]

    def get_queryset(self):
        store = _loja_do_lojista(self.request, self.kwargs['store_slug'])
        qs = (
            StoreReview.objects.filter(store=store)
            .select_related('order')
            .prefetch_related('items__product')
        )
        params = self.request.query_params
        rating = params.get('rating')
        if rating:
            qs = qs.filter(rating=rating)
        segmento = SEGMENTOS_DO_NPS.get(params.get('segmento') or '')
        if segmento is not None:
            qs = qs.filter(segmento)
        if params.get('com_comentario') in ('1', 'true'):
            qs = qs.filter(COM_COMENTARIO)
        return qs


class StoreReviewResumoView(APIView):
    """GET /api/v1/stores/{store_slug}/reviews/resumo/ — os números da tela.

    Sem a trava do plano Pro: era o relatório ``reviews`` do BI que dava esses
    números, e loja fora do Pro recebia 403 e a tela de Avaliações inteira
    virava erro. Contar as próprias avaliações não é relatório avançado.
    """

    permission_classes = [permissions.IsAuthenticated, IsStoreOwnerOrStaff]

    def get(self, request, store_slug):
        store = _loja_do_lojista(request, store_slug)
        avaliacoes = StoreReview.objects.filter(store=store)
        numeros = avaliacoes.aggregate(
            total=Count('id'),
            media=Avg('rating'),
            com_comentario=Count('id', filter=COM_COMENTARIO),
            **{seg: Count('id', filter=q) for seg, q in SEGMENTOS_DO_NPS.items()},
            **{f'nota_{n}': Count('id', filter=Q(rating=n)) for n in range(1, 6)},
        )
        total = numeros['total']
        nps = None
        if total:
            bruto = Decimal(numeros['promotores'] - numeros['detratores']) * 100 / total
            # Meio para cima, como a média dos pilares: 12,5 vira 13.
            nps = int(bruto.quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        media = numeros['media']
        return Response({
            'total': total,
            # `None` sem avaliação: "0,0" seria uma nota péssima inventada.
            'media': round(float(media), 2) if media is not None else None,
            'nps': nps,
            'promotores': numeros['promotores'],
            'neutros': numeros['neutros'],
            'detratores': numeros['detratores'],
            'com_comentario': numeros['com_comentario'],
            'por_nota': {str(n): numeros[f'nota_{n}'] for n in range(5, 0, -1)},
        })
