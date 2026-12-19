"""
Store management API views.
"""
import datetime
import logging
import uuid as uuid_module
from rest_framework import viewsets, status, permissions
from rest_framework.decorators import action
from rest_framework.response import Response
from django.shortcuts import get_object_or_404
from django.utils import timezone

from django.db.models import Subquery, OuterRef, Count, Avg, IntegerField, FloatField
from django.db.models.functions import Coalesce
from apps.public_api.bio import AUTO_TITLES
from apps.stores import billing
from apps.stores.models import (
    Store, StoreIntegration, StoreWebhook, StoreReview, StoreProduct, StoreOrder,
    BioClickStat, StoreBioLink,
)
from apps.stores.services import store_service, webhook_service
from apps.core.permissions import accessible_store_ids

BIO_ANALYTICS_UPGRADE_MSG = (
    'Estatísticas do Link na Bio são exclusivas dos planos Pro e Premium. '
    'Faça upgrade do plano.'
)


def _count_sq(model, **filters):
    """Subquery de COUNT por loja (isolada — não cria JOIN cartesiano)."""
    return Coalesce(
        Subquery(
            model.objects.filter(store=OuterRef('pk'), **filters)
            .order_by().values('store').annotate(c=Count('*')).values('c')[:1],
            output_field=IntegerField(),
        ),
        0,
    )


def _annotate_store_counts(qs):
    """Anota os 5 contadores do StoreSerializer (anno_*) numa query só."""
    return qs.annotate(
        anno_reviews_count=_count_sq(StoreReview, is_public=True),
        anno_integrations_count=_count_sq(StoreIntegration, is_active=True),
        anno_products_count=_count_sq(StoreProduct, status='active'),
        anno_orders_count=_count_sq(StoreOrder),
        anno_avg_rating=Subquery(
            StoreReview.objects.filter(store=OuterRef('pk'), is_public=True)
            .order_by().values('store').annotate(a=Avg('rating')).values('a')[:1],
            output_field=FloatField(),
        ),
    )
from ..serializers import (
    StoreSerializer, StoreCreateSerializer,
    StoreIntegrationSerializer, StoreIntegrationCreateSerializer,
    StoreWebhookSerializer,
    StoreStatsSerializer, StoreMetaTrackingSerializer,
)
from .base import IsStoreOwnerOrStaff

logger = logging.getLogger(__name__)


class StoreViewSet(viewsets.ModelViewSet):
    """ViewSet for managing stores."""
    
    permission_classes = [permissions.IsAuthenticated, IsStoreOwnerOrStaff]
    lookup_field = 'pk'
    
    def get_queryset(self):
        user = self.request.user
        # Sem atalho de superuser: accessible_store_ids é a fonte única e só
        # devolve loja com vínculo. Ver test_superuser_nao_ve_loja_de_cliente.
        qs = Store.objects.filter(id__in=accessible_store_ids(user))
        # O StoreSerializer lê banners, whatsapp_account e automation_profile
        # de cada loja: sem isto eram 1+ query por loja na listagem.
        qs = qs.select_related(
            'whatsapp_account', 'automation_profile',
        ).prefetch_related('banners')
        return _annotate_store_counts(qs)
    
    def get_object(self):
        """Override to support both UUID and slug lookups."""
        queryset = self.filter_queryset(self.get_queryset())
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        lookup_value = self.kwargs[lookup_url_kwarg]
        
        try:
            uuid_module.UUID(lookup_value)
            filter_kwargs = {'pk': lookup_value}
        except (ValueError, AttributeError):
            filter_kwargs = {'slug': lookup_value}
        
        obj = get_object_or_404(queryset, **filter_kwargs)
        self.check_object_permissions(self.request, obj)
        return obj
    
    def get_serializer_class(self):
        if self.action == 'create':
            return StoreCreateSerializer
        return StoreSerializer
    
    def perform_create(self, serializer):
        serializer.save(owner=self.request.user)
    
    @action(detail=True, methods=['get', 'post'], url_path='banners')
    def banners(self, request, pk=None):
        """GET lista; POST sobe UMA imagem (multipart `image`). Máximo 3.

        O teto é do servidor, não da tela: um painel antigo ou uma chamada
        direta não pode transformar o topo do cardápio numa parede de anúncio.
        """
        from apps.core.utils import build_absolute_media_url
        from apps.stores.models import MAXIMO_DE_BANNERS, StoreBanner

        store = self.get_object()
        if request.method == 'POST':
            imagem = request.FILES.get('image')
            if not imagem:
                return Response({'error': 'Envie a imagem no campo "image".'},
                                status=status.HTTP_400_BAD_REQUEST)
            if store.banners.count() >= MAXIMO_DE_BANNERS:
                return Response(
                    {'error': f'O cardápio aceita até {MAXIMO_DE_BANNERS} banners. '
                              'Apague um para subir outro.'},
                    status=status.HTTP_400_BAD_REQUEST)
            banner = StoreBanner(store=store, image=imagem,
                                 position=store.banners.count())
            try:
                banner.full_clean()
            except Exception as erro:
                mensagens = getattr(erro, 'message_dict', {}).get('image') or ['Imagem inválida.']
                return Response({'error': mensagens[0]}, status=status.HTTP_400_BAD_REQUEST)
            banner.save()
            return Response({'id': str(banner.id),
                             'url': build_absolute_media_url(banner.image.url),
                             'position': banner.position},
                            status=status.HTTP_201_CREATED)

        return Response([
            {'id': str(b.id), 'url': build_absolute_media_url(b.image.url), 'position': b.position}
            for b in store.banners.all()
        ])

    @action(detail=True, methods=['delete'], url_path=r'banners/(?P<banner_id>[^/.]+)')
    def apagar_banner(self, request, pk=None, banner_id=None):
        """Apaga um banner e reenumera as posições, sem buraco na ordem."""
        store = self.get_object()
        banner = store.banners.filter(id=banner_id).first()
        if banner is None:
            return Response({'error': 'Banner não encontrado.'}, status=status.HTTP_404_NOT_FOUND)
        banner.image.delete(save=False)
        banner.delete()
        for posicao, restante in enumerate(store.banners.order_by('position', 'created_at')):
            if restante.position != posicao:
                restante.position = posicao
                restante.save(update_fields=['position'])
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['get'])
    def stats(self, request, pk=None):
        """Get store statistics."""
        store = self.get_object()
        stats = store_service.get_store_stats(store)
        return Response(StoreStatsSerializer(stats).data)
    
    @action(detail=True, methods=['post'])
    def toggle_status(self, request, pk=None):
        """Toggle store active/inactive status."""
        store = self.get_object()
        if store.status == 'active':
            store.status = 'inactive'
        else:
            store.status = 'active'
        store.save(update_fields=['status', 'updated_at'])
        return Response({'status': store.status})

    @action(detail=True, methods=['post'])
    def activate(self, request, pk=None):
        """Explicitly activate a store."""
        store = self.get_object()
        store.status = 'active'
        store.save(update_fields=['status', 'updated_at'])
        return Response({'status': store.status})

    @action(detail=True, methods=['post'])
    def deactivate(self, request, pk=None):
        """Explicitly deactivate a store."""
        store = self.get_object()
        store.status = 'inactive'
        store.save(update_fields=['status', 'updated_at'])
        return Response({'status': store.status})

    @action(detail=True, methods=['get', 'patch'], url_path='meta-tracking')
    def meta_tracking(self, request, pk=None):
        store = self.get_object()
        if request.method == 'PATCH':
            serializer = StoreMetaTrackingSerializer(store, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            serializer.save()
        return Response(StoreMetaTrackingSerializer(store).data)

    @action(detail=True, methods=['get', 'patch'], url_path='formas-de-pagamento')
    def formas_de_pagamento(self, request, pk=None):
        """Formas que o cardápio pode oferecer, com o interruptor do lojista.

        `disponivel`: há gateway/config para ela (sem isso não há o que ligar).
        `ligada`: o lojista não desligou. PATCH {"desligadas": [...]}.
        """
        from apps.stores.api.views.storefront_views import build_store_payment_config
        from apps.stores.formas_de_pagamento import (
            CHAVE_FORMAS_DESLIGADAS, FORMAS_DO_CARDAPIO, formas_desligadas,
        )

        store = self.get_object()
        conhecidas = [m for m, _ in FORMAS_DO_CARDAPIO]
        if request.method == 'PATCH':
            valores = request.data.get('desligadas')
            if not isinstance(valores, list) or any(v not in conhecidas for v in valores):
                return Response(
                    {'desligadas': f'Use só: {", ".join(conhecidas)}.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            metadata = dict(store.metadata or {})
            if valores:
                metadata[CHAVE_FORMAS_DESLIGADAS] = [m for m in conhecidas if m in valores]
            else:
                metadata.pop(CHAVE_FORMAS_DESLIGADAS, None)
            store.metadata = metadata
            store.save(update_fields=['metadata', 'updated_at'])

        possiveis = set(build_store_payment_config(store, aplicar_desligadas=False)['enabled_methods'])
        desligadas = formas_desligadas(store)
        return Response({'formas': [
            {'metodo': m, 'rotulo': r, 'disponivel': m in possiveis, 'ligada': m not in desligadas}
            for m, r in FORMAS_DO_CARDAPIO
        ]})

    @action(detail=True, methods=['get', 'patch'], url_path='fiscal-config')
    def fiscal_config(self, request, pk=None):
        """Configuração de NFC-e da loja — opt-in, uma loja por vez."""
        from apps.fiscal.serializers import ConfigFiscalSerializer, aplicar_config
        from apps.fiscal.services import get_fiscal_config

        store = self.get_object()
        config = get_fiscal_config(store)
        if request.method == 'PATCH':
            serializer = ConfigFiscalSerializer(instance=config, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            config = aplicar_config(store, serializer.validated_data)
        return Response(ConfigFiscalSerializer().to_representation(config))

    @action(detail=True, methods=['get'], url_path='bio-stats')
    def bio_stats(self, request, pk=None):
        """Estatísticas do Link na Bio (page views + cliques por link) — gated por plano."""
        store = self.get_object()
        if not billing.plan_allows(store, 'bio_analytics'):
            return Response({'detail': BIO_ANALYTICS_UPGRADE_MSG}, status=status.HTTP_403_FORBIDDEN)

        try:
            days = min(max(int(request.query_params.get('days', 30)), 1), 90)
        except (TypeError, ValueError):
            days = 30

        since = timezone.localdate() - datetime.timedelta(days=days - 1)
        stats = BioClickStat.objects.filter(store=store, date__gte=since)
        views = stats.filter(link_key='page:view').order_by('date')
        series = [{'date': s.date.isoformat(), 'views': s.clicks} for s in views]

        link_totals = {}
        for s in stats.exclude(link_key='page:view'):
            link_totals[s.link_key] = link_totals.get(s.link_key, 0) + s.clicks

        custom_titles = {
            f'custom:{l.id}': l.title for l in StoreBioLink.objects.filter(store=store)
        }
        links = []
        for key, total in sorted(link_totals.items(), key=lambda kv: -kv[1]):
            if key.startswith('auto:'):
                title = AUTO_TITLES.get(key.split(':', 1)[1], key)
            else:
                title = custom_titles.get(key, key)
            links.append({'key': key, 'title': title, 'total': total})

        return Response({
            'days': days,
            'page_views': {'total': sum(s.clicks for s in views), 'series': series},
            'links': links,
        })

    @action(detail=True, methods=['post'], url_path='sync_pastita')
    def sync_pastita(self, request, pk=None):
        """Sync Pastita template catalog into the target store."""
        store = self.get_object()
        result = store_service.sync_pastita_to_store(store)
        return Response({
            'message': 'Sincronizacao concluida com sucesso',
            'synced': {
                'products': result.get('products_synced', 0),
                'categories': result.get('categories_synced', 0),
            },
            'source_store': result.get('source_store'),
        })


class StoreIntegrationViewSet(viewsets.ModelViewSet):
    """ViewSet for managing store integrations."""
    
    permission_classes = [permissions.IsAuthenticated, IsStoreOwnerOrStaff]
    
    def get_queryset(self):
        store_id = self.kwargs.get('store_pk')
        if store_id:
            return StoreIntegration.objects.filter(store_id=store_id)
        
        user = self.request.user
        # is_staff NÃO concede acesso cross-tenant; accessible_store_ids já trata superuser.
        store_ids = accessible_store_ids(user)
        return StoreIntegration.objects.filter(store_id__in=store_ids)
    
    def get_serializer_class(self):
        if self.action in ['create', 'update', 'partial_update']:
            return StoreIntegrationCreateSerializer
        return StoreIntegrationSerializer
    
    @action(detail=True, methods=['post'])
    def toggle(self, request, pk=None):
        """Toggle integration enabled/disabled."""
        integration = self.get_object()
        integration.is_enabled = not integration.is_enabled
        integration.save(update_fields=['is_enabled', 'updated_at'])
        return Response({'is_enabled': integration.is_enabled})
    
    @action(detail=True, methods=['post'])
    def test(self, request, pk=None):
        """Test integration connection."""
        integration = self.get_object()
        result = store_service.test_integration(integration)
        return Response(result)


class StoreWebhookViewSet(viewsets.ModelViewSet):
    """ViewSet for managing store webhooks."""
    
    serializer_class = StoreWebhookSerializer
    permission_classes = [permissions.IsAuthenticated, IsStoreOwnerOrStaff]
    
    def get_queryset(self):
        store_id = self.kwargs.get('store_pk')
        if store_id:
            return StoreWebhook.objects.filter(store_id=store_id)
        
        user = self.request.user
        # is_staff NÃO concede acesso cross-tenant; accessible_store_ids já trata superuser.
        store_ids = accessible_store_ids(user)
        return StoreWebhook.objects.filter(store_id__in=store_ids)
    
    @action(detail=True, methods=['post'])
    def test(self, request, pk=None):
        """Send a test webhook."""
        webhook = self.get_object()
        result = webhook_service.test_webhook(webhook)
        return Response(result)
