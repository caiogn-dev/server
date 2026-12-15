"""
Payment API Serializers.

Serializers for StorePayment, StorePaymentGateway, and related models.
"""
from rest_framework import serializers
from apps.stores.models import (
    StorePayment,
    StorePaymentGateway,
    StorePaymentWebhookEvent,
    StoreOrder,
)


class StorePaymentGatewaySerializer(serializers.ModelSerializer):
    """Serializer for Payment Gateway."""
    
    store_name = serializers.CharField(source='store.name', read_only=True)
    gateway_type_display = serializers.CharField(source='get_gateway_type_display', read_only=True)
    tem_credencial = serializers.SerializerMethodField()
    token_expirado = serializers.BooleanField(source='token_vencido', read_only=True)

    def get_tem_credencial(self, obj) -> bool:
        """A tela precisa distinguir "sem gateway" de "gateway sem credencial".

        🚨 Olhava SÓ `access_token`, que é onde o Mercado Pago guarda. O
        Pagar.me guarda em `api_key` — então toda loja de vale configurada
        aparecia como "sem credencial", e o lojista via a tela em branco depois
        de ter cadastrado tudo.
        """
        return bool(obj.access_token or obj.api_key or obj.api_secret)

    class Meta:
        model = StorePaymentGateway
        fields = [
            'id', 'store', 'store_name', 'name', 'gateway_type', 'gateway_type_display',
            'is_enabled', 'is_sandbox', 'is_default',
            'endpoint_url', 'webhook_url', 'configuration',
            # Credenciais: entram, nunca saem. Antes elas nem estavam aqui e o
            # `extra_kwargs` abaixo era letra morta — o endpoint existia e não
            # gravava o token, então o lojista não tinha como configurar a conta
            # dele e o dinheiro continuava indo para a plataforma.
            'api_key', 'api_secret', 'access_token', 'webhook_secret', 'public_key',
            # Só o estado, para a tela saber o que mostrar.
            # `external_account_id` é o id da conta no MP, não credencial: a tela
            # precisa dele para o lojista confirmar que autorizou a conta certa.
            'connection_type', 'tem_credencial', 'token_expirado', 'external_account_id',
            'created_at', 'updated_at', 'is_active',
        ]
        read_only_fields = [
            'id', 'created_at', 'updated_at', 'connection_type', 'external_account_id',
        ]
        extra_kwargs = {
            'api_key': {'write_only': True, 'required': False, 'allow_blank': True},
            'api_secret': {'write_only': True, 'required': False, 'allow_blank': True},
            'access_token': {'write_only': True, 'required': False, 'allow_blank': True},
            'webhook_secret': {'write_only': True, 'required': False, 'allow_blank': True},
            # `public_key` NÃO é write_only: ela é pública por definição — o
            # cardápio a entrega a todo cliente que abre o checkout. Escondê-la
            # do dono da loja não protegia nada e tirava dele a única forma de
            # conferir se cadastrou a conta certa. (Token colado à mão na conta
            # errada já quebrou o cartão em produção em 01/set.)
            'public_key': {'required': False, 'allow_blank': True},
        }

    def validate(self, attrs):
        """Credencial da Cielo no formato certo, ou erro no campo.

        Um ponto final colado no Merchant ID (30/09) passou calado, e a Cielo
        respondeu 500 no checkout sem dizer o motivo. Espaço em volta é
        limpo; qualquer outro caractere a mais é recusado aqui, na tela.
        """
        attrs = super().validate(attrs)
        tipo = attrs.get('gateway_type') or getattr(self.instance, 'gateway_type', '')
        if tipo != StorePaymentGateway.GatewayType.CIELO:
            return attrs

        from apps.stores.services import cielo_ecommerce
        erros = {}
        if 'public_key' in attrs:
            attrs['public_key'] = (attrs['public_key'] or '').strip()
            if attrs['public_key'] and not cielo_ecommerce.GUID.match(attrs['public_key']):
                erros['public_key'] = (
                    'Merchant ID inválido: são 36 caracteres no formato '
                    'xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx.'
                )
        if attrs.get('api_key'):
            attrs['api_key'] = attrs['api_key'].strip()
            if not cielo_ecommerce.MERCHANT_KEY.match(attrs['api_key']):
                erros['api_key'] = 'Merchant Key inválida: são 40 letras e números.'
        if attrs.get('api_secret'):
            attrs['api_secret'] = attrs['api_secret'].strip()
        config = attrs.get('configuration')
        if isinstance(config, dict) and 'sop_client_id' in config:
            client_id = str(config.get('sop_client_id') or '').strip()
            attrs['configuration'] = {**config, 'sop_client_id': client_id}
            if client_id and not cielo_ecommerce.GUID.match(client_id):
                erros['configuration'] = (
                    'Client ID do Silent Order Post inválido: são 36 caracteres '
                    'no formato xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx.'
                )
        if erros:
            raise serializers.ValidationError(erros)
        return attrs

    def update(self, instance, validated_data):
        # Campo de segredo em branco = "não mexi nisso". Sem esta guarda, editar
        # o nome do gateway apagaria a credencial e derrubaria o checkout.
        for campo in ('api_key', 'api_secret', 'access_token', 'webhook_secret', 'public_key'):
            if campo in validated_data and not validated_data[campo]:
                validated_data.pop(campo)
        return super().update(instance, validated_data)


class StorePaymentGatewayListSerializer(serializers.ModelSerializer):
    """Lightweight serializer for gateway lists (hides sensitive data)."""
    
    gateway_type_display = serializers.CharField(source='get_gateway_type_display', read_only=True)
    tem_credencial = serializers.SerializerMethodField()
    token_expirado = serializers.BooleanField(source='token_vencido', read_only=True)

    def get_tem_credencial(self, obj) -> bool:
        """Mesma regra do serializer de detalhe: qualquer segredo conta."""
        return bool(obj.access_token or obj.api_key or obj.api_secret)

    class Meta:
        model = StorePaymentGateway
        fields = [
            'id', 'name', 'gateway_type', 'gateway_type_display',
            'is_enabled', 'is_sandbox', 'is_default',
            # Estado da conexão — nunca o segredo.
            # `external_account_id` é o id da conta no MP, não credencial: a tela
            # precisa dele para o lojista confirmar que autorizou a conta certa.
            'connection_type', 'tem_credencial', 'token_expirado', 'external_account_id',
            # 🚨 `configuration` guarda QUAIS BANDEIRAS a loja marcou, e é esta
            # lista que o painel lê ao abrir a tela. Sem ela aqui, a tela abria
            # com tudo desmarcado — e um Salvar em seguida APAGAVA a
            # configuração real. Não guarda segredo nenhum: a única chave que
            # existe nela hoje é `voucher_brands`.
            'configuration',
            # Pública é pública — o cardápio já a entrega a todo cliente.
            'public_key',
            'created_at', 'updated_at', 'is_active',
        ]


class StorePaymentSerializer(serializers.ModelSerializer):
    """Serializer for Payment."""
    
    order_number = serializers.CharField(source='order.order_number', read_only=True)
    store_name = serializers.CharField(source='order.store.name', read_only=True)
    gateway_name = serializers.CharField(source='gateway.name', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    payment_method_display = serializers.CharField(source='get_payment_method_display', read_only=True)
    refundable_amount = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    
    class Meta:
        model = StorePayment
        fields = [
            'id', 'payment_id', 'external_id', 'external_reference',
            'order', 'order_number', 'store_name',
            'gateway', 'gateway_name',
            'status', 'status_display',
            'payment_method', 'payment_method_display',
            'amount', 'currency', 'fee', 'net_amount', 'refunded_amount', 'refundable_amount',
            'payer_email', 'payer_name', 'payer_document',
            'payment_url', 'qr_code', 'qr_code_base64', 'barcode', 'ticket_url',
            'expires_at', 'paid_at', 'refunded_at',
            'gateway_response', 'metadata',
            'error_code', 'error_message',
            'created_at', 'updated_at', 'is_active',
        ]
        read_only_fields = [
            'id', 'payment_id', 'external_id', 'net_amount', 'refunded_amount',
            'paid_at', 'refunded_at', 'created_at', 'updated_at',
        ]


class StorePaymentListSerializer(serializers.ModelSerializer):
    """Lightweight serializer for payment lists."""
    
    order_number = serializers.CharField(source='order.order_number', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    payment_method_display = serializers.CharField(source='get_payment_method_display', read_only=True)
    # Cobrança avulsa não tem pedido para se identificar: o link, o rótulo e o
    # pagador SÃO a identidade dela. Sem isso a tela lista valores anônimos.
    description = serializers.SerializerMethodField()
    # Pagamento lançado à mão (registrar-pagamento): o painel só oferece
    # "Desfazer" nesta linha. Cobrança do gateway → null.
    lancamento_manual = serializers.SerializerMethodField()

    class Meta:
        model = StorePayment
        fields = [
            'id', 'payment_id', 'external_id', 'order', 'order_number',
            'status', 'status_display', 'payment_method', 'payment_method_display',
            'amount', 'currency', 'paid_at', 'created_at',
            'payment_url', 'payer_name', 'payer_email', 'expires_at', 'description',
            'lancamento_manual',
        ]

    def get_description(self, obj):
        return (obj.metadata or {}).get('description') or ''

    def get_lancamento_manual(self, obj):
        registro = (obj.metadata or {}).get('registro_manual')
        if not isinstance(registro, dict):
            return None
        desfeito = registro.get('desfeito') if isinstance(registro.get('desfeito'), dict) else {}
        return {
            'usuario': registro.get('usuario') or '',
            'registrado_em': registro.get('registrado_em'),
            'observacao': registro.get('observacao') or '',
            'desfeito_em': desfeito.get('em'),
            'desfeito_por': desfeito.get('usuario') or None,
        }


class CreatePaymentSerializer(serializers.Serializer):
    """Serializer for creating a payment."""
    
    order_id = serializers.UUIDField(required=True)
    gateway_id = serializers.UUIDField(required=False, allow_null=True)
    amount = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True)
    payment_method = serializers.ChoiceField(
        choices=StorePayment.PaymentMethod.choices,
        required=False,
        allow_blank=True
    )
    payer_email = serializers.EmailField(required=False, allow_blank=True)
    payer_name = serializers.CharField(required=False, allow_blank=True)
    payer_document = serializers.CharField(required=False, allow_blank=True)
    metadata = serializers.JSONField(required=False, default=dict)


class ProcessPaymentSerializer(serializers.Serializer):
    """Serializer for processing a payment."""
    
    gateway_type = serializers.CharField(required=False, allow_blank=True)


class ConfirmPaymentSerializer(serializers.Serializer):
    """Serializer for confirming a payment."""
    
    external_id = serializers.CharField(required=False, allow_blank=True)
    gateway_response = serializers.JSONField(required=False, default=dict)


class FailPaymentSerializer(serializers.Serializer):
    """Serializer for failing a payment."""
    
    error_code = serializers.CharField(required=True)
    error_message = serializers.CharField(required=True)
    gateway_response = serializers.JSONField(required=False, default=dict)


class RefundPaymentSerializer(serializers.Serializer):
    """Serializer for refunding a payment."""
    
    amount = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True)
    reason = serializers.CharField(required=False, allow_blank=True)


class StorePaymentWebhookEventSerializer(serializers.ModelSerializer):
    """Serializer for Payment Webhook Event."""
    
    gateway_name = serializers.CharField(source='gateway.name', read_only=True)
    processing_status_display = serializers.CharField(source='get_processing_status_display', read_only=True)
    
    class Meta:
        model = StorePaymentWebhookEvent
        fields = [
            'id', 'gateway', 'gateway_name', 'payment', 'order',
            'event_id', 'event_type',
            'processing_status', 'processing_status_display',
            'payload', 'headers',
            'processed_at', 'retry_count', 'error_message',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class PaymentByOrderSerializer(serializers.Serializer):
    """Serializer for getting payments by order."""
    
    order_id = serializers.UUIDField(required=True)
