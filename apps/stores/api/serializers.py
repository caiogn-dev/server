"""
Serializers for the stores API.
This is the UNIFIED e-commerce serializer module supporting all stores.

All product types are DYNAMIC - stores can create their own types with custom fields.
Products store type-specific values in the type_attributes JSONField.
"""
import re
import uuid as uuid_module
from decimal import Decimal, InvalidOperation
from django.db import transaction
from rest_framework import serializers
from apps.core.serializers import checar_loja_do_usuario
from django.utils import timezone
from apps.stores.models import (
    Store, StoreIntegration, StoreWebhook, StoreCategory,
    StoreProduct, StoreProductVariant, StoreOrder, StoreOrderItem,
    StoreCustomer, StoreWishlist, StoreProductType,
    StorePaymentGateway, StorePayment, StorePaymentWebhookEvent,
    StorePrintAgent, StorePrintJob, StoreCustomerAddress,
)
from apps.core.services.customer_identity import CustomerIdentityService
from apps.core.permissions import user_can_access_store
from apps.core.utils import build_absolute_media_url


class StoreSerializer(serializers.ModelSerializer):
    """Serializer for Store model."""
    
    logo_url = serializers.SerializerMethodField()
    banner_url = serializers.SerializerMethodField()
    is_open = serializers.SerializerMethodField()
    integrations_count = serializers.SerializerMethodField()
    # O menu de Automação do painel decidia por `whatsapp_number ||
    # integrations_count > 0`. O primeiro é texto que o dono digita; o segundo
    # conta QUALQUER integração ativa — loja com Mercado Pago e nada mais abria
    # as dez telas de automação. A resposta honesta é a conta conectada, e ela
    # vem do mesmo lugar que o checklist usa.
    whatsapp_conectado = serializers.SerializerMethodField()
    # Dono = `owner` do cadastro OU Dono na equipe. O painel abre Lojas juntas,
    # Metas e Marcas por isto; `owner` sozinho escondia tudo da conta do dia a
    # dia do dono, que está na equipe e não é o owner (17/12).
    sou_dono = serializers.SerializerMethodField()
    # Papel de quem pede nesta loja ('owner'|'manager'|'operator'|'viewer'|None),
    # com a regra de `get_member_role` — a que o servidor usa para recusar. O
    # painel esconde do menu só o que o papel não pode usar (21/12).
    meu_papel = serializers.SerializerMethodField()
    products_count = serializers.SerializerMethodField()
    orders_count = serializers.SerializerMethodField()
    avg_rating = serializers.SerializerMethodField()
    reviews_count = serializers.SerializerMethodField()
    # Carrossel do cardápio: até 3 imagens, na ordem que a loja escolheu. É
    # leitura — a escrita tem rota própria (upload de arquivo não cabe no JSON
    # da loja).
    banners = serializers.SerializerMethodField()
    # Bandeiras de vale cobradas por LINK (sem integracao). Moram em
    # `metadata`, mas nao entram por ele: `metadata` inteiro vindo do painel
    # apagaria o que esta tela nem sabe que existe — foi assim que editar o
    # nome de um cliente deletou os enderecos dele. Campo proprio, merge no
    # save, e a chave some quando a lista fica vazia.
    vale_por_link_brands = serializers.ListField(
        child=serializers.CharField(), required=False,
    )
    # Acréscimo cobrado do cliente por pagar com vale, em %. Mesma regra do
    # campo acima: entra por campo próprio e mescla no metadata.
    voucher_fee_percent = serializers.DecimalField(
        max_digits=5, decimal_places=2, required=False, allow_null=True,
    )
    # Checkout pergunta "qual a ocasião?" (loja de encomenda). Mesma regra dos
    # campos acima: campo próprio, mescla no metadata.
    perguntar_ocasiao = serializers.BooleanField(required=False)

    # O Google devolve até 14 casas decimais; o campo guarda 7 (max_digits=10).
    # Sem arredondar, o PATCH da localização voltava 400 (03/10).
    def to_internal_value(self, data):
        from decimal import Decimal, ROUND_HALF_UP
        if hasattr(data, 'copy'):
            data = data.copy()
        for campo in ('latitude', 'longitude'):
            valor = data.get(campo) if hasattr(data, 'get') else None
            if valor not in (None, ''):
                try:
                    data[campo] = str(Decimal(str(valor)).quantize(Decimal('0.0000001'), rounding=ROUND_HALF_UP))
                except Exception:
                    pass
        return super().to_internal_value(data)

    class Meta:
        model = Store
        fields = [
            'id', 'name', 'slug', 'description', 'store_type', 'status',
            'logo', 'logo_url', 'banner', 'banner_url',
            'primary_color', 'secondary_color',
            'template', 'tagline', 'custom_domain',
            'email', 'phone', 'whatsapp_number',
            'address', 'city', 'state', 'zip_code', 'country',
            'latitude', 'longitude',
            'currency', 'timezone', 'tax_rate',
            'delivery_enabled', 'pickup_enabled',
            'min_order_value', 'free_delivery_threshold', 'default_delivery_fee',
            'default_prep_minutes', 'prazo_entrega_min', 'prazo_entrega_max',
            'operating_hours', 'is_open',
            'avg_rating', 'reviews_count',
            'owner', 'metadata', 'vale_por_link_brands', 'voucher_fee_percent', 'perguntar_ocasiao', 'banners',
            'meta_pixel_id', 'meta_pixel_enabled',
            'clarity_id', 'clarity_enabled',
            'plan', 'trial_ends_at', 'onboarding_completed',
            # A aba Recebimento precisa distinguir "loja do dono, recebe na conta
            # da plataforma" de "loja de cliente sem conta cadastrada". Sem isto
            # a tela mostrava alerta de "sem conta" para loja que recebe normal.
            'usa_gateway_da_plataforma',
            'integrations_count', 'whatsapp_conectado',
            'products_count', 'orders_count',
            'created_at', 'updated_at', 'is_active', 'sou_dono', 'meu_papel',
        ]
        read_only_fields = ['id', 'owner', 'created_at', 'updated_at',
                            'plan', 'trial_ends_at']

    CHAVE_VALE_POR_LINK = 'voucher_manual_brands'
    CHAVE_ACRESCIMO_DO_VALE = 'voucher_fee_percent'

    def validate_voucher_fee_percent(self, valor):
        """Entre 0 e 100. Negativo viraria DESCONTO por pagar com vale."""
        if valor is None:
            return None
        if valor < 0 or valor > 100:
            raise serializers.ValidationError('O acréscimo precisa ficar entre 0 e 100%.')
        return valor

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # A faixa do prazo de entrega não pode vir invertida ("50 a 40 min").
        minimo = attrs.get('prazo_entrega_min', getattr(self.instance, 'prazo_entrega_min', 0)) or 0
        maximo = attrs.get('prazo_entrega_max', getattr(self.instance, 'prazo_entrega_max', 0)) or 0
        if maximo and minimo > maximo:
            raise serializers.ValidationError({'prazo_entrega_min': 'O mínimo não pode passar do máximo.'})
        if maximo > 600:
            raise serializers.ValidationError({'prazo_entrega_max': 'Use até 600 minutos.'})
        return attrs

    def validate_default_prep_minutes(self, valor):
        """Até 10 horas. Mais que isso é digitação errada, e viraria um
        quadro com todo pedido eternamente "no prazo"."""
        if valor is not None and valor > 600:
            raise serializers.ValidationError('Use até 600 minutos (10 horas).')
        return valor

    def validate_vale_por_link_brands(self, valores):
        """Bandeira fora do catálogo vira opção na tela do cliente. Morre aqui."""
        from apps.stores.services.voucher import bandeiras
        conhecidas = set(bandeiras.valores_manuais())
        limpas = [str(v).strip().lower() for v in valores if str(v).strip()]
        desconhecidas = [v for v in limpas if v not in conhecidas]
        if desconhecidas:
            raise serializers.ValidationError(
                f"Bandeira sem suporte: {', '.join(sorted(set(desconhecidas)))}."
            )
        # Ordem do catálogo, não a ordem de clique do lojista.
        return [v for v in bandeiras.valores_manuais() if v in limpas]

    def to_representation(self, instance):
        dados = super().to_representation(instance)
        metadata = instance.metadata if isinstance(instance.metadata, dict) else {}
        dados['vale_por_link_brands'] = metadata.get(self.CHAVE_VALE_POR_LINK) or []
        from apps.stores.services.acrescimo_do_vale import percentual_do_vale
        dados['voucher_fee_percent'] = float(percentual_do_vale(instance))
        from apps.stores.services.ocasiao import pergunta_ligada
        dados['perguntar_ocasiao'] = pergunta_ligada(instance)
        return dados

    def _guardar_vale_por_link(self, instancia, valores):
        """Mescla em `metadata`. Lista vazia REMOVE a chave em vez de guardar
        `[]` — chave vazia parece configuração e confunde a leitura."""
        metadata = dict(instancia.metadata or {})
        if valores:
            metadata[self.CHAVE_VALE_POR_LINK] = valores
        else:
            metadata.pop(self.CHAVE_VALE_POR_LINK, None)
        instancia.metadata = metadata
        instancia.save(update_fields=['metadata'])
        return instancia

    def _guardar_acrescimo_do_vale(self, instancia, percentual):
        """Mescla no `metadata`. Zero ou vazio REMOVE a chave — acréscimo de
        0% é o mesmo que não cobrar, e chave com 0 parece configuração."""
        metadata = dict(instancia.metadata or {})
        if percentual:
            metadata[self.CHAVE_ACRESCIMO_DO_VALE] = str(percentual)
        else:
            metadata.pop(self.CHAVE_ACRESCIMO_DO_VALE, None)
        instancia.metadata = metadata
        instancia.save(update_fields=['metadata'])
        return instancia

    def _guardar_pergunta_de_ocasiao(self, instancia, ligado):
        """Desligar REMOVE a chave — False guardado parece configuração."""
        from apps.stores.services.ocasiao import CHAVE_DA_LOJA
        metadata = dict(instancia.metadata or {})
        if ligado:
            metadata[CHAVE_DA_LOJA] = True
        else:
            metadata.pop(CHAVE_DA_LOJA, None)
        instancia.metadata = metadata
        instancia.save(update_fields=['metadata'])
        return instancia

    def _guardar_campos_de_metadata(self, loja, vale, acrescimo, ocasiao=None):
        if ocasiao is not None:
            loja = self._guardar_pergunta_de_ocasiao(loja, ocasiao)
        if vale is not None:
            loja = self._guardar_vale_por_link(loja, vale)
        if acrescimo is not None:
            loja = self._guardar_acrescimo_do_vale(loja, acrescimo)
        return loja

    def create(self, validated_data):
        # `pop` com sentinela: ausente é "não mexe", presente é "é isto".
        vale = validated_data.pop('vale_por_link_brands', None)
        acrescimo = validated_data.pop('voucher_fee_percent', None)
        ocasiao = validated_data.pop('perguntar_ocasiao', None)
        loja = super().create(validated_data)
        return self._guardar_campos_de_metadata(loja, vale, acrescimo, ocasiao)

    @staticmethod
    def _mesclar_metadata(instance, parcial):
        """PATCH de metadata MESCLA por cima do banco (não da cópia em memória).

        10+ telas do painel mandavam o metadata inteiro de uma cópia velha e o
        último a salvar apagava o do outro (auditoria 27/10, varredura 30/11).
        Cada tela manda só a sua chave; `null` apaga a chave.
        """
        from apps.stores.models import Store
        atual = Store.objects.filter(pk=instance.pk).values_list('metadata', flat=True).first()
        mesclado = dict(atual if isinstance(atual, dict) else {})
        for chave, valor in (parcial or {}).items():
            if valor is None:
                mesclado.pop(chave, None)
            else:
                mesclado[chave] = valor
        return mesclado

    def update(self, instance, validated_data):
        vale = validated_data.pop('vale_por_link_brands', None)
        acrescimo = validated_data.pop('voucher_fee_percent', None)
        ocasiao = validated_data.pop('perguntar_ocasiao', None)
        if isinstance(validated_data.get('metadata'), dict):
            validated_data['metadata'] = self._mesclar_metadata(instance, validated_data['metadata'])
        loja = super().update(instance, validated_data)
        return self._guardar_campos_de_metadata(loja, vale, acrescimo, ocasiao)

    # Estes 5 contadores são anotados na queryset do StoreViewSet (anno_*) via
    # Subquery — 1 query em vez de 5 por loja. Se a anotação não estiver
    # presente (ex: serializer usado fora do viewset), cai no fallback antigo.
    def get_avg_rating(self, obj):
        if hasattr(obj, 'anno_avg_rating'):
            v = obj.anno_avg_rating
            return round(v, 1) if v is not None else None
        from django.db.models import Avg
        avg = obj.reviews.filter(is_public=True).aggregate(a=Avg('rating'))['a']
        return round(avg, 1) if avg is not None else None

    def get_reviews_count(self, obj):
        if hasattr(obj, 'anno_reviews_count'):
            return obj.anno_reviews_count
        return obj.reviews.filter(is_public=True).count()

    def get_banners(self, obj):
        from apps.core.utils import build_absolute_media_url
        return [
            {'id': str(b.id), 'url': build_absolute_media_url(b.image.url), 'position': b.position}
            for b in obj.banners.all() if b.image
        ]

    def get_sou_dono(self, obj) -> bool:
        user = getattr(self.context.get('request'), 'user', None)
        if not getattr(user, 'is_authenticated', False):
            return False
        if obj.owner_id == user.id:
            return True
        # Uma consulta por resposta, não por loja: o contexto é o da lista inteira.
        chave = '_lojas_em_que_e_dono_pela_equipe'
        if chave not in self.context:
            from apps.stores.models import StoreTeamMember
            self.context[chave] = set(
                StoreTeamMember.objects.filter(user=user, role='owner', is_active=True)
                .values_list('tenant_id', flat=True)
            )
        return obj.id in self.context[chave]

    def get_meu_papel(self, obj) -> str | None:
        """Mesma regra de `apps.stores.permissions.get_member_role` (owner do
        cadastro → staff M2M legado como gerente → membro ativo da equipe), mas
        com duas consultas por resposta em vez de duas por loja."""
        user = getattr(self.context.get('request'), 'user', None)
        if not getattr(user, 'is_authenticated', False):
            return None
        if obj.owner_id == user.id:
            return 'owner'
        chave = '_vinculos_do_usuario_nas_lojas'
        if chave not in self.context:
            from apps.stores.models import Store, StoreTeamMember
            self.context[chave] = (
                set(Store.staff.through.objects.filter(user_id=user.id)
                    .values_list('store_id', flat=True)),
                dict(StoreTeamMember.objects.filter(user=user, is_active=True)
                     .values_list('tenant_id', 'role')),
            )
        staff_legado, equipe = self.context[chave]
        if obj.id in staff_legado:
            return 'manager'
        return equipe.get(obj.id)

    def get_logo_url(self, obj):
        return obj.get_logo_url()

    def get_banner_url(self, obj):
        return obj.get_banner_url()

    def get_is_open(self, obj):
        return obj.is_open()

    def get_integrations_count(self, obj):
        if hasattr(obj, 'anno_integrations_count'):
            return obj.anno_integrations_count
        return obj.integrations.filter(is_active=True).count()

    def get_whatsapp_conectado(self, obj):
        from apps.stores.services.onboarding_checklist import whatsapp_conectado
        return whatsapp_conectado(obj)

    def get_products_count(self, obj):
        if hasattr(obj, 'anno_products_count'):
            return obj.anno_products_count
        return obj.products.filter(status='active').count()

    def get_orders_count(self, obj):
        if hasattr(obj, 'anno_orders_count'):
            return obj.anno_orders_count
        return obj.orders.count()


class StoreMetaTrackingSerializer(serializers.ModelSerializer):
    """Owner-facing Meta configuration without leaking the stored CAPI token."""

    meta_capi_access_token = serializers.CharField(
        write_only=True, required=False, allow_blank=True, trim_whitespace=True,
    )
    meta_capi_token_configured = serializers.SerializerMethodField()

    class Meta:
        model = Store
        fields = [
            'meta_pixel_id', 'meta_pixel_enabled',
            'meta_capi_enabled', 'meta_capi_access_token',
            'meta_capi_token_configured', 'meta_capi_test_event_code',
            'clarity_id', 'clarity_enabled',
        ]

    def get_meta_capi_token_configured(self, obj):
        return bool(obj.meta_capi_access_token)

    def validate_meta_pixel_id(self, value):
        value = value.strip()
        if value and not value.isdigit():
            raise serializers.ValidationError('Informe somente os números do ID do Pixel.')
        return value

    def validate_clarity_id(self, value):
        value = value.strip()
        if value and not re.fullmatch(r'[a-z0-9]{4,32}', value, re.IGNORECASE):
            raise serializers.ValidationError('ID do Clarity inválido — use o código do projeto (letras e números).')
        return value

    def validate(self, attrs):
        pixel_id = attrs.get('meta_pixel_id', self.instance.meta_pixel_id)
        pixel_enabled = attrs.get('meta_pixel_enabled', self.instance.meta_pixel_enabled)
        capi_enabled = attrs.get('meta_capi_enabled', self.instance.meta_capi_enabled)
        token = attrs.get('meta_capi_access_token', self.instance.meta_capi_access_token)
        if (pixel_enabled or capi_enabled) and not pixel_id:
            raise serializers.ValidationError({'meta_pixel_id': 'Informe o ID do Pixel antes de ativar.'})
        if capi_enabled and not token:
            raise serializers.ValidationError({'meta_capi_access_token': 'Informe o token da Conversions API antes de ativar.'})
        clarity_id = attrs.get('clarity_id', self.instance.clarity_id)
        clarity_enabled = attrs.get('clarity_enabled', self.instance.clarity_enabled)
        if clarity_enabled and not clarity_id:
            raise serializers.ValidationError({'clarity_id': 'Informe o ID do Clarity antes de ativar.'})
        return attrs

    def update(self, instance, validated_data):
        if validated_data.get('meta_capi_access_token') == '':
            validated_data.pop('meta_capi_access_token')
        return super().update(instance, validated_data)


class StoreCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating a new store."""
    
    class Meta:
        model = Store
        fields = [
            'name', 'slug', 'description', 'store_type',
            'email', 'phone', 'whatsapp_number',
            'address', 'city', 'state', 'zip_code',
            'currency', 'timezone',
            'delivery_enabled', 'pickup_enabled',
            'min_order_value', 'default_delivery_fee'
        ]
    
    def create(self, validated_data):
        validated_data['owner'] = self.context['request'].user
        return super().create(validated_data)


class StoreIntegrationSerializer(serializers.ModelSerializer):
    """Serializer for StoreIntegration model."""
    
    masked_api_key = serializers.ReadOnlyField()
    masked_access_token = serializers.ReadOnlyField()
    integration_type_display = serializers.CharField(source='get_integration_type_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    
    class Meta:
        model = StoreIntegration
        fields = [
            'id', 'store', 'integration_type', 'integration_type_display',
            'name', 'status', 'status_display',
            'masked_api_key', 'masked_access_token',
            'external_id', 'phone_number_id', 'waba_id',
            'webhook_url', 'webhook_verify_token',
            'settings', 'token_expires_at',
            'last_error', 'last_error_at',
            'created_at', 'updated_at', 'is_active'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'last_error', 'last_error_at']


class StoreIntegrationCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating/updating integrations with credentials."""

    api_key = serializers.CharField(write_only=True, required=False, allow_blank=True)
    api_secret = serializers.CharField(write_only=True, required=False, allow_blank=True)
    access_token = serializers.CharField(write_only=True, required=False, allow_blank=True)
    refresh_token = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = StoreIntegration
        fields = [
            'store', 'integration_type', 'name',
            'api_key', 'api_secret', 'access_token', 'refresh_token',
            'external_id', 'phone_number_id', 'waba_id',
            'webhook_url', 'webhook_secret', 'webhook_verify_token',
            'settings'
        ]

    def validate_store(self, value):
        """Loja de outro dono responde "não encontrada" — a trava é única,
        em `apps.core.serializers`."""
        return checar_loja_do_usuario(self.context.get('request'), value)
    def create(self, validated_data):
        # Extract credential fields
        api_key = validated_data.pop('api_key', None)
        api_secret = validated_data.pop('api_secret', None)
        access_token = validated_data.pop('access_token', None)
        refresh_token = validated_data.pop('refresh_token', None)
        
        integration = StoreIntegration(**validated_data)
        
        # Set encrypted credentials
        if api_key:
            integration.api_key = api_key
        if api_secret:
            integration.api_secret = api_secret
        if access_token:
            integration.access_token = access_token
        if refresh_token:
            integration.refresh_token = refresh_token
        
        integration.status = StoreIntegration.IntegrationStatus.ACTIVE
        integration.save()
        return integration
    
    def update(self, instance, validated_data):
        # Extract credential fields
        api_key = validated_data.pop('api_key', None)
        api_secret = validated_data.pop('api_secret', None)
        access_token = validated_data.pop('access_token', None)
        refresh_token = validated_data.pop('refresh_token', None)
        
        # Update regular fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        
        # Update encrypted credentials only if provided
        if api_key:
            instance.api_key = api_key
        if api_secret:
            instance.api_secret = api_secret
        if access_token:
            instance.access_token = access_token
        if refresh_token:
            instance.refresh_token = refresh_token
        
        instance.save()
        return instance


class StoreWebhookSerializer(serializers.ModelSerializer):
    """Serializer for StoreWebhook model."""

    def validate_url(self, value):
        # Guard anti-SSRF: o backend chama essa URL server-side depois.
        from django.core.exceptions import ValidationError as DjangoValidationError
        from apps.core.url_security import validate_public_webhook_url
        try:
            return validate_public_webhook_url(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages[0] if exc.messages else str(exc))

    def validate_store(self, value):
        """Loja de outro dono responde "não encontrada" — a trava é única,
        em `apps.core.serializers`."""
        return checar_loja_do_usuario(self.context.get('request'), value)
    class Meta:
        model = StoreWebhook
        fields = [
            'id', 'store', 'name', 'url', 'secret', 'events',
            'headers', 'max_retries', 'retry_delay',
            'total_calls', 'successful_calls', 'failed_calls',
            'last_called_at', 'last_success_at', 'last_failure_at', 'last_error',
            'created_at', 'updated_at', 'is_active'
        ]
        read_only_fields = [
            'id', 'total_calls', 'successful_calls', 'failed_calls',
            'last_called_at', 'last_success_at', 'last_failure_at', 'last_error',
            'created_at', 'updated_at'
        ]


class StoreCategorySerializer(serializers.ModelSerializer):
    """Serializer for StoreCategory model."""
    
    image_url = serializers.URLField(required=False, allow_blank=True)
    products_count = serializers.SerializerMethodField()
    children = serializers.SerializerMethodField()
    
    class Meta:
        model = StoreCategory
        fields = [
            'id', 'store', 'name', 'slug', 'description', 'aviso',
            'image', 'image_url', 'parent', 'children',
            'sort_order', 'is_active', 'is_builder_group', 'products_count',
            # Configuração do montador: o storefront monta os passos a partir
            # daqui em vez de trazer os da Cê Saladas cravados no código.
            'builder_step_order', 'builder_max_selections', 'builder_required',
            'builder_included', 'builder_expand_variants',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def get_image_url(self, obj):
        return obj.get_image_url()
    
    def get_products_count(self, obj):
        # Lê a annotation do viewset (1 query no JOIN) p/ não contar por categoria.
        anno = getattr(obj, 'anno_products_count', None)
        if anno is not None:
            return anno
        return obj.products.filter(status='active').count()

    def get_children(self, obj):
        # Usa o Prefetch('children', is_active) do viewset quando presente (sem query
        # por linha); fallback p/ a query direta fora do contexto do viewset.
        if 'children' in getattr(obj, '_prefetched_objects_cache', {}):
            children = obj.children.all()
        else:
            children = obj.children.filter(is_active=True)
        return StoreCategorySerializer(children, many=True).data

    def validate_store(self, value):
        """Loja de outro dono responde "não encontrada" — a trava é única,
        em `apps.core.serializers`."""
        return checar_loja_do_usuario(self.context.get('request'), value)
    def validate_parent(self, value):
        """Bloqueia parent de outra loja: impede árvore de categorias cross-tenant."""
        if value is None:
            return value
        request = self.context.get('request')
        if request and request.user and request.user.is_authenticated:
            parent_store = getattr(value, 'store', None)
            if parent_store and not user_can_access_store(request.user, parent_store):
                raise serializers.ValidationError('Categoria não encontrada')
        return value

    def validate(self, data):
        """Garante que parent pertence à mesma loja que a categoria (não só ao mesmo usuário)."""
        target_store = data.get('store') or (self.instance.store if self.instance else None)
        parent = data.get('parent')
        if target_store and parent:
            parent_store_id = getattr(parent, 'store_id', None)
            if parent_store_id and parent_store_id != target_store.id:
                raise serializers.ValidationError(
                    {'parent': 'A categoria pai deve pertencer à mesma loja.'}
                )
        return data


class StoreProductVariantSerializer(serializers.ModelSerializer):
    """Serializer for StoreProductVariant model."""
    
    effective_price = serializers.SerializerMethodField()
    image_url = serializers.SerializerMethodField()
    
    class Meta:
        model = StoreProductVariant
        fields = [
            'id', 'product', 'name', 'sku', 'barcode',
            'price', 'compare_at_price', 'effective_price',
            'stock_quantity', 'options',
            'image', 'image_url',
            'is_active', 'sort_order',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def get_effective_price(self, obj):
        return str(obj.get_price())
    
    def get_image_url(self, obj):
        return obj.get_image_url()


class StoreProductSerializer(serializers.ModelSerializer):
    """Serializer for StoreProduct model with dynamic product type support."""
    
    main_image_url = serializers.SerializerMethodField()
    category_name = serializers.CharField(source='category.name', read_only=True)
    category_slug = serializers.CharField(source='category.slug', read_only=True)
    product_type_name = serializers.CharField(source='product_type.name', read_only=True)
    product_type_slug = serializers.CharField(source='product_type.slug', read_only=True)
    is_on_sale = serializers.ReadOnlyField()
    discount_percentage = serializers.ReadOnlyField()
    is_low_stock = serializers.ReadOnlyField()
    is_in_stock = serializers.ReadOnlyField()
    is_paused = serializers.ReadOnlyField()
    variants = StoreProductVariantSerializer(many=True, read_only=True)
    catalog_role = serializers.SerializerMethodField()
    merchandising_flags = serializers.SerializerMethodField()
    rating_avg = serializers.SerializerMethodField()
    rating_count = serializers.SerializerMethodField()
    # O preço que o cliente paga HOJE. `price` é o cadastro (o painel edita
    # esse); quem MOSTRA preço tem que ler daqui, senão a vitrine anuncia
    # R$ 42,99 numa quarta em que o carrinho cobra R$ 30,75 — foi o que
    # escondeu a "quarta da almôndega" de todo mundo que ia comprar.
    preco_vigente = serializers.SerializerMethodField()
    em_promocao = serializers.ReadOnlyField()

    def get_preco_vigente(self, obj):
        return str(obj.preco_vigente())

    class Meta:
        model = StoreProduct
        fields = [
            'id', 'store', 'category', 'category_name', 'category_slug',
            'product_type', 'product_type_name', 'product_type_slug', 'type_attributes',
            'name', 'slug', 'description', 'short_description',
            'sku', 'barcode',
            'price', 'compare_at_price', 'cost_price',
            # Promoção que se repete toda semana ("quarta da almôndega"). O
            # `price` NUNCA é alterado: `preco_vigente()` decide na leitura.
            # Sem estes campos aqui o recurso existia no model e no cálculo mas
            # não tinha como ser cadastrado por ninguém.
            'promo_price', 'promo_weekday',
            'preco_vigente', 'em_promocao',
            'is_on_sale', 'discount_percentage',
            'track_stock', 'stock_quantity', 'low_stock_threshold',
            'allow_backorder', 'pausar_ao_zerar', 'is_brinde', 'is_low_stock', 'is_in_stock',
            'paused_until', 'is_paused', 'regras_de_venda',
            'status', 'featured',
            'main_image', 'main_image_url', 'images',
            'meta_title', 'meta_description',
            'weight', 'weight_unit', 'dimensions',
            'attributes', 'tags', 'sort_order',
            'catalog_role', 'merchandising_flags',
            'rating_avg', 'rating_count',
            'view_count', 'sold_count',
            'variants',
            'created_at', 'updated_at', 'is_active'
        ]
        read_only_fields = ['id', 'view_count', 'sold_count', 'created_at', 'updated_at']
    
    def get_main_image_url(self, obj):
        return obj.get_main_image_url()

    # Média/contagem de avaliações por produto. SÓ via annotation (anno_rating_*,
    # feita na queryset do catálogo) — sem fallback com query pra não criar N+1
    # nos outros usos deste serializer (dash, wishlist etc.).
    def get_rating_avg(self, obj):
        v = getattr(obj, 'anno_rating_avg', None)
        return round(v, 1) if v is not None else None

    def get_rating_count(self, obj):
        return getattr(obj, 'anno_rating_count', 0) or 0

    def get_catalog_role(self, obj):
        category_slug = (obj.category.slug if obj.category else '').lower()
        tags = {str(tag).lower() for tag in (obj.tags or [])}
        if category_slug in {'mais-pedidos', 'promocoes'} or obj.featured:
            return 'featured'
        if category_slug in {'bebidas', 'molhos'} or tags & {'upsell', 'cross-sell', 'cross_sell', 'bebida', 'molho'}:
            return 'addon'
        return 'primary'

    def get_merchandising_flags(self, obj):
        category_slug = (obj.category.slug if obj.category else '').lower()
        tags = {str(tag).lower() for tag in (obj.tags or [])}
        return {
            'is_featured': bool(obj.featured or category_slug in {'mais-pedidos', 'promocoes'} or 'destaque' in tags),
            'is_upsell': bool(category_slug in {'bebidas', 'molhos'} or tags & {'upsell', 'adicional'}),
            'is_cross_sell': bool(tags & {'cross-sell', 'cross_sell', 'combo'} or category_slug in {'bebidas', 'molhos'}),
            'category_slug': category_slug,
            'product_type_slug': obj.product_type.slug if obj.product_type else '',
        }


class StoreProductVitrineSerializer(StoreProductSerializer):
    """O mesmo contrato do painel, sem o que é segredo da loja.

    Rotas AllowAny (catálogo da vitrine, favoritos) usavam o serializer do
    painel e entregavam `cost_price` a quem chamasse a API. Herdar mantém o
    resto do contrato idêntico — a vitrine lê dezenas destes campos.
    """

    class Meta(StoreProductSerializer.Meta):
        fields = [f for f in StoreProductSerializer.Meta.fields if f not in ('cost_price',)]


class StoreProductCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating/updating products with dynamic product type support."""
    
    class Meta:
        model = StoreProduct
        fields = [
            'store', 'category', 'product_type', 'type_attributes',
            'name', 'slug', 'description', 'short_description',
            'sku', 'barcode', 'price', 'compare_at_price', 'cost_price',
            # Promoção por dia da semana. O painel SEMPRE teve os campos e o
            # formulário sempre os enviou — mas eles não estavam nesta lista, e
            # o DRF descarta campo fora de `fields` SEM erro. O lojista
            # preenchia, via "Produto atualizado!" e nada era gravado. Em 20/08
            # só 1 dos 42 produtos da Cê Saladas tinha promoção, e essa tinha
            # sido escrita direto no banco. Nunca deu para cadastrar pelo painel.
            'promo_price', 'promo_weekday', 'regras_de_venda',
            'track_stock', 'stock_quantity', 'low_stock_threshold', 'allow_backorder',
            'pausar_ao_zerar', 'is_brinde',
            'status', 'featured', 'main_image', 'main_image_url', 'images',
            'meta_title', 'meta_description',
            'weight', 'weight_unit', 'dimensions',
            'attributes', 'tags', 'sort_order'
        ]
        # Só o rascunho dispensa preço — `validate` cobra dos outros.
        extra_kwargs = {'price': {'required': False}}
    
    def validate_store(self, value):
        """Loja de outro dono responde "não encontrada" — a trava é única,
        em `apps.core.serializers`."""
        return checar_loja_do_usuario(self.context.get('request'), value)
    def validate_regras_de_venda(self, value):
        from apps.stores.services.regras_de_venda import RegraInvalida, normalizar
        try:
            return normalizar(value)
        except RegraInvalida as e:
            raise serializers.ValidationError(str(e))

    def validate_category(self, value):
        """Bloqueia categoria de outra loja: impede produto cross-tenant via category FK."""
        if value is None:
            return value
        request = self.context.get('request')
        if request and request.user and request.user.is_authenticated:
            category_store = getattr(value, 'store', None)
            if category_store and not user_can_access_store(request.user, category_store):
                raise serializers.ValidationError('Categoria não encontrada')
        return value

    def validate(self, data):
        """Validate type_attributes against product_type custom_fields."""
        from apps.stores.services.preco_zero import checar_preco_zero
        inst = self.instance
        if inst is None or any(k in data for k in ('price', 'status', 'is_brinde')):
            checar_preco_zero(
                data.get('price', inst.price if inst else None),
                data.get('status', inst.status if inst else StoreProduct.ProductStatus.ACTIVE)
                == StoreProduct.ProductStatus.ACTIVE,
                data.get('is_brinde', inst.is_brinde if inst else False),
            )
        target_store = data.get('store') or (self.instance.store if self.instance else None)
        category = data.get('category')
        if target_store and category:
            category_store_id = getattr(category, 'store_id', None)
            if category_store_id and category_store_id != target_store.id:
                raise serializers.ValidationError(
                    {'category': 'A categoria deve pertencer à mesma loja do produto.'}
                )

        product_type = data.get('product_type')
        type_attributes = data.get('type_attributes', {})

        if product_type and product_type.custom_fields:
            for field_def in product_type.custom_fields:
                field_name = field_def.get('name')
                is_required = field_def.get('required', False)

                if is_required and field_name not in type_attributes:
                    raise serializers.ValidationError({
                        'type_attributes': f"Field '{field_name}' is required for product type '{product_type.name}'"
                    })

        return data

    def create(self, validated_data):
        # Rascunho (do Prefiro): o dono salva pela metade, sem preço ainda. Fica
        # fora do cardápio como qualquer não-ativo; o preço vem antes de ativar.
        if 'price' not in validated_data:
            if validated_data.get('status') != StoreProduct.ProductStatus.DRAFT:
                raise serializers.ValidationError({'price': 'Informe o preço.'})
            validated_data['price'] = Decimal('0')
        return super().create(validated_data)


# =============================================================================
# DYNAMIC PRODUCT TYPE SERIALIZERS
# =============================================================================

class StoreProductTypeSerializer(serializers.ModelSerializer):
    """
    Serializer for dynamic product types.
    
    Product types define custom fields that products of this type should have.
    The custom_fields JSONField contains field definitions like:
    [
        {"name": "tipo", "label": "Tipo", "type": "select", "options": [{"value": "4queijos", "label": "4 Queijos"}], "required": true},
        {"name": "quantidade", "label": "Quantidade", "type": "text", "required": true},
        {"name": "calorias", "label": "Calorias", "type": "number", "required": false}
    ]
    """
    products_count = serializers.SerializerMethodField()
    
    class Meta:
        model = StoreProductType
        fields = [
            'id', 'store', 'name', 'slug', 'description',
            'icon', 'image', 'custom_fields',
            'sort_order', 'is_active', 'show_in_menu',
            'products_count',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def get_products_count(self, obj):
        # Annotation do viewset (1 JOIN); fallback p/ query fora do viewset.
        anno = getattr(obj, 'anno_products_count', None)
        if anno is not None:
            return anno
        return obj.products.filter(status='active').count()


class StoreProductTypeCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating/updating product types."""
    
    class Meta:
        model = StoreProductType
        fields = [
            'store', 'name', 'slug', 'description',
            'icon', 'image', 'custom_fields',
            'sort_order', 'is_active', 'show_in_menu'
        ]


class StoreProductWithTypeSerializer(serializers.ModelSerializer):
    """
    Product serializer that includes dynamic product type info.
    
    The type_attributes field contains values for custom fields defined by the product_type.
    """
    main_image_url = serializers.SerializerMethodField()
    category_name = serializers.CharField(source='category.name', read_only=True)
    product_type_info = StoreProductTypeSerializer(source='product_type', read_only=True)
    is_on_sale = serializers.ReadOnlyField()
    discount_percentage = serializers.ReadOnlyField()
    is_low_stock = serializers.ReadOnlyField()
    is_in_stock = serializers.ReadOnlyField()
    is_paused = serializers.ReadOnlyField()
    variants = StoreProductVariantSerializer(many=True, read_only=True)
    
    class Meta:
        model = StoreProduct
        fields = [
            'id', 'store', 'category', 'category_name',
            'product_type', 'product_type_info', 'type_attributes',
            'name', 'slug', 'description', 'short_description',
            'sku', 'barcode',
            'price', 'compare_at_price', 'cost_price',
            'is_on_sale', 'discount_percentage',
            'track_stock', 'stock_quantity', 'low_stock_threshold',
            'allow_backorder', 'pausar_ao_zerar', 'is_brinde', 'is_low_stock', 'is_in_stock',
            'paused_until', 'is_paused', 'regras_de_venda',
            'status', 'featured',
            'main_image', 'main_image_url', 'images',
            'attributes', 'tags', 'sort_order',
            'variants',
            'created_at', 'updated_at', 'is_active'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def get_main_image_url(self, obj):
        return obj.get_main_image_url()


# =============================================================================
# WISHLIST SERIALIZERS
# =============================================================================

class StoreWishlistSerializer(serializers.ModelSerializer):
    """Serializer for user wishlist."""
    
    products = StoreProductSerializer(many=True, read_only=True)
    products_count = serializers.SerializerMethodField()
    
    class Meta:
        model = StoreWishlist
        fields = ['id', 'store', 'user', 'products', 'products_count', 'created_at', 'updated_at']
        read_only_fields = ['id', 'user', 'created_at', 'updated_at']
    
    def get_products_count(self, obj):
        return obj.products.count()


class WishlistAddRemoveSerializer(serializers.Serializer):
    """Serializer for adding/removing products from wishlist."""
    
    product_id = serializers.UUIDField()


class StoreOrderItemSerializer(serializers.ModelSerializer):
    """Serializer for StoreOrderItem model."""

    prep = serializers.SerializerMethodField()

    class Meta:
        model = StoreOrderItem
        fields = [
            'id', 'product', 'variant',
            'product_name', 'variant_name', 'sku',
            'unit_price', 'quantity', 'subtotal',
            'options', 'notes', 'prep', 'created_at'
        ]
        read_only_fields = ['id', 'subtotal', 'created_at']

    def get_prep(self, obj) -> list:
        """O que a cozinha MONTA — rendimento multiplicado e composição.

        Existem dois caminhos de impressão e eles não se falam: o print-agent
        (automático, lê `build_order_print_payload`) e o botão "Imprimir" do
        painel, que monta o papel no navegador a partir DESTE serializer.
        Sem expor aqui, a comanda do painel continuaria dizendo só
        "2x Mini Hambúrguer" enquanto a do agent diz "100 unidades".
        """
        from apps.stores.services.print_service import _preparo_do_item
        return _preparo_do_item(obj)


class StoreOrderSerializer(serializers.ModelSerializer):
    """Serializer for StoreOrder model."""
    
    items = StoreOrderItemSerializer(many=True, read_only=True)
    combo_items = serializers.SerializerMethodField()
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    payment_status_display = serializers.CharField(source='get_payment_status_display', read_only=True)
    delivery_method_display = serializers.CharField(source='get_delivery_method_display', read_only=True)
    store_name = serializers.CharField(source='store.name', read_only=True)
    store_slug = serializers.CharField(source='store.slug', read_only=True)
    items_count = serializers.SerializerMethodField()
    entregador_nome = serializers.CharField(source='entregador.nome', read_only=True, allow_null=True)
    # Fase 3 — derivados da soma dos StorePayment 'completed' (read-only).
    amount_paid = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    amount_due = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    is_fully_paid = serializers.BooleanField(read_only=True)
    pedidos_do_cliente = serializers.SerializerMethodField()
    # Quanto o entregador leva de troco (change_for - total). `None` quando
    # ninguém informou; 0 quando o cliente disse que não precisa.
    change_due = serializers.SerializerMethodField()
    # De onde veio o desconto: cupom (com código), resgate da fidelidade (com
    # o item grátis), cashback. Ver services/descontos_do_pedido.py.
    descontos = serializers.SerializerMethodField()
    # Previsão de pronto = preparing_at + prep_minutes. `None` sem os dois.
    prep_due_at = serializers.SerializerMethodField()

    def get_descontos(self, obj):
        from apps.stores.services.descontos_do_pedido import descontos_do_pedido
        return descontos_do_pedido(obj)

    def get_change_due(self, obj):
        from apps.stores.services.troco import troco_a_levar
        valor = troco_a_levar(obj.change_for, obj.total)
        return None if valor is None else str(valor)

    def get_prep_due_at(self, obj):
        if not obj.preparing_at or not obj.prep_minutes:
            return None
        from datetime import timedelta
        return serializers.DateTimeField().to_representation(
            obj.preparing_at + timedelta(minutes=obj.prep_minutes)
        )

    def get_pedidos_do_cliente(self, obj):
        """Qual pedido dessa pessoa NESTA loja é este (1º, 2º...).

        Só no DETALHE: numa listagem de 50 linhas seriam 50 COUNT extras na
        tela mais quente do painel, e ninguém lê esse número numa lista.
        `self.parent` só existe quando o serializer está dentro de um
        ListSerializer (many=True), então é ele quem distingue os dois casos.

        A conta é a mesma da comanda: ver services/pedidos_do_cliente.py.
        """
        if self.parent is not None:
            return None
        from apps.stores.services.pedidos_do_cliente import numero_do_pedido_do_cliente
        return numero_do_pedido_do_cliente(obj) or 0

    class Meta:
        model = StoreOrder
        fields = [
            'id', 'store', 'store_name', 'store_slug', 'order_number', 'access_token',
            'customer', 'customer_name', 'customer_email', 'customer_phone',
            'status', 'status_display', 'payment_status', 'payment_status_display',
            'subtotal', 'discount', 'coupon_code', 'tax', 'delivery_fee', 'voucher_fee', 'total',
            'amount_paid', 'amount_due', 'is_fully_paid', 'pedidos_do_cliente',
            'descontos', 'change_for', 'change_due', 'prep_minutes', 'prep_due_at',
            'surcharge_value', 'surcharge_reason',
            'manual_discount_value', 'manual_discount_type', 'manual_discount_reason',
            'payment_method', 'payment_id', 'payment_preference_id',
            'pix_code', 'pix_qr_code', 'pix_ticket_url', 'pix_expires_at',
            'delivery_method', 'delivery_method_display',
            'delivery_address', 'delivery_notes',
            'scheduled_date', 'scheduled_time',
            'tracking_code', 'tracking_url', 'carrier',
            'customer_notes', 'internal_notes',
            'paid_at', 'confirmed_at', 'preparing_at', 'processing_at',
            'ready_at', 'out_for_delivery_at', 'shipped_at',
            'delivered_at', 'picked_up_at', 'cancelled_at',
            # Por que o pedido foi cancelado — o painel mostra no detalhe.
            'cancel_reason',
            # Quem levou (atribuído no quadro) — base do ranking de entregas.
            'entregador', 'entregador_nome',
            'items', 'combo_items', 'items_count', 'metadata',
            # `source` é o canal de origem (web/whatsapp/pdv). O resumo do
            # histórico já quebrava a receita por canal, mas a coluna da lista
            # mostrava "—" porque o serializer nunca expôs o campo — dois
            # números da mesma tela discordando sobre o mesmo pedido.
            'source',
            'created_at', 'updated_at', 'is_active',
            'delivery_provider',
            'uber_delivery_request_id', 'uber_driver_id', 'uber_driver_name',
            'uber_driver_phone', 'uber_vehicle_info', 'uber_eta_minutes',
            'uber_pickup_instructions', 'uber_created_at',
        ]
        read_only_fields = [
            'id', 'order_number', 'access_token', 'created_at', 'updated_at',
            'source',
            # Troco entra pelo checkout (com a régua de `services/troco.py`) e
            # a previsão nasce da loja; o PATCH do painel não escreve nenhum.
            'change_for', 'prep_minutes', 'entregador',
            'paid_at', 'confirmed_at', 'preparing_at', 'processing_at',
            'ready_at', 'out_for_delivery_at', 'shipped_at',
            'delivered_at', 'picked_up_at', 'cancelled_at', 'cancel_reason',
            'uber_delivery_request_id', 'uber_driver_id', 'uber_driver_name',
            'uber_driver_phone', 'uber_vehicle_info', 'uber_eta_minutes',
            'uber_pickup_instructions', 'uber_created_at',
            'surcharge_value', 'surcharge_reason',
            'manual_discount_value', 'manual_discount_type', 'manual_discount_reason',
        ]
    
    def get_items_count(self, obj):
        return len(obj.items.all())

    def get_combo_items(self, obj):
        return StoreOrderComboItemSerializer(obj.combo_items.all(), many=True).data

    def to_representation(self, instance):
        dados = super().to_representation(instance)
        # O aviso de endereço mora em AlertaDeEndereco (o save do pedido apagava
        # quando ficava no metadata). O painel lê `metadata.endereco_divergente`.
        try:
            alerta = instance.alerta_de_endereco
        except Exception:
            alerta = None
        if alerta is not None and isinstance(alerta.dados, dict) and alerta.dados:
            meta = dados.get('metadata')
            dados['metadata'] = {**(meta if isinstance(meta, dict) else {}), 'endereco_divergente': alerta.dados}
        return dados


def validar_imprime(value):
    """Lista de papéis do agent; só os conhecidos, sem repetição."""
    if not isinstance(value, list):
        raise serializers.ValidationError('Informe uma lista: comanda, recibo, etiquetas.')
    limpos = []
    for item in value:
        if item not in StorePrintAgent.IMPRIME_OPCOES:
            raise serializers.ValidationError(f'Valor desconhecido: {item}')
        if item not in limpos:
            limpos.append(item)
    return limpos



class StorePrintAgentSerializer(serializers.ModelSerializer):
    """Serializer for local print agents."""

    is_online = serializers.SerializerMethodField()
    # Situação vista pelo vigia (ver services/vigia_de_impressao.py): é o que
    # acende a faixa "impressora parada" no quadro de pedidos.
    situacao = serializers.SerializerMethodField()
    situacao_desde = serializers.SerializerMethodField()
    situacao_detalhe = serializers.SerializerMethodField()
    versao_desatualizada = serializers.SerializerMethodField()
    versao_atual = serializers.SerializerMethodField()

    class Meta:
        model = StorePrintAgent
        fields = [
            'id', 'store', 'name', 'slug', 'status', 'station', 'imprime',
            'platform', 'connection_mode', 'printer_name', 'printer_host',
            'printer_port', 'poll_interval_seconds', 'max_retries',
            'last_seen_at', 'last_seen_ip', 'last_error',
            'app_version', 'host_name', 'available_printers', 'metadata', 'is_online',
            'situacao', 'situacao_desde', 'situacao_detalhe', 'versao_desatualizada', 'versao_atual',
            'created_at', 'updated_at', 'is_active',
        ]
        read_only_fields = [
            'id', 'last_seen_at', 'last_seen_ip', 'last_error',
            'app_version', 'host_name', 'created_at', 'updated_at',
        ]

    def validate_imprime(self, value):
        return validar_imprime(value)

    def get_is_online(self, obj):
        if not obj.last_seen_at:
            return False
        return (timezone.now() - obj.last_seen_at).total_seconds() <= (obj.poll_interval_seconds * 4)

    def _situacao(self, obj):
        from apps.stores.services import vigia_de_impressao

        if not hasattr(obj, '_situacao_do_vigia'):
            obj._situacao_do_vigia = vigia_de_impressao.situacao_do_agente(obj)
        return obj._situacao_do_vigia

    def get_situacao(self, obj):
        return self._situacao(obj).codigo

    def get_situacao_desde(self, obj):
        desde = self._situacao(obj).desde
        return desde.isoformat() if desde else None

    def get_situacao_detalhe(self, obj):
        return self._situacao(obj).detalhe

    def get_versao_desatualizada(self, obj):
        from apps.stores.services import vigia_de_impressao

        return vigia_de_impressao.versao_desatualizada(obj.app_version)

    def get_versao_atual(self, obj):
        from apps.stores.services import vigia_de_impressao

        return vigia_de_impressao.VERSAO_ATUAL_DO_AGENT


class StorePrintAgentCreateSerializer(serializers.ModelSerializer):
    """Create serializer that returns the one-time raw API key."""

    api_key = serializers.CharField(read_only=True)

    class Meta:
        model = StorePrintAgent
        fields = [
            'id', 'store', 'name', 'slug', 'status', 'station', 'imprime',
            'platform', 'connection_mode', 'printer_name', 'printer_host',
            'printer_port', 'poll_interval_seconds', 'max_retries',
            'metadata', 'api_key', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'api_key', 'created_at', 'updated_at']

    def validate_store(self, value):
        """Loja de outro dono responde "não encontrada" — a trava é única,
        em `apps.core.serializers`."""
        return checar_loja_do_usuario(self.context.get('request'), value)

    def validate_imprime(self, value):
        return validar_imprime(value)

    def create(self, validated_data):
        raw_key, prefix, hashed = StorePrintAgent.generate_api_key()
        agent = StorePrintAgent.objects.create(
            api_key_prefix=prefix,
            api_key_hash=hashed,
            **validated_data,
        )
        agent._raw_api_key = raw_key
        return agent

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['api_key'] = getattr(instance, '_raw_api_key', '')
        return data


class StorePrintJobSerializer(serializers.ModelSerializer):
    """Serializer for print jobs."""

    store_name = serializers.CharField(source='store.name', read_only=True)
    order_number = serializers.CharField(source='order.order_number', read_only=True)
    claimed_by_name = serializers.CharField(source='claimed_by.name', read_only=True)
    target_agent_name = serializers.CharField(source='target_agent.name', read_only=True)

    class Meta:
        model = StorePrintJob
        fields = [
            'id', 'store', 'store_name', 'order', 'order_number',
            'status', 'station', 'template', 'source', 'title',
            'payload', 'dedupe_key', 'claimed_by', 'claimed_by_name',
            'target_agent', 'target_agent_name',
            'claimed_at', 'printed_at', 'failed_at', 'available_at',
            'attempts', 'max_attempts', 'last_error', 'printer_name',
            'metadata', 'created_at', 'updated_at',
        ]
        read_only_fields = fields


class StoreOrderCreateItemSerializer(serializers.Serializer):
    """Line item payload for order creation."""

    # Produto OU combo (28/10): o painel não tinha como lançar combo no balcão.
    product_id = serializers.UUIDField(required=False)
    # Tamanho/porção do produto (05/12: Tornedor 5 ou 10 pessoas).
    variant_id = serializers.UUIDField(required=False, allow_null=True)
    combo_id = serializers.UUIDField(required=False)
    selections = serializers.DictField(required=False, default=dict)
    quantity = serializers.IntegerField(min_value=1)
    options = serializers.DictField(required=False, default=dict)
    notes = serializers.CharField(required=False, allow_blank=True, default='')

    def validate(self, attrs):
        if bool(attrs.get('product_id')) == bool(attrs.get('combo_id')):
            raise serializers.ValidationError('Cada item é um produto ou um combo.')
        return attrs


class StoreOrderCreateSerializer(serializers.Serializer):
    """Serializer for creating orders."""

    store = serializers.CharField(required=False)
    customer_name = serializers.CharField(max_length=255)
    # allow_null: o PDV manda null quando o cliente selecionado (ex.: cadastrado
    # em outra loja) não tem email — o fallback @local.invalid cobre depois
    customer_email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)
    customer_phone = serializers.CharField(max_length=20)
    customer_notes = serializers.CharField(required=False, allow_blank=True)

    items = StoreOrderCreateItemSerializer(many=True, min_length=1)

    delivery_method = serializers.ChoiceField(
        choices=['delivery', 'pickup', 'digital'],
        default='delivery'
    )
    delivery_address = serializers.JSONField(required=False, default=dict)
    delivery_notes = serializers.CharField(required=False, allow_blank=True)
    delivery_fee = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        required=False,
        min_value=Decimal('0.00'),
    )
    scheduled_date = serializers.DateField(required=False)
    scheduled_time = serializers.CharField(required=False, allow_blank=True)

    payment_method = serializers.CharField(required=False, allow_blank=True)
    coupon_code = serializers.CharField(required=False, allow_blank=True)
    # Dinheiro: troco para quanto (0 = não precisa). Vale na entrega: bandeira.
    change_for = serializers.DecimalField(
        max_digits=10, decimal_places=2, required=False, allow_null=True, min_value=Decimal('0.00'),
    )
    voucher_brand = serializers.CharField(required=False, allow_blank=True, max_length=30)
    discount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        required=False,
        min_value=Decimal('0.00'),
    )
    surcharge = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        required=False,
        min_value=Decimal('0.00'),
    )
    adjustment_reason = serializers.CharField(required=False, allow_blank=True)
    notes = serializers.CharField(required=False, allow_blank=True)
    # Canal de origem da venda. Quem sabe disso é o cliente da API — o mesmo
    # endpoint serve o PDV Balcão, o drawer de pedido manual e integrações.
    # Sem ninguém dizer, o `save()` do model cai em 'web' e o relatório por
    # canal creditava o SITE por toda venda de balcão (medido em 15/ago).
    # A tradução para a coluna é do model (`_SOURCE_MAP_PREFIXES`): valor
    # desconhecido vira 'web' em vez de sujar o BI com string livre.
    source = serializers.CharField(required=False, allow_blank=True)
    # Pedido de balcão: não enviar nenhuma mensagem automática de status
    suppress_notifications = serializers.BooleanField(required=False)
    # Balcão: além da comanda da cozinha, imprimir cupom do cliente
    # (template customer_receipt) na estação 'balcao'
    print_receipt = serializers.BooleanField(required=False)

    def _resolve_store(self, validated_data):
        """Resolve store from payload, query params, or nested router kwargs."""
        import re
        request = self.context.get('request')
        view = self.context.get('view')

        store_param = validated_data.get('store')
        if not store_param and view:
            store_param = view.kwargs.get('store_pk')
        if not store_param and request:
            store_param = request.query_params.get('store')

        # Fallback: extract store slug from request path/URL
        if not store_param and request:
            # Try multiple path sources
            path = getattr(request, 'path', '') or str(request.build_absolute_uri())
            # Extract store slug from URL patterns like /api/v1/stores/{slug}/orders/
            match = re.search(r'/stores/([^/]+?)(?:/|$)', path)
            if match:
                store_param = match.group(1)

        if not store_param:
            raise serializers.ValidationError({'store': 'store is required'})

        try:
            uuid_module.UUID(str(store_param))
            store = Store.objects.filter(id=store_param).first()
        except (ValueError, AttributeError):
            store = Store.objects.filter(slug=str(store_param)).first()

        if not store:
            raise serializers.ValidationError({'store': 'Store not found'})

        # Rota aninhada manda: /stores/<loja>/orders/ com outra loja no corpo
        # gravava a venda na loja do corpo. A venda é da loja da URL.
        url_store = view.kwargs.get('store_pk') if view else None
        if url_store and str(url_store) not in (str(store.id), store.slug):
            raise serializers.ValidationError({'store': 'A loja do pedido não é a loja desta tela.'})

        if request and request.user.is_authenticated:
            from apps.stores.permissions import has_store_permission
            if not has_store_permission(request.user, store, 'orders'):
                raise serializers.ValidationError({'store': 'No access to this store'})

        return store

    def _resolver_combo(self, store, item, idx):
        """Combo do painel: valida as escolhas e o estoque como o checkout."""
        from apps.stores.models import StoreCartComboItem, StoreCombo
        from apps.stores.services import estoque_das_escolhas
        from apps.stores.validators import ComboSelectionValidator

        combo = StoreCombo.objects.filter(id=item['combo_id'], store=store, is_active=True).first()
        if not combo:
            raise serializers.ValidationError({'items': f'Combo não encontrado no item {idx + 1}'})
        selections = item.get('selections') or {}
        validador = ComboSelectionValidator(combo)
        if not validador.validate(selections):
            raise serializers.ValidationError({'items': f'{combo.name}: ' + ' '.join(validador.errors)})
        quantity = item.get('quantity', 1)
        try:
            estoque_das_escolhas.validar_disponivel(selections, quantity)
        except ValueError as e:
            raise serializers.ValidationError({'items': f'{combo.name}: {e}'})
        if combo.track_stock and combo.stock_quantity < quantity:
            raise serializers.ValidationError({'items': f'{combo.name} esgotado.'})
        unit_price = combo.compute_unit_price(selections)
        return {
            'combo': combo,
            'selections': selections,
            'quantity': quantity,
            'unit_price': unit_price,
            'subtotal': unit_price * quantity,
            'notes': item.get('notes', ''),
            # Não salvo: só para reaproveitar o snapshot das escolhas do checkout.
            'carrinho': StoreCartComboItem(combo=combo, group_selections=selections,
                                           customizations={'selections': selections}),
        }

    # O decorador é DO create (o select_for_update do estoque exige transação).
    # 28/10: um método inserido entre os dois roubou o decorador e todo pedido
    # do painel deu 500 em produção.
    @transaction.atomic
    def create(self, validated_data):
        store = self._resolve_store(validated_data)
        # A loja aceita esse jeito de receber? Esconder a opção no cardápio não
        # fecha a porta — o bot, o PDV e o POST direto passavam por aqui.
        from apps.stores.services.modo_de_recebimento import exigir_modo_permitido
        exigir_modo_permitido(store, validated_data.get('delivery_method') or '')
        endereco = validated_data.get('delivery_address')
        if isinstance(endereco, dict) and endereco:
            # Link do Maps / par de coordenadas vira nome de lugar ANTES de
            # estruturar: sem isto o `street` do pedido é a URL colada no PDV.
            from apps.stores.services.nome_do_lugar import nomear_se_for_so_um_ponto
            from apps.stores.services.endereco_estruturado import estruturar_endereco
            validated_data['delivery_address'] = estruturar_endereco(
                nomear_se_for_so_um_ponto(endereco)
            )
        request = self.context.get('request')
        items_data = validated_data.pop('items', [])
        validated_data.pop('store', None)

        subtotal = Decimal('0.00')
        resolved_items = []

        resolved_combos = []

        for idx, item in enumerate(items_data):
            if item.get('combo_id'):
                combo_linha = self._resolver_combo(store, item, idx)
                subtotal += combo_linha['subtotal']
                resolved_combos.append(combo_linha)
                continue
            product = StoreProduct.objects.filter(
                id=item['product_id'],
                store=store,
                status=StoreProduct.ProductStatus.ACTIVE,
            ).first()
            if not product:
                raise serializers.ValidationError({
                    'items': f'Product not found for item index {idx}'
                })

            quantity = item.get('quantity', 1)
            variant = None
            if item.get('variant_id'):
                variant = StoreProductVariant.objects.filter(
                    id=item['variant_id'], product=product, is_active=True,
                ).first()
                if variant is None:
                    raise serializers.ValidationError({
                        'items': f'Tamanho indisponível para {product.name}.'
                    })
            # Promoção do dia: quem cobra lê `preco_vigente()`, nunca `price`.
            # O painel já mostrava R$ 30,75 e mandava só product_id+quantity —
            # era AQUI que o pedido renascia com o valor cheio. Variante com
            # preço próprio manda (mesma regra do carrinho, StoreCartItem.unit_price).
            unit_price = (variant.price if variant is not None and variant.price
                          else product.preco_vigente()) or Decimal('0.00')
            line_subtotal = unit_price * quantity
            subtotal += line_subtotal

            resolved_items.append({
                'product': product,
                'variant': variant,
                'quantity': quantity,
                'unit_price': unit_price,
                'subtotal': line_subtotal,
                'options': item.get('options', {}),
                'notes': item.get('notes', ''),
            })

        delivery_fee = validated_data.get('delivery_fee', Decimal('0.00'))
        try:
            delivery_fee = Decimal(str(delivery_fee))
        except (ValueError, InvalidOperation):
            delivery_fee = Decimal('0.00')

        discount = validated_data.get('discount', Decimal('0.00'))
        surcharge = validated_data.get('surcharge', Decimal('0.00'))
        try:
            discount = max(Decimal('0.00'), Decimal(str(discount)))
        except (ValueError, InvalidOperation):
            discount = Decimal('0.00')
        try:
            surcharge = max(Decimal('0.00'), Decimal(str(surcharge)))
        except (ValueError, InvalidOperation):
            surcharge = Decimal('0.00')

        # Cupom (28/10): era gravado cru — sem conferir validade nem descontar.
        # Mesma conta do checkout; soma ao desconto manual do atendente.
        cupom = None
        frete_pelo_cupom = Decimal('0.00')
        codigo_do_cupom = (validated_data.get('coupon_code') or '').strip()
        if codigo_do_cupom:
            from apps.stores.models import StoreCoupon
            from apps.stores.services.checkout_service import CheckoutService
            v = CheckoutService.validate_coupon(
                store, codigo_do_cupom, subtotal, customer_phone=validated_data.get('customer_phone'),
            )
            if not v.get('valid'):
                raise serializers.ValidationError({'coupon_code': v.get('error') or 'Cupom inválido.'})
            # Cupom de frete grátis (roleta, 11/12): zera o frete deste pedido;
            # sem frete para zerar, recusa antes de gastar o cupom.
            if v.get('frete_gratis'):
                if validated_data.get('delivery_method') != 'delivery' or delivery_fee <= 0:
                    raise serializers.ValidationError(
                        {'coupon_code': 'Este pedido não tem frete para o cupom zerar.'})
                frete_pelo_cupom = delivery_fee
                delivery_fee = Decimal('0.00')
            cupom = StoreCoupon.objects.get(id=v['coupon_id'])
            # Reserva a vaga como o checkout (atômico; reverte com o pedido).
            if not cupom.increment_usage():
                raise serializers.ValidationError({'coupon_code': 'Este cupom esgotou.'})
            validated_data['coupon_code'] = v['code']
            discount += Decimal(str(v['discount'])).quantize(Decimal('0.01'))

        tax = Decimal('0.00')
        total = subtotal - discount + tax + delivery_fee + surcharge
        if total < Decimal('0.00'):
            raise serializers.ValidationError({
                'discount': 'Discount cannot make order total negative'
            })

        delivery_address = validated_data.get('delivery_address', {})
        if isinstance(delivery_address, str):
            delivery_address = {'address': delivery_address}

        customer_email = (validated_data.get('customer_email') or '').strip()
        if not customer_email:
            digits = ''.join(ch for ch in validated_data.get('customer_phone', '') if ch.isdigit())
            suffix = digits[-8:] if digits else 'cliente'
            customer_email = f'{suffix}@local.invalid'

        metadata = {}
        # Guardado CRU: 'dashboard' e 'pdv' viram a mesma coluna, e sem o
        # original não dá para distinguir os dois depois.
        canal = (validated_data.get('source') or '').strip()
        if canal:
            metadata['source'] = canal
        if validated_data.get('suppress_notifications'):
            metadata['suppress_notifications'] = True
        bandeira = (validated_data.get('voucher_brand') or '').strip().lower()
        if bandeira and validated_data.get('payment_method') == 'voucher_on_delivery':
            metadata['voucher_brand'] = bandeira
        adjustment_reason = (validated_data.get('adjustment_reason') or '').strip()
        if 'delivery_fee' in validated_data:
            metadata['manual_delivery_fee'] = {
                'amount': str(delivery_fee),
                'reason': adjustment_reason,
                'source': 'dashboard_order_create',
                'user_id': str(request.user.id) if request and request.user.is_authenticated else '',
            }
        if surcharge > 0:
            metadata['manual_surcharge'] = str(surcharge)
        if frete_pelo_cupom > 0:
            metadata['frete_pelo_cupom'] = float(frete_pelo_cupom)
        if discount > 0 or surcharge > 0 or adjustment_reason:
            metadata['manual_adjustment'] = {
                'discount': str(discount),
                'surcharge': str(surcharge),
                'reason': adjustment_reason,
            }

        customer_record = CustomerIdentityService.sync_checkout_customer(
            store=store,
            customer_name=validated_data['customer_name'],
            email=customer_email,
            phone=validated_data['customer_phone'],
            delivery_method=validated_data.get('delivery_method', 'delivery'),
            delivery_address=delivery_address,
        )
        customer_user = customer_record.get('user')
        store_customer = customer_record.get('store_customer')
        # Telefone no lugar do nome não vai para o pedido quando o cadastro
        # conhece o nome de verdade (Marleny, 05/10).
        validated_data['customer_name'] = CustomerIdentityService.nome_para_pedido(
            validated_data['customer_name'],
            phone=validated_data['customer_phone'],
            user=customer_user,
        )

        if store_customer:
            metadata['customer'] = {
                'user_id': str(customer_user.id) if customer_user else '',
                'store_customer_id': str(store_customer.id),
                'source': 'dashboard_order_create',
            }

        order = StoreOrder.objects.create(
            store=store,
            customer=customer_user,
            customer_name=validated_data['customer_name'],
            customer_email=customer_email,
            customer_phone=validated_data['customer_phone'],
            status=StoreOrder.OrderStatus.PENDING,
            payment_status=StoreOrder.PaymentStatus.PENDING,
            subtotal=subtotal,
            discount=discount,
            coupon_code=validated_data.get('coupon_code', ''),
            tax=tax,
            delivery_fee=delivery_fee,
            # Na coluna, e não só no metadata: a NF-e e o recalculate_totals
            # leem daqui. Fora dela, a nota da Ivoneth (19/10) somou só os
            # itens contra o total cheio e a SEFAZ recusou ("ausência de troco").
            surcharge_value=surcharge,
            surcharge_reason=adjustment_reason[:255] if surcharge > 0 else '',
            total=total,
            payment_method=validated_data.get('payment_method', ''),
            change_for=(validated_data.get('change_for')
                        if validated_data.get('payment_method') == 'cash' else None),
            delivery_method=validated_data.get('delivery_method', 'delivery'),
            delivery_address=delivery_address,
            delivery_notes=validated_data.get('delivery_notes', ''),
            scheduled_date=validated_data.get('scheduled_date'),
            scheduled_time=validated_data.get('scheduled_time', ''),
            customer_notes=validated_data.get('customer_notes') or validated_data.get('notes', ''),
            metadata=metadata,
            # Quem lançou: base do ranking "Atendentes" (Equipe e entregas).
            # Ninguém gravava — 51 pedidos de PDV da Cê em 30 dias sem dono (22/10).
            created_by_staff=request.user if request and request.user.is_authenticated else None,
        )

        if cupom is not None:
            from apps.stores.services.checkout_service import CheckoutService
            CheckoutService.record_coupon_redemption(order, cupom)

        # Trava e valida o estoque ANTES de decrementar. Este caminho (PDV/painel)
        # só tinha copiado o UPDATE com F() do storefront, não a validação com
        # lock que vem antes dele — então uma venda de balcão de 5 unidades num
        # produto com 2 levava stock_quantity a -3 em silêncio (o campo é
        # IntegerField, sem piso). A partir daí `is_in_stock` vira False e o item
        # some do cardápio web E do bot, e a reposição parte do número negativo.
        # O select_for_update também fecha a corrida com um checkout web em voo.
        agrupado = {}
        por_variante = {}
        for item in resolved_items:
            if not item['product'].track_stock:
                continue
            # Com tamanho escolhido o estoque é o da variante (igual ao checkout).
            if item['variant'] is not None:
                por_variante[item['variant'].id] = por_variante.get(item['variant'].id, 0) + item['quantity']
            else:
                agrupado[item['product'].id] = agrupado.get(item['product'].id, 0) + item['quantity']
        if por_variante:
            for v in StoreProductVariant.objects.select_for_update().select_related('product').filter(
                    id__in=list(por_variante)):
                if not v.product.allow_backorder and v.stock_quantity < por_variante[v.id]:
                    raise serializers.ValidationError({
                        'items': f'Estoque insuficiente de {v.product.name} ({v.name}): '
                                 f'disponível {v.stock_quantity}, pedido {por_variante[v.id]}'
                    })
        if agrupado:
            travados = {
                p.id: p
                for p in StoreProduct.objects.select_for_update().filter(id__in=list(agrupado))
            }
            for pid, qtd in agrupado.items():
                p = travados.get(pid)
                if p and not p.allow_backorder and p.stock_quantity < qtd:
                    raise serializers.ValidationError({
                        'items': f'Estoque insuficiente de {p.name}: '
                                 f'disponível {p.stock_quantity}, pedido {qtd}'
                    })

        stock_changed = False
        for item in resolved_items:
            StoreOrderItem.objects.create(
                order=order,
                product=item['product'],
                variant=item['variant'],
                product_name=item['product'].name,
                variant_name=item['variant'].name if item['variant'] else '',
                sku=(item['variant'].sku if item['variant'] else '') or item['product'].sku,
                unit_price=item['unit_price'],
                quantity=item['quantity'],
                subtotal=item['subtotal'],
                options=item['options'],
                notes=item['notes'],
            )

            # Baixa de estoque — mesmo comportamento do checkout do storefront
            # (checkout_service). Sem isso, venda de balcão/PDV não dava baixa.
            if item['product'].track_stock and item['variant'] is not None:
                from django.db.models import F
                StoreProductVariant.objects.filter(id=item['variant'].id).update(
                    stock_quantity=F('stock_quantity') - item['quantity'])
            elif item['product'].track_stock:
                from django.db.models import F
                StoreProduct.objects.filter(id=item['product'].id).update(
                    stock_quantity=F('stock_quantity') - item['quantity'],
                    sold_count=F('sold_count') + item['quantity'],
                )
                from apps.stores.services.pausa_por_estoque import pausar_se_zerou
                pausar_se_zerou([item['product'].id])
                stock_changed = True

        # Combos: mesma gravação do checkout (linha vendável + escolhas) e
        # cada sabor escolhido sai do estoque dele.
        if resolved_combos:
            from django.db.models import F
            from apps.stores.models import StoreCombo, StoreOrderComboItem
            from apps.stores.services import estoque_das_escolhas
            from apps.stores.services.checkout_service import CheckoutService
            for c in resolved_combos:
                combo = c['combo']
                order_item = StoreOrderItem.objects.create(
                    order=order, product=None, variant=None,
                    product_name=f"Combo: {combo.name}", variant_name='', sku='',
                    unit_price=c['unit_price'], quantity=c['quantity'], subtotal=c['subtotal'],
                    options={'selections': c['selections']}, notes=c['notes'],
                )
                snapshot = CheckoutService.build_combo_selection_snapshot(c['carrinho'])
                order_combo = StoreOrderComboItem.objects.create(
                    order=order, order_item=order_item, combo=combo, quantity=c['quantity'],
                    group_selections=snapshot['group_selections'],
                    selected_variant_ids=snapshot['selected_variant_ids'],
                    selected_variants_data=snapshot['selected_variants_data'],
                    display_data={
                        'combo_name': combo.name,
                        'unit_price': str(c['unit_price']),
                        'customizations': {'selections': c['selections']},
                        'groups': snapshot['display_groups'],
                        estoque_das_escolhas.MARCA: True,
                    },
                )
                if estoque_das_escolhas.baixar(order_combo):
                    stock_changed = True
                if combo.track_stock:
                    StoreCombo.objects.filter(id=combo.id).update(
                        stock_quantity=F('stock_quantity') - c['quantity']
                    )

        if stock_changed:
            from apps.stores.services.checkout_service import _invalidate_agent_menu_safe
            store_id = order.store_id
            transaction.on_commit(lambda: _invalidate_agent_menu_safe(store_id))

        from apps.stores.services.print_service import enqueue_order_print_job
        transaction.on_commit(
            lambda order_id=order.id: enqueue_order_print_job(
                StoreOrder.objects.get(id=order_id)
            )
        )

        if validated_data.get('print_receipt'):
            from apps.stores.models.printing import StorePrintJob
            transaction.on_commit(
                lambda order_id=order.id: enqueue_order_print_job(
                    StoreOrder.objects.get(id=order_id),
                    station='balcao',
                    template=StorePrintJob.Template.CUSTOMER_RECEIPT,
                )
            )

        return order


class StoreOrderUpdateSerializer(serializers.ModelSerializer):
    """Serializer para atualizar status + dados editáveis do pedido (sem itens)."""

    # Silencia as notificações automáticas de WhatsApp deste pedido (balcão).
    # Gravado em metadata para não exigir migração nem expor metadata inteiro
    # à escrita (clobber de manual_payment etc.).
    suppress_notifications = serializers.BooleanField(required=False, write_only=True)

    class Meta:
        model = StoreOrder
        fields = [
            'status', 'payment_status', 'internal_notes',
            'tracking_code', 'tracking_url', 'carrier',
            # Fase 2 — agendamento + dados do pedido (sem itens/total)
            'scheduled_date', 'scheduled_time',
            'customer_name', 'customer_phone', 'delivery_address', 'customer_notes',
            'suppress_notifications',
        ]
        extra_kwargs = {
            'scheduled_date': {'required': False, 'allow_null': True},
            'scheduled_time': {'required': False, 'allow_blank': True},
            'customer_name': {'required': False},
            'customer_phone': {'required': False},
            # M-2: aceitar null explícito sem 400; M-1: rejeitar não-dicionário
            'delivery_address': {'required': False, 'allow_null': True},
            'customer_notes': {'required': False, 'allow_blank': True},
        }

    def validate_delivery_address(self, value):
        """M-1+M-2: null vira {}; não-dicionário é rejeitado com 400."""
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise serializers.ValidationError(
                'delivery_address deve ser um objeto JSON (dicionário), não um valor escalar.'
            )
        return value

    def validate_payment_status(self, value):
        """Pagamento não muda por PATCH — só pelos endpoints dedicados.

        O PATCH gravava o campo cru: sem trava de PIX vencido, sem
        select_for_update contra clique duplo, sem crédito de fidelidade.
        """
        if self.instance is not None and value != self.instance.payment_status:
            raise serializers.ValidationError(
                'Use POST /mark_paid/ ou /update_payment_status/ para mudar o pagamento.'
            )
        return value

    def update(self, instance, validated_data):
        suppress = validated_data.pop('suppress_notifications', None)
        if suppress is not None:
            metadata = instance.metadata if isinstance(instance.metadata, dict) else {}
            metadata['suppress_notifications'] = suppress
            instance.metadata = metadata
        # Status por PATCH passa pela mesma porta do dropdown: valida a
        # transição e, ao cancelar, devolve estoque/cupom e liquida o pagamento.
        # Gravar o campo cru pulava tudo isso.
        # Tudo ou nada: transição recusada não deixa os outros campos gravados.
        from django.db import transaction
        novo_status = validated_data.pop('status', None)
        validated_data.pop('payment_status', None)
        with transaction.atomic():
            instance = super().update(instance, validated_data)
            if novo_status is not None and novo_status != instance.status:
                from apps.stores.services.order_service import OrderService
                resultado = OrderService().update_status(instance, novo_status, notify_customer=True)
                if not resultado.get('success'):
                    raise serializers.ValidationError({'status': resultado.get('error')})
                instance.refresh_from_db()
        return instance


class StoreOrderItemOpSerializer(serializers.Serializer):
    """Uma operação sobre itens do pedido na edição."""
    op = serializers.ChoiceField(choices=['add', 'add_custom', 'update', 'remove'])
    item_id = serializers.UUIDField(required=False)
    product_id = serializers.UUIDField(required=False)
    quantity = serializers.IntegerField(min_value=1, required=False)
    # Item fora do cardápio (add_custom) e correção do item na nota (update).
    name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    unit_price = serializers.DecimalField(
        max_digits=10, decimal_places=2, required=False, min_value=Decimal('0.00'))

    def validate(self, attrs):
        op = attrs['op']
        if op == 'add' and not attrs.get('product_id'):
            raise serializers.ValidationError("op 'add' exige product_id.")
        if op == 'add_custom':
            if not (attrs.get('name') or '').strip():
                raise serializers.ValidationError('Informe o nome do item.')
            if attrs.get('unit_price') is None:
                raise serializers.ValidationError('Informe o valor do item.')
        if 'name' in attrs:
            attrs['name'] = attrs['name'].strip()
        if op in ('update', 'remove') and not attrs.get('item_id'):
            raise serializers.ValidationError(f"op '{op}' exige item_id.")
        if op in ('add', 'add_custom', 'update') and not attrs.get('quantity'):
            raise serializers.ValidationError(f"op '{op}' exige quantity.")
        return attrs


class StoreOrderAdjustSerializer(serializers.Serializer):
    """Valida o corpo do POST /orders/{id}/adjust/ (todos os campos opcionais)."""
    discount = serializers.DecimalField(
        max_digits=10, decimal_places=2, required=False, min_value=Decimal('0.00'))
    discount_reason = serializers.CharField(required=False, allow_blank=True)
    surcharge_value = serializers.DecimalField(
        max_digits=8, decimal_places=2, required=False, min_value=Decimal('0.00'))
    surcharge_reason = serializers.CharField(required=False, allow_blank=True)
    delivery_fee = serializers.DecimalField(
        max_digits=10, decimal_places=2, required=False, min_value=Decimal('0.00'))
    item_ops = StoreOrderItemOpSerializer(many=True, required=False)
    # Carlos (27/10): o bot marcou entrega para quem ia retirar e o painel não
    # tinha como trocar. Endereço novo é recotado; frete digitado vence.
    delivery_method = serializers.ChoiceField(choices=['delivery', 'pickup'], required=False)
    delivery_address = serializers.DictField(required=False)
    # '' tira o cupom (e o desconto dele, se nenhum desconto vier junto).
    coupon_code = serializers.CharField(required=False, allow_blank=True, max_length=50)


class StoreCustomerAddressSerializer(serializers.ModelSerializer):
    """Endereço relacional do cliente (StoreCustomerAddress)."""
    id = serializers.UUIDField(required=False)

    class Meta:
        model = StoreCustomerAddress
        fields = [
            'id', 'label', 'street', 'number', 'complement',
            'neighborhood', 'city', 'state', 'zip_code', 'reference', 'is_default',
        ]


def nome_de_exibicao(customer) -> str:
    """Empresa: nome fantasia, senão razão social. Pessoa física: '' (usa o
    nome do cadastro)."""
    if customer.tipo_pessoa == StoreCustomer.TipoPessoa.JURIDICA:
        return (customer.nome_fantasia or customer.razao_social or '').strip()
    return ''


def nome_de_exibicao_dos_dados(dados: dict) -> str:
    if dados.get('tipo_pessoa') == StoreCustomer.TipoPessoa.JURIDICA:
        return (dados.get('nome_fantasia') or dados.get('razao_social') or '').strip()
    return ''


def ClienteJaCadastrado(cliente):
    from apps.core.exceptions import ConflictError
    return ConflictError(
        'Já existe um cliente com este telefone nesta loja.',
        code='cliente_existente',
        details={'cliente_id': str(cliente.id)},
    )


class StoreCustomerSerializer(serializers.ModelSerializer):
    """Serializer do StoreCustomer. `name` é gravável e resolve o auth.User."""

    user_email = serializers.CharField(source='user.email', read_only=True)
    user_name = serializers.SerializerMethodField()
    default_address = serializers.SerializerMethodField()
    name = serializers.CharField(write_only=True, required=False, allow_blank=True)
    address_list = StoreCustomerAddressSerializer(many=True, required=False)
    # Aceita com máscara ("11.222.333/0001-81"); o validate guarda só dígitos.
    documento = serializers.CharField(required=False, allow_blank=True, max_length=20)

    class Meta:
        model = StoreCustomer
        fields = [
            'id', 'store', 'user', 'user_email', 'user_name', 'name',
            'phone', 'whatsapp', 'email',
            'tipo_pessoa', 'documento', 'razao_social', 'nome_fantasia', 'inscricao_estadual',
            'instagram', 'twitter', 'facebook',
            'addresses', 'default_address_index', 'default_address',
            'address_list',
            'total_orders', 'total_spent', 'last_order_at',
            'gasto_real', 'pedidos_reais', 'dias_sem_comprar', 'intervalo_de_costume', 'perfil',
            'tags', 'notes',
            'accepts_marketing', 'marketing_opt_in_at',
            'created_at', 'updated_at', 'is_active'
        ]
        read_only_fields = [
            'id', 'store', 'user', 'total_orders', 'total_spent', 'last_order_at',
            'gasto_real', 'pedidos_reais', 'dias_sem_comprar', 'intervalo_de_costume', 'perfil',
            'created_at', 'updated_at'
        ]

    # ── Campos derivados dos PEDIDOS, não dos contadores ──────────────────
    #
    # `total_spent`, `total_orders` e `last_order_at` são gravados por signal.
    # Em 07/ago, 12 dos 78 clientes da Cê Saladas estavam errados: a lista
    # somava R$ 2.726,01 e os pedidos somavam R$ 2.613,21. Contador
    # denormalizado que ninguém reconcilia sempre diverge — pedido editado,
    # cancelado depois de pago, restauração de backup.
    #
    # Os campos antigos ficam (há consumidor que os lê); estes é que a tela usa.

    gasto_real = serializers.SerializerMethodField()
    pedidos_reais = serializers.SerializerMethodField()
    dias_sem_comprar = serializers.SerializerMethodField()
    intervalo_de_costume = serializers.SerializerMethodField()
    perfil = serializers.SerializerMethodField()

    def get_intervalo_de_costume(self, obj):
        """De quantos em quantos dias o cliente costuma pedir.

        Média entre a primeira e a última compra. `None` com menos de 2
        pedidos: um pedido só não tem ritmo. É a régua do "hora de pedir" —
        20 dias sem pedir é normal para quem pede todo mês e alarme para quem
        pede toda semana.
        """
        n = int(getattr(obj, '_pedidos_reais', 0) or 0)
        primeira = getattr(obj, '_primeira_compra', None)
        ultima = getattr(obj, '_ultima_compra', None)
        if n < 2 or not primeira or not ultima:
            return None
        return max(1, round((ultima - primeira).total_seconds() / 86400 / (n - 1)))

    def get_gasto_real(self, obj):
        return float(getattr(obj, '_gasto_real', 0) or 0)

    def get_pedidos_reais(self, obj):
        return int(getattr(obj, '_pedidos_reais', 0) or 0)

    def get_dias_sem_comprar(self, obj):
        """Dias desde a última compra que conta como receita.

        `None` — e não 0 — para quem nunca comprou: zero lê como "comprou
        hoje", mentira perigosa numa lista ordenada por reengajamento.
        """
        ultima = getattr(obj, '_ultima_compra', None)
        if not ultima:
            return None
        from apps.stores.metrics import hoje_local
        return (hoje_local() - ultima.astimezone().date()).days

    def get_perfil(self, obj):
        """Classificação por número de pedidos, com régua explícita.

        novo 0–1 · ocasional 2–4 · vip 5+. Sem régua, "VIP" é rótulo mágico
        que ninguém consegue explicar nem contestar.
        """
        n = int(getattr(obj, '_pedidos_reais', 0) or 0)
        if n >= 5:
            return 'vip'
        if n >= 2:
            return 'ocasional'
        return 'novo'

    def get_user_name(self, obj):
        if obj.tipo_pessoa == StoreCustomer.TipoPessoa.JURIDICA:
            exibicao = nome_de_exibicao(obj)
            if exibicao:
                return exibicao
        full = f"{obj.user.first_name} {obj.user.last_name}".strip()
        # Rede de segurança: nunca expõe placeholder ("Desconhecido"). Cai no
        # telefone (a UI mostra o número), como manda o CLAUDE.md.
        if not full or CustomerIdentityService.is_placeholder_name(obj.user.first_name):
            return obj.phone or obj.user.email or None
        return full

    def get_default_address(self, obj):
        return obj.get_default_address()

    def _sync_address_list(self, customer, addresses):
        """Replace-all por id: atualiza os com id, cria os sem id, apaga os ausentes."""
        existing = {str(a.id): a for a in customer.address_list.all()}
        incoming_ids = set()
        for addr in addresses:
            addr_id = addr.get('id')
            if addr_id and str(addr_id) in existing:
                obj = existing[str(addr_id)]
                for field, value in addr.items():
                    if field == 'id':
                        continue
                    setattr(obj, field, value)
                obj.save()
                incoming_ids.add(str(addr_id))
            else:
                payload = {k: v for k, v in addr.items() if k != 'id'}
                StoreCustomerAddress.objects.create(customer=customer, **payload)
        # apaga os que sumiram do payload
        for old_id, obj in existing.items():
            if old_id not in incoming_ids:
                obj.delete()

    def validate(self, attrs):
        from apps.fiscal.documents import cnpj_valido, cpf_valido, limpar
        inst = self.instance
        tipo = attrs.get('tipo_pessoa') or (inst.tipo_pessoa if inst else StoreCustomer.TipoPessoa.FISICA)
        erros = {}
        if 'documento' in attrs:
            doc = limpar(attrs['documento'])
            attrs['documento'] = doc
            if doc:
                if tipo == StoreCustomer.TipoPessoa.JURIDICA and not cnpj_valido(doc):
                    erros['documento'] = 'CNPJ inválido — confira o número.'
                elif tipo == StoreCustomer.TipoPessoa.FISICA and not cpf_valido(doc):
                    erros['documento'] = 'CPF inválido — confira o número.'
        if tipo == StoreCustomer.TipoPessoa.JURIDICA:
            razao = attrs.get('razao_social', inst.razao_social if inst else '')
            if not (razao or '').strip():
                erros['razao_social'] = 'Informe a razão social.'
        if erros:
            raise serializers.ValidationError(erros)
        return attrs

    @staticmethod
    def _gravar_nome(user, customer, name):
        """Empresa não é partida em nome/sobrenome ("HOA" / "COMERCIO DE
        MOVEIS LTDA"); pessoa física segue o split de sempre."""
        if customer.tipo_pessoa == StoreCustomer.TipoPessoa.JURIDICA:
            user.first_name, user.last_name = nome_de_exibicao(customer)[:150], ''
        elif name is not None:
            user.first_name, user.last_name = CustomerIdentityService.split_name(name)
        else:
            return
        user.save(update_fields=['first_name', 'last_name'])

    @staticmethod
    def _ligar_identidade(customer):
        """Liga o cadastro da loja à identidade que a busca do novo pedido lê.

        Sem isto o cliente criado aqui não aparecia no novo pedido até o
        primeiro pedido pelo checkout (HOA COMERCIO, 27/10).
        """
        from apps.users.models import UnifiedUser
        nome = nome_de_exibicao(customer) or f"{customer.user.first_name} {customer.user.last_name}".strip()
        uu = customer.unified_user
        if uu is None and customer.phone:
            try:
                uu, _ = UnifiedUser.resolve(phone=customer.phone, name=nome, django_user=customer.user)
            except ValueError:
                return
            customer.unified_user = uu
            customer.save(update_fields=['unified_user'])
        if uu is not None and nome and uu.name != nome:
            uu.name = nome
            uu.save(update_fields=['name'])

    def create(self, validated_data):
        from apps.core.utils import normalize_phone_number
        address_list = validated_data.pop('address_list', None)
        name = validated_data.pop('name', '')
        store = validated_data.get('store')
        phone = validated_data.get('phone', '') or validated_data.get('whatsapp', '')
        # Telefone já cadastrado NESTA loja: apontar o cadastro, não
        # sobrescrever. Antes o get_or_create devolvia o antigo, renomeava a
        # pessoa, apagava os endereços dela e a tela dizia "Cliente criado".
        if phone and store is not None:
            normal = normalize_phone_number(phone) or phone
            existente = StoreCustomer.objects.filter(store=store, phone__in={normal, phone}).first()
            if existente is not None:
                raise ClienteJaCadastrado(existente)
        with transaction.atomic():
            user, _profile, _created = CustomerIdentityService.resolve_user(
                phone=phone or '',
                full_name=name or nome_de_exibicao_dos_dados(validated_data),
                create=True,
            )
            validated_data['user'] = user
            existente = StoreCustomer.objects.filter(store=store, user=user).first()
            if existente is not None:
                raise ClienteJaCadastrado(existente)
            customer = StoreCustomer.objects.create(**validated_data)
            self._gravar_nome(user, customer, None)
            if address_list is not None:
                self._sync_address_list(customer, address_list)
            self._ligar_identidade(customer)
            return customer

    def update(self, instance, validated_data):
        address_list = validated_data.pop('address_list', None)
        name = validated_data.pop('name', None)
        with transaction.atomic():
            instance = super().update(instance, validated_data)
            if name is not None or instance.tipo_pessoa == StoreCustomer.TipoPessoa.JURIDICA:
                self._gravar_nome(instance.user, instance, name)
                full = nome_de_exibicao(instance) or f"{instance.user.first_name} {instance.user.last_name}".strip()
                # O pedido guarda o nome como SNAPSHOT (customer_name) do momento
                # da criação. Corrigir o cliente não reescreve pedidos passados —
                # daí a comanda continuava "Desconhecido". Propaga o nome novo só
                # para os pedidos DESTE cliente cujo snapshot ainda é placeholder
                # (nunca sobrescreve um nome real digitado no pedido).
                if full and instance.user_id:
                    from apps.stores.models import StoreOrder
                    from django.db.models import Q
                    StoreOrder.objects.filter(customer=instance.user).filter(
                        Q(customer_name__icontains='desconhecido')
                        | Q(customer_name='')
                        | Q(customer_name__istartswith='cliente_')
                    ).update(customer_name=full)
            # A identidade CANÔNICA é UnifiedUser.name — é o que a comanda, o
            # CRM e a criação de pedido leem. Liga quem ainda não tem.
            self._ligar_identidade(instance)
            if address_list is not None:
                self._sync_address_list(instance, address_list)
            return instance


class StoreStatsSerializer(serializers.Serializer):
    """Serializer for store statistics."""
    
    orders = serializers.DictField()
    revenue = serializers.DictField()
    products = serializers.DictField()
    customers = serializers.DictField()
    daily_orders = serializers.ListField()


# =============================================================================
# CART SERIALIZERS
# =============================================================================

from apps.stores.models import StoreCart, StoreCartItem, StoreCartComboItem, StoreCombo, StoreProductType


class StoreCartItemSerializer(serializers.ModelSerializer):
    """Serializer for cart items."""
    
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_image = serializers.SerializerMethodField()
    variant_name = serializers.CharField(source='variant.name', read_only=True, allow_null=True)
    unit_price = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    subtotal = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    # O checkout lê "só retirada" daqui para já marcar retirada.
    regras_de_venda = serializers.JSONField(source='product.regras_de_venda', read_only=True)
    # Item já em oferta fica fora do cupom e do desconto de retirada — o
    # cardápio usa isto para somar igual ao checkout.
    em_oferta = serializers.SerializerMethodField()
    
    class Meta:
        model = StoreCartItem
        fields = [
            'id', 'product', 'product_name', 'product_image', 'regras_de_venda', 'em_oferta',
            'variant', 'variant_name',
            'quantity', 'unit_price', 'subtotal',
            'options', 'notes',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def get_product_image(self, obj):
        return obj.product.get_main_image_url()

    def get_em_oferta(self, obj):
        return bool(obj.product and obj.product.em_oferta_do_dia)


class StoreCartComboItemSerializer(serializers.ModelSerializer):
    """Serializer for cart combo items with group selections."""

    combo_name = serializers.SerializerMethodField()
    combo_image = serializers.SerializerMethodField()
    unit_price = serializers.SerializerMethodField()
    subtotal = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    selected_variants_data = serializers.SerializerMethodField()

    class Meta:
        model = StoreCartComboItem
        fields = [
            'id', 'combo', 'combo_name', 'combo_image',
            'quantity', 'unit_price', 'subtotal',
            'group_selections', 'selected_variants_data', 'customizations', 'notes',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_combo_name(self, obj):
        return obj.effective_name

    def get_combo_image(self, obj):
        return obj.combo.get_image_url() if obj.combo else None

    def get_unit_price(self, obj):
        return str(obj.effective_price)

    def get_selected_variants_data(self, obj):
        if not obj.combo_id:
            return []
        from apps.stores.services.checkout_service import CheckoutService
        # Resolve o snapshot de TODOS os combos do carrinho de uma vez (nº
        # constante de queries) e cacheia — este método roda por item.
        cache = getattr(self, '_selection_snapshot_cache', None)
        if cache is None or obj.id not in cache:
            siblings = [ci for ci in obj.cart.combo_items.all() if ci.combo_id] if obj.cart_id else []
            if obj.id not in {ci.id for ci in siblings}:
                siblings.append(obj)
            cache = CheckoutService.build_combo_selection_snapshots(siblings)
            self._selection_snapshot_cache = cache
        return cache[obj.id]['selected_variants_data']


class StoreCartSerializer(serializers.ModelSerializer):
    """Serializer for shopping cart."""
    
    items = StoreCartItemSerializer(many=True, read_only=True)
    combo_items = StoreCartComboItemSerializer(many=True, read_only=True)
    subtotal = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    item_count = serializers.IntegerField(read_only=True)
    store_name = serializers.CharField(source='store.name', read_only=True)
    
    class Meta:
        model = StoreCart
        fields = [
            'id', 'store', 'store_name', 'user',
            'items', 'combo_items',
            'subtotal', 'item_count', 'is_active',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'user', 'created_at', 'updated_at']


class AddToCartSerializer(serializers.Serializer):
    """Serializer for adding items to cart."""
    
    product_id = serializers.UUIDField(required=False)
    combo_id = serializers.UUIDField(required=False)
    variant_id = serializers.UUIDField(required=False, allow_null=True)
    quantity = serializers.IntegerField(min_value=1, default=1)
    options = serializers.DictField(required=False, default=dict)
    notes = serializers.CharField(required=False, allow_blank=True, default='')
    
    def validate(self, data):
        if not data.get('product_id') and not data.get('combo_id'):
            raise serializers.ValidationError("product_id ou combo_id é obrigatório")
        return data


class UpdateCartItemSerializer(serializers.Serializer):
    """Serializer for updating cart item quantity."""
    
    quantity = serializers.IntegerField(min_value=0)


# =============================================================================
# CHECKOUT SERIALIZERS
# =============================================================================

class CheckoutSerializer(serializers.Serializer):
    """Serializer for checkout process."""

    # Customer info
    customer_name = serializers.CharField(max_length=255)
    customer_email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)
    customer_phone = serializers.CharField(max_length=20)
    
    # Delivery info
    delivery_method = serializers.ChoiceField(choices=['delivery', 'pickup'], default='delivery')
    delivery_address = serializers.DictField(required=False)
    delivery_notes = serializers.CharField(required=False, allow_blank=True, default='')
    distance_km = serializers.DecimalField(max_digits=7, decimal_places=2, required=False, allow_null=True)
    
    # Payment
    payment_method = serializers.ChoiceField(
        choices=['pix', 'card', 'cash', 'card_on_delivery', 'voucher', 'voucher_link'], default='pix')
    
    # Coupon
    coupon_code = serializers.CharField(required=False, allow_blank=True, default='')
    
    # Notes
    notes = serializers.CharField(required=False, allow_blank=True, default='')


class CheckoutResponseSerializer(serializers.Serializer):
    """Serializer for checkout response."""
    
    success = serializers.BooleanField()
    order_id = serializers.UUIDField(required=False)
    order_number = serializers.CharField(required=False)
    
    # Payment info
    payment_id = serializers.CharField(required=False)
    payment_status = serializers.CharField(required=False)
    
    # PIX data
    pix_code = serializers.CharField(required=False)
    pix_qr_code = serializers.CharField(required=False)
    pix_expiration = serializers.DateTimeField(required=False)
    
    # Redirect URL (for card payments)
    redirect_url = serializers.URLField(required=False)
    
    # Totals
    subtotal = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)
    delivery_fee = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)
    discount = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)
    total = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)
    
    # Error
    error = serializers.CharField(required=False)


# =============================================================================
# CATALOG SERIALIZERS
# =============================================================================

class CatalogProductTypeSerializer(serializers.ModelSerializer):
    """Lightweight product type serializer for public catalog (no store/products_count)."""

    class Meta:
        model = StoreProductType
        fields = [
            'id', 'name', 'slug', 'description',
            'icon', 'image', 'custom_fields',
            'sort_order', 'is_active', 'show_in_menu',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


def _descricao_curta_da_opcao(produto, limite=140):
    """1ª frase/parágrafo do prato, para a linha do seletor de combo.

    O Combo Família lista 26 pratos: cada linha precisa caber em duas linhas
    de texto, então vem a curta (ou o 1º parágrafo da completa), cortada sem
    partir palavra.
    """
    texto = (produto.short_description or '').strip()
    if not texto:
        texto = (produto.description or '').strip().split('\n\n')[0].strip()
    texto = ' '.join(texto.split())
    if len(texto) <= limite:
        return texto
    return texto[:limite].rsplit(' ', 1)[0].rstrip(' ,.;:') + '…'


def _opcao_disponivel(produto, rastreia):
    """Mesma regra de StoreProduct.disponiveis(), em memória (prefetch)."""
    if not produto.is_active or produto.status != produto.ProductStatus.ACTIVE:
        return False
    if produto.paused_until and produto.paused_until > timezone.now():
        return False
    return not (rastreia and (produto.stock_quantity or 0) <= 0)


def build_combo_groups(obj, somente_disponiveis=False):
    """Monta os grupos de um combo com opções (variantes E/OU produtos).

    Compartilhado entre StoreComboSerializer (admin) e PublicComboSerializer
    (storefront) para garantir paridade do contrato de exibição.

    `somente_disponiveis` (vitrine): opção desativada, pausada ou zerada sai da
    lista. O painel recebe todas para o dono poder reativar ou tirar do grupo.
    """
    groups_data = []
    for group in sorted(obj.groups.all(), key=lambda g: g.position):
        anchor_price = group.product.price if group.product_id else 0
        variants = []
        for limit in group.variant_limits.all():
            variant = limit.variant
            v_prod = getattr(variant, 'product', None)
            v_tracks = bool(getattr(v_prod, 'track_stock', False)) and not bool(getattr(v_prod, 'allow_backorder', False))
            if somente_disponiveis and (
                not variant.is_active or (v_tracks and (variant.stock_quantity or 0) <= 0)
            ):
                continue
            variants.append({
                'variant_id': str(variant.id),
                'name': variant.name,
                'variant_name': variant.name,
                'price': float(variant.price or anchor_price),
                'price_override': float(limit.price_override) if limit.price_override else None,
                # Combo fixo: quanto a escolha soma ao preço do combo.
                'acrescimo': float(limit.acrescimo or 0),
                # stock=None (ilimitado) quando não rastreia estoque/permite backorder;
                # senão o modal desabilita a opção achando que está esgotada.
                'stock': (variant.stock_quantity if v_tracks else None),
                'max_selections': limit.max_selections,
                # Endereço completo: a vitrine roda em outro domínio e "/media/..."
                # relativo vira 404 lá (fotos quebradas no detalhe do combo).
                'image_url': build_absolute_media_url(variant.image.url if variant.image else variant.image_url),
            })

        # Opções de PRODUTO (escolha entre vários produtos no grupo)
        product_options = []
        for opt in sorted(group.product_options.all(), key=lambda o: o.position):
            p = opt.product
            # Mesmo caminho do produto fora do combo (endereço completo).
            p_img = p.get_main_image_url()
            p_tracks = bool(getattr(p, 'track_stock', False)) and not bool(getattr(p, 'allow_backorder', False))
            if somente_disponiveis and not _opcao_disponivel(p, p_tracks):
                continue
            product_options.append({
                'product_id': str(p.id),
                'name': p.name,
                'price': float(opt.price_override) if opt.price_override is not None else float(p.price),
                'price_override': float(opt.price_override) if opt.price_override is not None else None,
                'acrescimo': float(opt.acrescimo or 0),
                # stock=None (ilimitado) p/ produto sob encomenda (track_stock=False) —
                # senão o modal trata como esgotado e desabilita a opção do combo.
                'stock': (p.stock_quantity if p_tracks else None),
                'max_selections': opt.max_selections,
                'image_url': p_img,
                # Com preço próprio no combo, quantidade e preço vêm do grupo:
                # a descrição de venda do avulso ("Embalagem com 50 un") mente.
                'description': '' if opt.price_override is not None else _descricao_curta_da_opcao(p),
                # Grupo cadastrado sem título vira "Bebidas"/"Sobremesas" na
                # vitrine pela categoria comum das opções (07/10: o modal
                # mostrava ": selecione pelo menos 1 item" três vezes).
                'categoria': p.category.name if getattr(p, 'category_id', None) and p.category else '',
            })

        groups_data.append({
            'id': str(group.id),
            'product_id': str(group.product.id) if group.product_id else None,
            'product_name': group.product.name if group.product_id else (group.title or ''),
            'title': group.title or (group.product.name if group.product_id else ''),
            'is_required': group.is_required,
            'min_selections': group.min_selections,
            'max_selections': group.max_selections,
            'allow_duplicate_variants': group.allow_duplicate_variants,
            'position': group.position,
            'variant_limits': variants,
            'product_options': product_options,
        })

    return groups_data


def _acrescimo_da_opcao(valor) -> Decimal:
    """Acréscimo da opção do combo: número >= 0 com 2 casas; resto vira 0.
    Negativo viraria desconto escondido numa escolha."""
    from decimal import InvalidOperation
    try:
        numero = Decimal(str(valor).replace(',', '.')) if valor not in (None, '') else Decimal('0')
    except (InvalidOperation, ValueError, TypeError):
        return Decimal('0.00')
    if not numero.is_finite() or numero < 0:
        return Decimal('0.00')
    return numero.quantize(Decimal('0.01'))


class StoreComboSerializer(serializers.ModelSerializer):
    """Serializer for combos with product groups."""

    groups = serializers.JSONField(required=False)
    # image_url é o URLField gravável do model (não method field): permite que o
    # dash salve a imagem do combo por URL. A saída final é normalizada em
    # to_representation via get_image_url() do model.
    savings = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    savings_percentage = serializers.IntegerField(read_only=True)
    catalog_role = serializers.SerializerMethodField()
    merchandising_flags = serializers.SerializerMethodField()

    class Meta:
        model = StoreCombo
        fields = [
            'id', 'store', 'name', 'slug', 'description',
            'price', 'compare_at_price', 'savings', 'savings_percentage',
            'image', 'image_url',
            'is_active', 'is_brinde', 'featured',
            'track_stock', 'stock_quantity', 'dynamic_pricing',
            # `metadata` guarda loyalty_units e `inclui` (o brinde fixo que o
            # agente de WhatsApp lê). Sem ele nos fields, o painel não tinha
            # como cadastrar e o dado só entrava por shell.
            'metadata', 'category',
            'groups', 'catalog_role', 'merchandising_flags',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_category(self, categoria):
        if categoria is None:
            return None
        store = self.instance.store if self.instance else None
        if store is None:
            store_id = self.initial_data.get('store') if hasattr(self, 'initial_data') else None
            if store_id and str(categoria.store_id) != str(store_id):
                raise serializers.ValidationError('Categoria de outra loja.')
            return categoria
        if categoria.store_id != store.id:
            raise serializers.ValidationError('Categoria de outra loja.')
        return categoria

    def validate(self, data):
        from apps.stores.services.preco_zero import checar_preco_zero
        inst = self.instance
        if inst is None or any(k in data for k in ('price', 'is_active', 'is_brinde', 'dynamic_pricing')):
            # Preço dinâmico: o base pode ser 0 e o total vem dos itens escolhidos.
            if not data.get('dynamic_pricing', inst.dynamic_pricing if inst else False):
                checar_preco_zero(
                    data.get('price', inst.price if inst else None),
                    data.get('is_active', inst.is_active if inst else True),
                    data.get('is_brinde', inst.is_brinde if inst else False),
                )
        return data

    def get_image_url(self, obj):
        return obj.get_image_url()

    def get_catalog_role(self, obj):
        return 'bundle'

    def get_merchandising_flags(self, obj):
        return {
            'is_featured': bool(obj.featured),
            'is_upsell': False,
            'is_cross_sell': True,
            'category_slug': 'combos',
            'product_type_slug': 'combo',
        }

    def get_groups(self, obj):
        """Retorna grupos com opções (variantes E/OU produtos) para seleção.

        `context['vitrine']`: o catálogo público reaproveita este serializer;
        lá a opção desativada/pausada/zerada não vai.
        """
        return build_combo_groups(obj, somente_disponiveis=bool(self.context.get('vitrine')))

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['image_url'] = instance.get_image_url()
        data['groups'] = self.get_groups(instance)
        return data

    def _sync_groups(self, combo, groups_data):
        from apps.stores.models.combo_group import (
            ComboProductGroup,
            ComboProductGroupVariantLimit,
            ComboProductGroupProductOption,
        )

        combo.groups.all().delete()
        for idx, group_data in enumerate(groups_data or []):
            product_id = group_data.get('product') or group_data.get('product_id')
            product_options = group_data.get('product_options') or []
            # Grupo de VARIANTES tem produto-âncora; grupo de PRODUTOS tem
            # product_options (sem âncora). Pula só o grupo totalmente vazio.
            if not product_id and not product_options:
                continue
            group = ComboProductGroup.objects.create(
                combo=combo,
                product_id=product_id or None,
                title=group_data.get('title') or '',
                is_required=group_data.get('is_required', True),
                min_selections=group_data.get('min_selections', 1),
                max_selections=group_data.get('max_selections', 1),
                allow_duplicate_variants=group_data.get('allow_duplicate_variants', False),
                position=group_data.get('position', idx),
            )
            for limit_data in group_data.get('variant_limits') or []:
                variant_id = limit_data.get('variant') or limit_data.get('variant_id')
                if not variant_id:
                    continue
                ComboProductGroupVariantLimit.objects.create(
                    group=group,
                    variant_id=variant_id,
                    max_selections=limit_data.get('max_selections') or 1,
                    price_override=limit_data.get('price_override') or None,
                    acrescimo=_acrescimo_da_opcao(limit_data.get('acrescimo')),
                )
            for pos, opt_data in enumerate(product_options):
                opt_product_id = opt_data.get('product') or opt_data.get('product_id')
                if not opt_product_id:
                    continue
                ComboProductGroupProductOption.objects.create(
                    group=group,
                    product_id=opt_product_id,
                    max_selections=opt_data.get('max_selections') or 1,
                    price_override=opt_data.get('price_override') or None,
                    acrescimo=_acrescimo_da_opcao(opt_data.get('acrescimo')),
                    position=opt_data.get('position', pos),
                )

    @transaction.atomic
    def create(self, validated_data):
        groups_data = validated_data.pop('groups', None)
        combo = super().create(validated_data)
        if groups_data is not None:
            self._sync_groups(combo, groups_data)
        return combo

    @transaction.atomic
    def update(self, instance, validated_data):
        groups_data = validated_data.pop('groups', None)
        combo = super().update(instance, validated_data)
        if groups_data is not None:
            self._sync_groups(combo, groups_data)
        return combo



class StoreCatalogSerializer(serializers.Serializer):
    """Serializer for store catalog."""

    store = StoreSerializer()
    categories = StoreCategorySerializer(many=True)
    product_types = CatalogProductTypeSerializer(many=True)
    products = StoreProductSerializer(many=True)
    combos = StoreComboSerializer(many=True)
    featured_products = StoreProductSerializer(many=True)


# =============================================================================
# COUPON SERIALIZERS
# =============================================================================

from apps.stores.models import StoreCoupon, StoreDeliveryZone, StoreOrderComboItem, StoreBioLink


class ParceiroDoCupomMixin(serializers.Serializer):
    """Os dois campos que transformam um cupom em parceria.

    "Cupom ACADEMIAFIT, vincular o cliente X, ele ganha 3% de cada compra do
    cupom" — o modelo de parceria de bairro: a academia divulga o código, o
    aluno ganha desconto, e a academia acumula saldo proporcional ao que os
    alunos gastaram.

    POR QUE CAMPOS NOMEADOS E NÃO `metadata` CRU. Abrir o JSON inteiro para
    escrita deixaria o painel gravar qualquer chave no cupom, inclusive as que
    outras partes do sistema leem. Aqui entra exatamente o que faz sentido
    pedir, com validação.

    O TELEFONE É NORMALIZADO NA ENTRADA. O crédito casa por STRING lá na
    frente: "(63) 99990-0011" digitado aqui e "5563999900011" gravado pelo
    checkout são a mesma pessoa e não casariam. O parceiro divulgaria o cupom
    o mês inteiro e não receberia nada — sem erro em lugar nenhum, que é o
    modo de falha mais caro deste sistema.
    """

    parceiro_phone = serializers.CharField(
        required=False, allow_blank=True, write_only=False,
        help_text='Celular de quem divulga o cupom e recebe a comissão.',
    )
    parceiro_percent = serializers.CharField(
        required=False, allow_blank=True, write_only=False,
        help_text='% de cada venda do cupom para o parceiro. Vazio = taxa da loja.',
    )

    def validate_parceiro_phone(self, valor):
        bruto = (valor or '').strip()
        if not bruto:
            return ''  # vazio DESVINCULA: parceria acaba
        from apps.core.utils import normalize_phone_number
        numero = normalize_phone_number(bruto)
        # Telefone incompleto vira parceiro que nunca recebe. Recusar aqui é a
        # única chance de alguém perceber.
        if not numero or len(''.join(filter(str.isdigit, numero))) < 12:
            raise serializers.ValidationError(
                'Celular do parceiro incompleto. Use DDD + número.'
            )
        return numero

    def validate_parceiro_percent(self, valor):
        bruto = str(valor or '').strip().replace(',', '.')
        if not bruto:
            return ''
        from decimal import Decimal, InvalidOperation
        try:
            taxa = Decimal(bruto)
        except (InvalidOperation, TypeError, ValueError):
            raise serializers.ValidationError('Use um número, ex.: 3')
        if not (Decimal('0') <= taxa <= Decimal('100')):
            raise serializers.ValidationError('A comissão precisa ficar entre 0 e 100%.')
        return bruto

    # `metadata` é compartilhado com outras chaves (origem de importação, por
    # exemplo). Mesclar em vez de sobrescrever: trocar o dicionário inteiro
    # apagaria o que este serializer nem sabe que existe.
    def _guardar_parceiro(self, instancia, dados):
        mudou = False
        metadata = dict(instancia.metadata or {})
        for campo, chave in (('parceiro_phone', 'owner_phone'),
                             ('parceiro_percent', 'owner_percent')):
            if campo not in dados:
                continue
            valor = dados.pop(campo)
            mudou = True
            if valor:
                metadata[chave] = valor
            else:
                metadata.pop(chave, None)
        if mudou:
            instancia.metadata = metadata
            instancia.save(update_fields=['metadata'])
        return instancia

    def create(self, validated_data):
        parceiro = {
            k: validated_data.pop(k)
            for k in ('parceiro_phone', 'parceiro_percent')
            if k in validated_data
        }
        return self._guardar_parceiro(super().create(validated_data), parceiro)

    def update(self, instance, validated_data):
        parceiro = {
            k: validated_data.pop(k)
            for k in ('parceiro_phone', 'parceiro_percent')
            if k in validated_data
        }
        return self._guardar_parceiro(super().update(instance, validated_data), parceiro)

    def to_representation(self, instance):
        dados = super().to_representation(instance)
        metadata = getattr(instance, 'metadata', None) or {}
        dados['parceiro_phone'] = metadata.get('owner_phone', '')
        dados['parceiro_percent'] = str(metadata.get('owner_percent', '') or '')
        return dados


class StoreCouponSerializer(ParceiroDoCupomMixin, serializers.ModelSerializer):
    """Serializer for store coupons."""
    
    discount_type_display = serializers.CharField(source='get_discount_type_display', read_only=True)
    is_valid_now = serializers.SerializerMethodField()
    
    class Meta:
        model = StoreCoupon
        fields = [
            'id', 'store', 'code', 'description',
            'discount_type', 'discount_type_display', 'discount_value',
            'min_purchase', 'max_discount',
            'usage_limit', 'usage_limit_per_user', 'used_count',
            'is_active', 'valid_from', 'valid_until',
            'first_order_only', 'is_featured',
            'applicable_categories', 'applicable_products',
            'parceiro_phone', 'parceiro_percent',
            'is_valid_now',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'used_count', 'created_at', 'updated_at']
    
    def get_is_valid_now(self, obj):
        # Sem cliente em vista: só data/vaga/ativo (cupom da roleta não é
        # "inválido" só porque a tela não sabe o telefone de quem girou).
        valid, _ = obj.validade_basica()
        return valid


class StoreSlugOrIdField(serializers.Field):
    """Field that accepts either store UUID or slug."""
    
    def to_representation(self, value):
        return str(value.id) if value else None
    
    def to_internal_value(self, data):
        import uuid as uuid_module
        from apps.stores.models import Store
        from apps.core.permissions import user_can_access_store

        if not data:
            return None

        store = None
        try:
            uuid_module.UUID(str(data))
            store = Store.objects.filter(id=data).first()
        except (ValueError, AttributeError):
            pass

        if not store:
            store = Store.objects.filter(slug=data).first()

        if not store:
            raise serializers.ValidationError(f"Loja não encontrada: {data}")

        # Tenant gate: bloqueia acesso cross-tenant para usuários comuns.
        # Nenhuma flag de conta bypassa — nem is_staff nem is_superuser.
        request = self.context.get('request')
        if request and request.user and request.user.is_authenticated:
            if not user_can_access_store(request.user, store):
                raise serializers.ValidationError('Loja não encontrada')

        return store


class StoreCouponCreateSerializer(ParceiroDoCupomMixin, serializers.ModelSerializer):
    """Serializer for creating/updating coupons."""
    
    store = StoreSlugOrIdField(required=False, allow_null=True)
    
    class Meta:
        model = StoreCoupon
        fields = [
            'store', 'code', 'description',
            'discount_type', 'discount_value',
            'min_purchase', 'max_discount',
            'usage_limit', 'usage_limit_per_user',
            'is_active', 'valid_from', 'valid_until',
            'first_order_only', 'is_featured',
            'applicable_categories', 'applicable_products',
            'parceiro_phone', 'parceiro_percent'
        ]


class CouponValidateSerializer(serializers.Serializer):
    """Serializer for coupon validation request."""
    
    code = serializers.CharField(max_length=50)
    subtotal = serializers.DecimalField(max_digits=10, decimal_places=2)


class CouponValidateResponseSerializer(serializers.Serializer):
    """Serializer for coupon validation response."""
    
    valid = serializers.BooleanField()
    coupon_id = serializers.UUIDField(required=False)
    code = serializers.CharField(required=False)
    discount = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)
    discount_type = serializers.CharField(required=False)
    discount_value = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)
    error = serializers.CharField(required=False)


# =============================================================================
# DELIVERY ZONE SERIALIZERS
# =============================================================================

class StoreDeliveryZoneSerializer(serializers.ModelSerializer):
    """Serializer for delivery zones."""
    
    zone_type_display = serializers.CharField(source='get_zone_type_display', read_only=True)
    distance_band_display = serializers.SerializerMethodField()
    distance_label = serializers.SerializerMethodField()  # Alias for frontend compatibility
    store_name = serializers.CharField(source='store.name', read_only=True)
    
    class Meta:
        model = StoreDeliveryZone
        fields = [
            'id', 'store', 'store_name', 'name',
            'zone_type', 'zone_type_display',
            'distance_band', 'distance_band_display', 'distance_label',
            'min_km', 'max_km',
            'zip_code_start', 'zip_code_end',
            'min_minutes', 'max_minutes',
            'polygon_coordinates',
            'delivery_fee', 'min_fee', 'fee_per_km',
            'estimated_minutes', 'estimated_days',
            'color', 'is_active', 'sort_order',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def get_distance_band_display(self, obj):
        if obj.distance_band:
            return dict(StoreDeliveryZone.DISTANCE_BAND_CHOICES).get(obj.distance_band, obj.distance_band)
        return None
    
    def get_distance_label(self, obj):
        """Alias for distance_band_display for frontend compatibility."""
        return self.get_distance_band_display(obj)


class StoreDeliveryZoneCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating/updating delivery zones."""

    class Meta:
        model = StoreDeliveryZone
        fields = [
            'store', 'name', 'zone_type',
            'distance_band', 'min_km', 'max_km',
            'zip_code_start', 'zip_code_end',
            'min_minutes', 'max_minutes',
            'polygon_coordinates',
            'delivery_fee', 'min_fee', 'fee_per_km',
            'estimated_minutes', 'estimated_days',
            'color', 'is_active', 'sort_order'
        ]

    def validate_store(self, value):
        """Loja de outro dono responde "não encontrada" — a trava é única,
        em `apps.core.serializers`."""
        return checar_loja_do_usuario(self.context.get('request'), value)
class DeliveryFeeRequestSerializer(serializers.Serializer):
    """Serializer for delivery fee calculation request."""
    
    distance_km = serializers.DecimalField(max_digits=7, decimal_places=2, required=False)
    zip_code = serializers.CharField(max_length=10, required=False)
    lat = serializers.DecimalField(max_digits=10, decimal_places=7, required=False)
    lng = serializers.DecimalField(max_digits=10, decimal_places=7, required=False)


class DeliveryFeeResponseSerializer(serializers.Serializer):
    """Serializer for delivery fee calculation response."""
    
    fee = serializers.DecimalField(max_digits=10, decimal_places=2)
    zone_id = serializers.UUIDField(required=False)
    zone_name = serializers.CharField(required=False)
    estimated_minutes = serializers.IntegerField(required=False)
    available = serializers.BooleanField(default=True)
    error = serializers.CharField(required=False)


# =============================================================================
# ORDER COMBO ITEM SERIALIZER
# =============================================================================

class StoreOrderComboItemSerializer(serializers.ModelSerializer):
    """Serializer for order combo items with group selections."""

    combo_name = serializers.SerializerMethodField()
    combo_price = serializers.SerializerMethodField()

    class Meta:
        model = StoreOrderComboItem
        fields = [
            'id', 'combo', 'combo_name', 'combo_price',
            'order_item', 'quantity', 'group_selections',
            'selected_variant_ids', 'selected_variants_data',
            'display_data',
            'created_at'
        ]
        read_only_fields = ['id', 'created_at']

    def get_combo_name(self, obj):
        if obj.combo:
            return obj.combo.name
        return obj.display_data.get('combo_name', 'Combo')

    def get_combo_price(self, obj):
        if obj.combo:
            return str(obj.combo.price)
        if obj.order_item:
            return str(obj.order_item.unit_price)
        return ''


# Update StoreOrderSerializer to include combo_items
class StoreOrderFullSerializer(serializers.ModelSerializer):
    """Full serializer for StoreOrder including combo items."""
    
    items = StoreOrderItemSerializer(many=True, read_only=True)
    combo_items = StoreOrderComboItemSerializer(many=True, read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    payment_status_display = serializers.CharField(source='get_payment_status_display', read_only=True)
    delivery_method_display = serializers.CharField(source='get_delivery_method_display', read_only=True)
    store_name = serializers.CharField(source='store.name', read_only=True)
    store_slug = serializers.CharField(source='store.slug', read_only=True)
    items_count = serializers.SerializerMethodField()
    
    class Meta:
        model = StoreOrder
        fields = [
            'id', 'store', 'store_name', 'store_slug', 'order_number', 'access_token',
            'customer', 'customer_name', 'customer_email', 'customer_phone',
            'status', 'status_display', 'payment_status', 'payment_status_display',
            'subtotal', 'discount', 'coupon_code', 'tax', 'delivery_fee', 'voucher_fee', 'total',
            'payment_method', 'payment_id', 'payment_preference_id',
            'pix_code', 'pix_qr_code', 'pix_ticket_url',
            'delivery_method', 'delivery_method_display',
            'delivery_address', 'delivery_notes',
            'scheduled_date', 'scheduled_time',
            'tracking_code', 'tracking_url', 'carrier',
            'customer_notes', 'internal_notes',
            'paid_at', 'shipped_at', 'delivered_at', 'cancelled_at',
            'items', 'combo_items', 'items_count', 'metadata',
            'created_at', 'updated_at', 'is_active'
        ]
        read_only_fields = [
            'id', 'order_number', 'access_token', 'created_at', 'updated_at',
            'paid_at', 'shipped_at', 'delivered_at', 'cancelled_at'
        ]
    
    def get_items_count(self, obj):
        return len(obj.items.all())


# =============================================================================
# PUBLIC CATALOG SERIALIZERS (for storefront)
# =============================================================================

class PublicProductSerializer(serializers.ModelSerializer):
    """Public product serializer for storefront (no sensitive data)."""
    
    main_image_url = serializers.SerializerMethodField()
    category_name = serializers.CharField(source='category.name', read_only=True)
    category_slug = serializers.CharField(source='category.slug', read_only=True)
    is_on_sale = serializers.ReadOnlyField()
    discount_percentage = serializers.ReadOnlyField()
    is_in_stock = serializers.ReadOnlyField()
    is_paused = serializers.ReadOnlyField()
    
    class Meta:
        model = StoreProduct
        fields = [
            'id', 'name', 'slug', 'description', 'short_description',
            'price', 'compare_at_price',
            'is_on_sale', 'discount_percentage',
            'stock_quantity', 'is_in_stock', 'is_paused', 'regras_de_venda',
            'status', 'featured',
            'main_image_url', 'images',
            'category', 'category_name', 'category_slug',
            'attributes', 'tags'
        ]
    
    def get_main_image_url(self, obj):
        return obj.get_main_image_url()


class PublicComboSerializer(serializers.ModelSerializer):
    """Public combo serializer for storefront."""

    groups = serializers.SerializerMethodField()
    image_url = serializers.SerializerMethodField()
    savings = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    savings_percentage = serializers.IntegerField(read_only=True)
    is_in_stock = serializers.SerializerMethodField()
    category = serializers.SerializerMethodField()
    passo_a_passo = serializers.SerializerMethodField()

    class Meta:
        model = StoreCombo
        fields = [
            'id', 'name', 'slug', 'description',
            'price', 'compare_at_price', 'savings', 'savings_percentage',
            'image_url',
            'is_active', 'featured',
            'stock_quantity', 'is_in_stock', 'dynamic_pricing',
            'category', 'passo_a_passo',
            'groups'
        ]
    
    def get_image_url(self, obj):
        return obj.get_image_url()

    def get_groups(self, obj):
        """Mesmo contrato de grupos do StoreComboSerializer (variantes/produtos)."""
        return build_combo_groups(obj, somente_disponiveis=True)

    def get_is_in_stock(self, obj):
        if not obj.track_stock:
            return True
        return obj.stock_quantity > 0

    def get_passo_a_passo(self, obj):
        # Montador em passos (um grupo por tela), ligado combo a combo.
        return bool((obj.metadata or {}).get('passo_a_passo'))

    def get_category(self, obj):
        # Mesmo formato do `category` do produto: o cardápio compara os dois.
        return str(obj.category_id) if obj.category_id else None


class PublicCatalogSerializer(serializers.Serializer):
    """Public catalog serializer for storefront."""

    store = serializers.SerializerMethodField()
    categories = StoreCategorySerializer(many=True)
    product_types = CatalogProductTypeSerializer(many=True)
    products = PublicProductSerializer(many=True)
    products_by_category = serializers.DictField()
    combos = PublicComboSerializer(many=True)
    combos_destaque = PublicComboSerializer(many=True)
    featured_products = PublicProductSerializer(many=True)

    def get_store(self, obj):
        store = obj.get('store')
        if store:
            # Prova social: nota média + contagem de avaliações públicas
            from django.db.models import Avg, Count
            agg = store.reviews.filter(is_public=True).aggregate(
                avg=Avg('rating'), n=Count('id'),
            )
            avg_rating = round(agg['avg'], 1) if agg['avg'] is not None else None
            return {
                'id': str(store.id),
                'name': store.name,
                'slug': store.slug,
                'description': store.description,
                'logo_url': store.get_logo_url(),
                'primary_color': store.primary_color,
                'secondary_color': store.secondary_color,
                'phone': store.phone,
                'whatsapp_number': store.whatsapp_number,
                'address': store.address,
                'city': store.city,
                'state': store.state,
                'latitude': str(store.latitude) if store.latitude else None,
                'longitude': str(store.longitude) if store.longitude else None,
                'delivery_enabled': store.delivery_enabled,
                'pickup_enabled': store.pickup_enabled,
                'min_order_value': str(store.min_order_value),
                'default_delivery_fee': str(store.default_delivery_fee),
                'free_delivery_threshold': (
                    str(store.free_delivery_threshold) if store.free_delivery_threshold else None
                ),
                'avg_rating': avg_rating,
                'reviews_count': agg['n'],
                'is_open': store.is_open(),
            }
        return None


# =============================================================================
# BIO LINK SERIALIZERS (Link na Bio)
# =============================================================================


class BioLinkSerializer(serializers.ModelSerializer):
    """Serializer for a store's custom bio-page links."""

    store = StoreSlugOrIdField()

    class Meta:
        model = StoreBioLink
        fields = ['id', 'store', 'title', 'url', 'icon', 'icon_url', 'sort_order', 'is_active']
        read_only_fields = ['id']
