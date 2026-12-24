"""
Langchain Service for Agent management - Fixed for Kimi Coding API
"""
import json
import time
import uuid
import logging
import re
import unicodedata
from decimal import Decimal
from typing import List, Dict, Any, Optional

from django.conf import settings
from django.core.cache import cache
from django.db import models
from langchain_core.messages import HumanMessage, SystemMessage, AIMessage, ToolMessage
from langchain_core.tools import tool
from langchain_community.chat_message_histories import RedisChatMessageHistory

from apps.core.exceptions import BaseAPIException
from apps.whatsapp.pedir_localizacao import PEDIR_LOCALIZACAO, REGRA_LLM_PEDIR_LOCALIZACAO
from ..models import Agent, AgentConversation, AgentMessage
from .llm_cost import accumulate_usage, estimate_cost_brl

logger = logging.getLogger(__name__)

_MENU_CTX_TTL = 60 * 30  # 30 min; invalidação por signal garante frescor


def menu_context_cache_key(store_id) -> str:
    return f"agent:menu_ctx:{store_id}"


def invalidate_menu_context(store_id) -> None:
    if store_id:
        cache.delete(menu_context_cache_key(store_id))


def remove_accents(text):
    """Remove combining diacritics from text to avoid encoding issues with some LLM APIs."""
    if not text:
        return text
    return ''.join(
        c for c in unicodedata.normalize('NFD', text)
        if unicodedata.category(c) != 'Mn'
    )


def memoria_do_agente(agent, session_id: str) -> Optional[RedisChatMessageHistory]:
    """A memória Redis do agente para uma sessão.

    Fonte única da chave: o pipeline de regex (`UnifiedService`) grava aqui
    os turnos dos handlers para a IA ler a MESMA conversa que o cliente vê.
    """
    if not getattr(agent, 'use_memory', False):
        return None
    try:
        redis_url = getattr(settings, 'REDIS_URL', 'redis://localhost:6379/0')
        return RedisChatMessageHistory(
            session_id=f"agent_{agent.id}_{session_id}",
            url=redis_url,
            ttl=agent.memory_ttl,
        )
    except Exception:
        logger.exception("Erro ao criar memória do agente")
        return None


def texto_ao_cliente_do_pix(pix_data: Dict[str, Any]) -> str:
    """O que o CLIENTE lê quando não há PIX a mandar.

    A `message` do `_get_pending_pix_payment` é escrita para o agente (no caso
    do pedido pago, ela manda não cobrar). No atalho de pagamento ela ia direto
    ao WhatsApp do cliente.
    """
    if pix_data.get('paid'):
        return (
            f"✅ O pagamento do pedido #{pix_data.get('order_number')} já está confirmado! "
            "Não precisa pagar de novo. 😊"
        )
    return pix_data.get('message') or 'Nenhum PIX pendente encontrado.'


class LangchainService:
    """Service for managing Langchain agents."""

    def __init__(self, agent: Agent):
        self.agent = agent
        self.llm = self._create_llm()
        self.redis_client = self._create_redis_client()

    def _create_redis_client(self):
        import redis
        redis_url = getattr(settings, 'REDIS_URL', 'redis://localhost:6379/0')
        return redis.from_url(redis_url, decode_responses=True)

    def _create_llm(self):
        """Create Langchain LLM instance based on provider."""
        provider = self.agent.provider

        # ── Resolve API key: agent DB > provider-specific env var ─────────────
        _ENV_API_KEY = {
            Agent.AgentProvider.KIMI:     'KIMI_API_KEY',
            Agent.AgentProvider.OPENAI:   'OPENAI_API_KEY',
            Agent.AgentProvider.ANTHROPIC: 'ANTHROPIC_API_KEY',
            Agent.AgentProvider.NVIDIA:   'NVIDIA_API_KEY',
            Agent.AgentProvider.OLLAMA:   None,
        }
        env_key_name = _ENV_API_KEY.get(provider)
        api_key = self.agent.api_key or (
            getattr(settings, env_key_name, '') if env_key_name else ''
        ) or 'ollama'  # Ollama não requer key real

        # ── Resolve base URL: agent DB > provider-specific env var > hardcoded ─
        _ENV_BASE_URL = {
            Agent.AgentProvider.KIMI:     ('KIMI_BASE_URL',     'https://api.moonshot.cn/v1'),
            Agent.AgentProvider.OPENAI:   ('OPENAI_BASE_URL',   'https://api.openai.com/v1'),
            Agent.AgentProvider.ANTHROPIC: ('ANTHROPIC_BASE_URL', 'https://api.anthropic.com'),
            Agent.AgentProvider.NVIDIA:   ('NVIDIA_API_BASE_URL', 'https://integrate.api.nvidia.com/v1'),
            Agent.AgentProvider.OLLAMA:   ('OLLAMA_BASE_URL',   'http://localhost:11434/v1'),
        }
        env_url_name, default_url = _ENV_BASE_URL.get(provider, (None, ''))
        base_url = self.agent.base_url or (
            getattr(settings, env_url_name, '') if env_url_name else ''
        ) or default_url

        # Strip trailing endpoint paths that admins sometimes accidentally include.
        # ChatOpenAI appends /chat/completions automatically — if the stored base_url
        # already contains it we get a doubled path like /v1/chat/completions/chat/completions.
        for _suffix in ('/chat/completions', '/completions', '/v1/chat/completions'):
            if base_url.rstrip('/').endswith(_suffix):
                base_url = base_url.rstrip('/')[:-(len(_suffix))].rstrip('/')
                logger.warning(
                    '[LLM] base_url contained endpoint suffix — stripped to: %s', base_url
                )
                break

        if not api_key and provider != Agent.AgentProvider.OLLAMA:
            raise BaseAPIException(
                f"API Key não configurada para o agente (provider={provider}). "
                "Configure no Django Admin ou via variável de ambiente."
            )

        logger.debug(
            '[LLM] Creating %s | model=%s | base_url=%s | key_set=%s',
            provider, self.agent.model_name, base_url, bool(api_key),
        )

        # Use ChatOpenAI for Kimi (OpenAI-compatible API)
        if provider == Agent.AgentProvider.KIMI:
            from langchain_openai import ChatOpenAI
            return ChatOpenAI(
                model=self.agent.model_name,
                temperature=self.agent.temperature,
                max_tokens=self.agent.max_tokens,
                timeout=self.agent.timeout,
                api_key=api_key,
                base_url=base_url,
                default_headers={
                    'Content-Type': 'application/json; charset=utf-8',
                    'Accept': 'application/json',
                },
            )
        # Use ChatAnthropic for Anthropic API
        elif provider == Agent.AgentProvider.ANTHROPIC:
            from langchain_anthropic import ChatAnthropic
            return ChatAnthropic(
                model=self.agent.model_name,
                temperature=self.agent.temperature,
                max_tokens=self.agent.max_tokens,
                timeout=self.agent.timeout,
                api_key=api_key,
                anthropic_api_url=base_url,
            )
        # Use ChatOpenAI for OpenAI
        elif provider == Agent.AgentProvider.OPENAI:
            from langchain_openai import ChatOpenAI
            return ChatOpenAI(
                model=self.agent.model_name,
                temperature=self.agent.temperature,
                max_tokens=self.agent.max_tokens,
                timeout=self.agent.timeout,
                api_key=api_key,
                base_url=base_url or None,
            )
        # Use ChatOpenAI for Ollama (OpenAI-compatible API)
        elif provider == Agent.AgentProvider.OLLAMA:
            from langchain_openai import ChatOpenAI
            return ChatOpenAI(
                model=self.agent.model_name,
                temperature=self.agent.temperature,
                max_tokens=self.agent.max_tokens,
                timeout=self.agent.timeout,
                api_key=api_key,
                base_url=base_url,
            )
        # Use ChatOpenAI for NVIDIA (OpenAI-compatible NIM API)
        elif provider == Agent.AgentProvider.NVIDIA:
            from langchain_openai import ChatOpenAI
            from apps.agents.runtime.modelos import corpo_extra_do_modelo, modelo_vivo, MODELO_PADRAO
            # Passa pela escada: o agente gravado com um modelo que o provedor
            # aposentou (super-120b, 410 desde 03/10) não pode derrubar o bot.
            model_name = modelo_vivo(
                self.agent.model_name or getattr(settings, 'NVIDIA_MODEL_NAME', MODELO_PADRAO)
            )
            # A família nemotron-3 raciocina por padrão e, com max_tokens=700,
            # gastava o orçamento inteiro pensando: em 17/09 o raciocínio em
            # inglês chegou inteiro a uma cliente. Desligado: 1,8s em vez de
            # 24,6s, resposta completa e tool calling intacto (medido 18/09).
            return ChatOpenAI(
                model=model_name,
                temperature=self.agent.temperature,
                max_tokens=self.agent.max_tokens,
                timeout=self.agent.timeout,
                api_key=api_key,
                base_url=base_url,
                extra_body=corpo_extra_do_modelo(model_name) or None,
            )
        else:
            raise BaseAPIException(f"Provedor não suportado: {provider}")

    def _get_memory(self, session_id: str) -> Optional[RedisChatMessageHistory]:
        """Get conversation memory from Redis."""
        return memoria_do_agente(self.agent, session_id)

    def _generate_session_id(self) -> str:
        """Generate a unique session ID."""
        return str(uuid.uuid4())

    def _normalize_runtime_text(self, value: str) -> str:
        if not value:
            return ''
        normalized = unicodedata.normalize('NFD', value.lower())
        normalized = ''.join(ch for ch in normalized if unicodedata.category(ch) != 'Mn')
        return re.sub(r'[^a-z0-9\s]', ' ', normalized).strip()

    def _message_mentions_product(self, message: str, store=None) -> bool:
        if not store or not message:
            return False
        normalized_message = self._normalize_runtime_text(message)
        if len(normalized_message) < 3:
            return False
        try:
            from apps.stores.models import StoreProduct

            products = StoreProduct.objects.filter(
                store=store,
                is_active=True,
            ).exclude(tags__contains=['ingrediente']).only('name')

            for product in products:
                normalized_name = self._normalize_runtime_text(product.name)
                if not normalized_name:
                    continue
                if normalized_name in normalized_message or normalized_message in normalized_name:
                    return True
        except Exception as exc:
            logger.warning('[AGENT] Product match lookup failed: %s', exc)
        return False

    def _match_fixed_delivery_zone_from_text(self, message: str, store=None) -> Optional[Dict[str, Any]]:
        """Match store metadata fixed delivery zones from customer text."""
        if not store or not message:
            return None

        metadata = getattr(store, 'metadata', None) or {}
        zones = metadata.get('fixed_price_zones') or []
        normalized_message = self._normalize_runtime_text(message)
        for zone in zones:
            keywords = list(zone.get('keywords') or [])
            if zone.get('name'):
                keywords.append(zone['name'])
            for keyword in keywords:
                normalized_keyword = self._normalize_runtime_text(keyword)
                if normalized_keyword and normalized_keyword in normalized_message:
                    return zone
        return None

    def _looks_like_delivery_address(self, message: str) -> bool:
        """Detect address-like text before the LLM has a chance to invent a fee."""
        normalized = self._normalize_runtime_text(message)
        if not normalized:
            return False

        address_terms = (
            'quadra', ' alameda ', ' rua ', ' avenida ', ' av ', ' lote ',
            ' q ', ' qi ', ' sul', ' norte', ' cep ', ' palmas',
        )
        has_number = bool(re.search(r'\b\d{1,5}\b', normalized))
        has_address_term = any(term in f' {normalized} ' for term in address_terms)
        has_palmas_zip = bool(re.search(r'\b77\d{3}\s?\d{3}\b', normalized))
        has_plano_diretor_quadra = bool(re.search(r'\b\d{3}\s*(sul|norte)\b', normalized))
        return (has_number and has_address_term) or has_palmas_zip or has_plano_diretor_quadra

    def _format_brl(self, value: float) -> str:
        return f"R$ {float(value):.2f}".replace('.', ',')

    def _phone_candidates(self, phone_number: str) -> List[str]:
        """Return canonical phone variants used across WhatsApp, users and orders."""
        if not phone_number:
            return []

        try:
            from apps.core.utils import normalize_phone_number

            normalized = normalize_phone_number(phone_number)
        except Exception:
            normalized = ''

        digits = re.sub(r'\D', '', phone_number or '')
        variants = [
            phone_number,
            digits,
            normalized,
            f"+{normalized}" if normalized else '',
        ]

        if digits.startswith('55'):
            variants.append(digits[2:])
        elif digits:
            variants.append(f"55{digits}")
            variants.append(f"+55{digits}")

        return [value for value in dict.fromkeys(v for v in variants if v)]

    def _format_address_for_context(self, address: Any) -> str:
        """Format address dicts/strings compactly for agent context."""
        if not address:
            return ''
        if isinstance(address, str):
            return address
        if not isinstance(address, dict):
            return str(address)

        if address.get('formatted'):
            return str(address['formatted'])

        parts = [
            address.get('street') or address.get('address') or address.get('raw_address'),
            address.get('number'),
            address.get('complement'),
            address.get('neighborhood'),
            address.get('city'),
            address.get('state'),
            address.get('zip_code'),
        ]
        return ', '.join(str(part) for part in parts if part)

    def _is_store_identity_name(self, name: str, store=None) -> bool:
        """Return True when a supposed customer name is actually the store identity."""
        normalized_name = self._normalize_runtime_text(name)
        if not normalized_name:
            return False

        blocked = {'cliente whatsapp', 'cliente', 'desconhecido'}
        if normalized_name in blocked:
            return True

        candidates = []
        if store:
            candidates.extend([
                getattr(store, 'name', ''),
                getattr(store, 'slug', ''),
                getattr(store, 'whatsapp_number', ''),
            ])
        try:
            for account in self.agent.accounts.all()[:3]:
                candidates.extend([
                    getattr(account, 'name', ''),
                    getattr(account, 'display_phone_number', ''),
                    getattr(account, 'phone_number', ''),
                ])
        except Exception:
            pass

        for candidate in candidates:
            normalized_candidate = self._normalize_runtime_text(candidate)
            if normalized_candidate and normalized_name == normalized_candidate:
                return True

        return False

    def _build_customer_context(
        self,
        *,
        phone_number: str,
        conversation_id: Optional[str] = None,
        store=None,
    ) -> str:
        """
        Build factual CRM/order context for the current customer.

        This context is intentionally read-only. It lets the agent answer who the
        customer is and what they bought before, but explicitly forbids reusing
        old orders as the current cart without a new confirmation.
        """
        phone_candidates = self._phone_candidates(phone_number)
        if not phone_candidates and not conversation_id:
            return ''

        try:
            from django.db.models import Count
            from apps.conversations.models import Conversation
            from apps.stores.models import StoreCustomer, StoreOrder
            from apps.users.models import UnifiedUser
        except Exception as exc:
            logger.error("[AGENT CONTEXT] Error importing customer context models: %s", exc)
            return ''

        name_candidates: List[str] = []
        saved_addresses: List[str] = []

        try:
            if conversation_id:
                conv = Conversation.objects.filter(id=conversation_id).first()
                if conv:
                    if conv.contact_name:
                        name_candidates.append(conv.contact_name)
                    if conv.phone_number:
                        phone_candidates.extend(self._phone_candidates(conv.phone_number))
                    if conv.wa_id:
                        phone_candidates.extend(self._phone_candidates(conv.wa_id))
        except Exception as exc:
            logger.warning("[AGENT CONTEXT] Conversation customer lookup failed: %s", exc)

        phone_candidates = [value for value in dict.fromkeys(phone_candidates) if value]

        try:
            store_customer_qs = StoreCustomer.objects.filter(
                models.Q(phone__in=phone_candidates) | models.Q(whatsapp__in=phone_candidates)
            ).select_related('store', 'user')
            if store:
                store_customer_qs = store_customer_qs.filter(store=store)

            for store_customer in store_customer_qs[:3]:
                full_name = store_customer.user.get_full_name() or getattr(store_customer.user, 'email', '')
                if (
                    full_name
                    and '@pastita.local' not in full_name
                    and not self._is_store_identity_name(full_name, store=store)
                ):
                    name_candidates.append(full_name)
                for addr in store_customer.address_list.order_by('-is_default', '-created_at')[:2]:
                    formatted = self._format_address_for_context({
                        'street': addr.street,
                        'number': addr.number,
                        'neighborhood': addr.neighborhood,
                        'city': addr.city,
                        'state': addr.state,
                        'formatted': addr.formatted,
                    })
                    if formatted:
                        saved_addresses.append(formatted)
        except Exception as exc:
            logger.warning("[AGENT CONTEXT] StoreCustomer lookup failed: %s", exc)

        try:
            for user in UnifiedUser.objects.filter(phone_number__in=phone_candidates)[:3]:
                if (
                    user.name
                    and user.name.lower() != 'desconhecido'
                    and not self._is_store_identity_name(user.name, store=store)
                ):
                    name_candidates.append(user.name)
        except Exception as exc:
            logger.warning("[AGENT CONTEXT] UnifiedUser lookup failed: %s", exc)

        try:
            order_qs = StoreOrder.objects.filter(customer_phone__in=phone_candidates)
            if store:
                order_qs = order_qs.filter(store=store)

            order_qs = order_qs.select_related('store').prefetch_related('items').order_by('-created_at')
            recent_orders = list(order_qs[:5])
            if not recent_orders and not name_candidates and not saved_addresses:
                return ''

            if recent_orders:
                for order in recent_orders:
                    if order.customer_name and not self._is_store_identity_name(order.customer_name, store=store):
                        name_candidates.append(order.customer_name)
                    # Retirada grava o endereço DA LOJA no pedido — não é do cliente.
                    if order.delivery_method in ('pickup', 'digital'):
                        continue
                    formatted = self._format_address_for_context(order.delivery_address)
                    if formatted:
                        saved_addresses.append(formatted)

            total_orders = order_qs.count()
            stats = order_qs.order_by().values('status').annotate(count=Count('id'))
            status_counts = {row['status']: row['count'] for row in stats}
            successful_count = sum(
                status_counts.get(status, 0)
                for status in ('paid', 'confirmed', 'preparing', 'ready', 'out_for_delivery', 'delivered', 'completed')
            )
            cancelled_count = status_counts.get('cancelled', 0)

            customer_name = next(
                (
                    name.strip() for name in name_candidates
                    if name and name.strip()
                    and name.strip().lower() != 'desconhecido'
                    and not self._is_store_identity_name(name, store=store)
                ),
                '',
            )
            lines = [
                "👤 CONTEXTO DO CLIENTE (dados reais do CRM/pedidos):",
            ]
            # Pedido de hoje que ainda não terminou NÃO é histórico: é o assunto
            # da conversa. Até 19/10 ele vinha misturado na lista de antigos,
            # sob "use apenas como histórico" — e a Mavi, com o pedido em
            # preparo, ouviu "o que você gostaria de pedir hoje?" três vezes.
            em_andamento = self._pedidos_em_andamento(recent_orders)
            if em_andamento:
                lines.append(
                    "🟢 PEDIDO EM ANDAMENTO (feito há pouco — é dele que o cliente está falando):"
                )
                for order in em_andamento:
                    lines.append("  - " + self._linha_do_pedido(order, com_hora=True))
                lines.append(
                    "• O cliente JÁ fez este pedido. Se ele cumprimentar, perguntar do pedido, "
                    "disser que já pediu ou perguntar sobre buscar/retirar ou entrega, responda "
                    "sobre ESTE pedido: o status e o próximo passo. Não pergunte o que ele quer "
                    "pedir nem peça o número do pedido."
                )
            lines.append(
                "• Pedidos antigos abaixo são histórico/identidade: não trate pedido antigo como "
                "pedido atual sem confirmação nova."
            )
            if customer_name:
                lines.append(f"• Nome provável: {customer_name}")
            if phone_candidates:
                lines.append(f"• Telefones equivalentes: {', '.join(phone_candidates[:4])}")
            lines.append(
                f"• Total de pedidos encontrados: {total_orders}"
                f" ({successful_count} ativos/concluídos, {cancelled_count} cancelados)"
            )

            unique_addresses = []
            for address in saved_addresses:
                if address and address not in unique_addresses:
                    unique_addresses.append(address)
            if unique_addresses:
                lines.append("• Endereço salvo/mais recente: " + unique_addresses[0])

            if recent_orders:
                lines.append("• Pedidos recentes:")
                for order in recent_orders:
                    if order in em_andamento:
                        continue
                    lines.append("  - " + self._linha_do_pedido(order))

            return "\n".join(lines)
        except Exception as exc:
            logger.error("[AGENT CONTEXT] Error loading customer order history: %s", exc)
            return ''

    #: Status em que o pedido já terminou — não é mais assunto da conversa.
    _STATUS_FINAIS = {'delivered', 'completed', 'cancelled', 'refunded', 'failed'}

    def _pedidos_em_andamento(self, pedidos) -> list:
        """Pedidos das últimas 24 h que ainda não terminaram.

        A janela existe porque pedido esquecido em "pendente" (PIX que nunca
        foi pago) não pode virar, dias depois, "o pedido de que você fala".
        """
        from datetime import timedelta

        from django.utils import timezone as dj_tz

        limite = dj_tz.now() - timedelta(hours=24)
        return [
            p for p in pedidos
            if p.status not in self._STATUS_FINAIS and p.created_at and p.created_at >= limite
        ]

    def _linha_do_pedido(self, order, com_hora: bool = False) -> str:
        """Uma linha do pedido para o contexto da IA, em português.

        Retirada diz "RETIRADA na loja" e não mostra endereço: o endereço
        gravado num pedido de retirada é o DA LOJA, e aparecia como
        "endereço: Q. 112 Sul" — a IA lia como entrega.
        """
        from django.utils import timezone as dj_tz

        items = ", ".join(
            f"{item.quantity}x {item.product_name}"
            for item in order.items.all()[:5]
        ) or "sem itens salvos"
        quando = dj_tz.localtime(order.created_at)
        data = quando.strftime('%d/%m/%Y às %H:%M' if com_hora else '%d/%m/%Y')
        if order.delivery_method in ('pickup', 'digital'):
            entrega = "RETIRADA na loja"
        else:
            address = self._format_address_for_context(order.delivery_address)
            entrega = f"ENTREGA em {address}" if address else "ENTREGA"
        return (
            f"#{order.order_number} em {data}: {items} | total R$ {order.total} | {entrega}"
            f" | status: {order.get_status_display().lower()}"
            f" | pagamento: {order.get_payment_status_display().lower()}"
        )

    _PECA_LOCALIZACAO = (
        "Não consegui localizar esse endereço no mapa.\n\n"
        + PEDIR_LOCALIZACAO
    )

    def _cotar_endereco(self, store, texto: str) -> Dict[str, Any]:
        """Frete de endereço escrito — o MESMO cálculo para cotação e para salvar.

        Antes cada ferramenta geocodificava por conta própria e aceitava o
        centro genérico de Palmas: a Nair ouviu "9,3 km" e pagou R$ 8 (20/10).
        """
        from apps.stores.services.geo import geo_service

        cotacao = geo_service.cotar_texto(store, texto)
        if not cotacao:
            return {'ok': False, 'mensagem': self._PECA_LOCALIZACAO}
        if not cotacao.get('is_within_area', True) or cotacao.get('fee') is None:
            return {
                'ok': False,
                'mensagem': cotacao.get('message') or "Esse endereço fica fora da nossa área de entrega.",
            }
        dist = cotacao.get('distance_km')
        return {
            'ok': True,
            'fee': float(cotacao['fee']),
            'distancia': f" ({float(dist):.1f} km)" if dist else "",
            'endereco': cotacao['lugar'].get('formatted_address') or texto,
        }

    def _get_delivery_fee_runtime_reply(self, message: str, store=None) -> Optional[str]:
        """Resolve delivery fee questions deterministically, never by LLM prose."""
        if not store:
            return None

        normalized = self._normalize_runtime_text(message)
        if not normalized:
            return None

        mentions_delivery = any(
            term in normalized
            for term in ('taxa', 'frete', 'entrega', 'delivery', 'rota')
        )
        fixed_zone = self._match_fixed_delivery_zone_from_text(message, store=store)
        if fixed_zone and mentions_delivery:
            fee = float(fixed_zone.get('fee', getattr(store, 'default_delivery_fee', 0) or 0))
            zone_name = fixed_zone.get('name') or 'região informada'
            return f"Para {zone_name}, a taxa de entrega é fixa: {self._format_brl(fee)}."

        if self._looks_like_delivery_address(message):
            try:
                cotacao = self._cotar_endereco(store, message)
                if not cotacao['ok']:
                    return cotacao['mensagem']
                return (
                    f"Para {cotacao['endereco']}, a taxa de entrega{cotacao['distancia']} "
                    f"é {self._format_brl(cotacao['fee'])}."
                )
            except Exception as exc:
                logger.error('[AGENT] Deterministic delivery fee failed: %s', exc, exc_info=True)
                return "Não consegui calcular a taxa agora.\n\n" + PEDIR_LOCALIZACAO

        if mentions_delivery:
            return "A taxa varia conforme a localização.\n\n" + PEDIR_LOCALIZACAO

        return None

    def _get_direct_runtime_reply(self, message: str, store=None) -> Optional[str]:
        """Short-circuit obvious ambiguous ordering before any tool loop starts."""
        normalized = self._normalize_runtime_text(message)
        if not normalized:
            return None

        delivery_reply = self._get_delivery_fee_runtime_reply(message, store=store)
        if delivery_reply:
            return delivery_reply

        generic_item_terms = (
            ' salada ', ' saladas ', ' item ', ' itens ', ' produto ', ' produtos ',
            ' pedido ', ' pedidos ', ' combo ', ' combos ',
        )
        has_quantity = bool(re.search(r'\b\d+\b', normalized))
        mentions_generic_items = any(term in f' {normalized} ' for term in generic_item_terms)
        mentions_payment = any(term in normalized for term in ('pix', 'pagar', 'pagamento'))

        if has_quantity and mentions_generic_items and not self._message_mentions_product(message, store=store):
            if mentions_payment:
                return (
                    "Claro. Primeiro me diga quais itens você quer pedir.\n"
                    "Depois eu sigo com a forma de pagamento, inclusive PIX."
                )
            return (
                "Claro. Quais itens você quer pedir?\n"
                "Se quiser, eu posso te mostrar algumas opções do cardápio."
            )

        return None

    def _resolve_allowed_tools(self, message: str) -> Optional[set]:
        """Restrict tool access for narrow consultative intents to avoid loops."""
        normalized = self._normalize_runtime_text(message)
        if not normalized:
            return None

        if any(term in normalized for term in ('taxa de entrega', 'frete', 'entrega', 'delivery')):
            return {'informacoes_entrega'}
        if any(term in normalized for term in ('pix', 'pagamento', 'codigo pix', 'copiar pix', 'qr code')):
            return {'consultar_pagamento'}
        if any(term in normalized for term in ('cardapio', 'menu', 'catalogo', 'produtos', 'opcoes')):
            return {'listar_categorias'}
        if any(term in normalized for term in ('recomenda', 'indica', 'sugere')):
            return {'buscar_produto'}
        return None

    def _get_pending_pix_payment(self, phone_number: str, store=None) -> Dict[str, Any]:
        """Return the latest pending PIX data for this customer, without LLM prose."""
        if not phone_number:
            return {'found': False, 'message': 'Telefone do cliente não disponível.'}

        try:
            from django.utils import timezone
            from apps.stores.models import StoreOrder
            from apps.automation.models import CustomerSession

            phone_candidates = self._phone_candidates(phone_number)
            session_qs = CustomerSession.objects.filter(phone_number__in=phone_candidates)
            if store:
                from apps.automation.models import CompanyProfile as _CP
                profile_ids = _CP.objects.filter(store=store).values_list('id', flat=True)
                session_qs = session_qs.filter(company_id__in=profile_ids)

            session = session_qs.order_by('-updated_at').first()
            pedido_pago = None
            _order = session.order if session and session.order_id else None
            # O pix_code fica gravado no pedido depois de pago: sem olhar o
            # payment_status o agente reenviava o PIX de pedido já pago
            # (Odaíse, CE-2610275997, 27/10 — "Vai demorar muito?").
            if _order and _order.payment_status != StoreOrder.PaymentStatus.PENDING:
                pedido_pago = _order
                session = None
            if session:
                # Preferir StoreOrder como fonte de verdade quando disponível
                _pix_code = (_order.pix_code if _order else None) or session.pix_code
                _pix_expires = (_order.pix_expires_at if _order else None) or session.pix_expires_at
                if _pix_code:
                    if _pix_expires and _pix_expires <= timezone.now():
                        return {
                            'found': False,
                            'expired': True,
                            'message': 'O PIX gerado expirou. Um novo pagamento precisa ser gerado.',
                        }
                    return {
                        'found': True,
                        'pix_code': _pix_code,
                        'expires_at': _pix_expires,
                        'source': 'store_order' if _order and _order.pix_code else 'customer_session',
                    }

            order = StoreOrder.objects.filter(
                customer_phone__in=phone_candidates,
                payment_status='pending',
            ).exclude(pix_code='').order_by('-created_at').first()
            if order and order.pix_code:
                return {
                    'found': True,
                    'pix_code': order.pix_code,
                    'order_number': order.order_number,
                    'total': order.total,
                    'source': 'store_order',
                }

            if pedido_pago is not None:
                return {
                    'found': False,
                    'paid': True,
                    'order_number': pedido_pago.order_number,
                    'message': (
                        f'O pedido {pedido_pago.order_number} JÁ ESTÁ PAGO '
                        f'(pagamento: {pedido_pago.get_payment_status_display()}, '
                        f'pedido: {pedido_pago.get_status_display()}). '
                        'Não envie PIX nem peça pagamento; responda sobre o andamento do pedido.'
                    ),
                }

            return {
                'found': False,
                'message': 'Nenhum PIX pendente encontrado. O pagamento ainda não foi gerado.',
            }
        except Exception as exc:
            return {'found': False, 'message': f'Erro ao consultar pagamento: {exc}'}

    def _resolve_store(self, conversation_id) -> Optional['Store']:
        """
        Resolve a store for the current conversation, guarded so it never raises.

        Primeiro tenta o contexto canônico de automação (via Conversation), depois
        cai para a primeira conta associada ao agente. Retorna a store ou None.
        """
        store = None

        if conversation_id:
            try:
                from apps.conversations.models import Conversation
                from apps.automation.services.context_service import AutomationContextService
                conv = Conversation.objects.select_related('account').get(id=conversation_id)
                store = AutomationContextService.resolve(conversation=conv).store
                if store:
                    logger.info(f"[AGENT CONTEXT] Found store via automation context: {store.name}")
            except Conversation.DoesNotExist:
                logger.warning(f"[AGENT CONTEXT] Conversation {conversation_id} not found")
            except Exception:
                logger.exception("[AGENT CONTEXT] Erro ao carregar loja do contexto de automação")

        # If not found, try from agent's associated accounts
        if not store:
            try:
                agent_accounts = self.agent.accounts.all()
                first_account = agent_accounts.first()
                if first_account:
                    if hasattr(first_account, 'store') and first_account.store:
                        store = first_account.store
                        logger.info(f"[AGENT CONTEXT] Found store via account.store: {store.name}")
                    elif hasattr(first_account, 'stores') and first_account.stores.exists():
                        store = first_account.stores.first()
                        logger.info(f"[AGENT CONTEXT] Found store via account.stores: {store.name}")
            except Exception:
                logger.exception("[AGENT CONTEXT] Erro ao carregar loja das contas do agente")

        if not store:
            logger.warning("[AGENT CONTEXT] No store found — context will be incomplete")

        return store

    def _build_menu_text(self, store) -> str:
        """Formata o CARDÁPIO INTERNO da loja. Cacheado em Redis por store.id
        (invalidado no save de produto/categoria). Retorna '' quando não há produtos."""
        key = menu_context_cache_key(store.id)
        cached = cache.get(key)
        if cached is not None:        # '' é um hit válido (loja sem produtos)
            return cached

        from apps.stores.models import StoreProduct
        products = StoreProduct.objects.filter(
            store=store,
            is_active=True,
        ).select_related('category').order_by(
            'category__sort_order', 'category__name', 'name'
        ).exclude(tags__contains=['ingrediente'])

        menu_text = ''
        if products:
            menu_text = (
                f"\n📋 CARDÁPIO INTERNO - {store.name} "
                "(use para consultar e resumir, sem colar tudo ao cliente):\n"
            )
            current_category = None

            for product in products:
                cat_name = product.category.name if product.category else 'Outros'
                if cat_name != current_category:
                    current_category = cat_name
                    menu_text += f"\n【{current_category}】\n"

                stock_note = ''
                if product.track_stock:
                    if product.stock_quantity <= 0:
                        stock_note = ' [ESGOTADO]'
                    elif product.stock_quantity <= 3:
                        stock_note = f' [últimas {product.stock_quantity} unidades]'

                # Promoção do dia: o cardápio que o agente lê é o mesmo que a loja cobra.
                menu_text += f"• {product.name} - R$ {product.preco_vigente()}{stock_note}\n"

        cache.set(key, menu_text, _MENU_CTX_TTL)
        return menu_text

    def _build_dynamic_context(self, phone_number: str, conversation_id: Optional[str] = None) -> str:
        """
        Build dynamic context with store data for the current conversation.
        This provides the agent with real-time business data.
        """
        # DEBUG: Log início da construção do contexto
        logger.info(f"[AGENT CONTEXT] Building context for phone: {phone_number}, conversation: {conversation_id}")

        context_parts = []

        # Add agent's static context prompt
        if self.agent.context_prompt:
            context_parts.append(self.agent.context_prompt)

        # Resolve the store ONCE, before building customer context — assim o
        # contexto do cliente já é montado com escopo na store certa numa única
        # chamada (antes resolvíamos depois e refazíamos o contexto, desperdício).
        store = self._resolve_store(conversation_id)

        # 1. Load customer identity/order context (scoped to the resolved store).
        # Keep this factual and guarded: history is useful for CRM answers, but
        # must never become the current cart without explicit confirmation.
        #
        # MUDANÇA INTENCIONAL (isolamento multi-tenant): montamos o contexto do
        # cliente UMA vez, já com escopo na store resolvida. O fluxo antigo fazia
        # uma 1ª passada com store=None e só a descartava se a passada com escopo
        # tivesse conteúdo — ou seja, quando o cliente só tinha histórico em OUTRA
        # loja, dados de outro tenant (nome/endereço/pedidos) vazavam pro prompt
        # desta loja. Agora, se não há contexto desta loja, nada é anexado. Ver
        # test_dynamic_context.test_no_cross_store_customer_leak.
        try:
            customer_context = self._build_customer_context(
                phone_number=phone_number,
                conversation_id=conversation_id,
                store=store,
            )
            if customer_context:
                context_parts.append(customer_context)
        except Exception:
            logger.exception("[AGENT CONTEXT] Erro ao carregar dados do cliente/pedido")

        # 2. Load store menu/catalog
        try:
            # Add operational guidance scoped to the current store context.
            if store:
                context_parts.append(
                    "\n🎯 CONDUTA DE ATENDIMENTO:\n"
                    "• Responda de forma curta, humana e objetiva.\n"
                    "• Na maioria dos casos, fique em até 4 linhas.\n"
                    "• Se perguntarem a taxa de entrega, diga apenas que varia conforme a localização.\n"
                    f"• {REGRA_LLM_PEDIR_LOCALIZACAO}\n"
                    "• Nunca explique bairros, zonas, km, tabelas, regras internas ou faixas de preço.\n"
                    "• Se pedirem o cardápio, mostre no máximo 5 opções com nome e preço.\n"
                    "• Não despeje o cardápio inteiro, a menos que o cliente insista.\n"
                    "• Se o pedido estiver ambíguo, peça o nome exato dos itens antes de seguir.\n"
                    "• Ofereça APENAS produtos que aparecem no CARDÁPIO INTERNO acima — nunca sugira itens fora dele.\n"
                    "• Nunca transforme recomendação em pedido sem confirmação explícita.\n"
                    "• Só diga que PIX foi gerado se existir um código PIX real disponível.\n"
                    "• Nunca diga que criou pedido, calculou entrega ou gerou pagamento se isso ainda não aconteceu.\n"
                )

            # Load products from store — all active, grouped by category, with stock status
            if store:
                try:
                    menu_text = self._build_menu_text(store)

                    if menu_text:
                        context_parts.append(menu_text)

                        # Delivery info
                        if store.delivery_enabled:
                            delivery_text = "\n🚚 ENTREGA:\n"
                            delivery_text += (
                                "• Nunca explique regras internas de taxa, zonas ou tabelas.\n"
                                "• Informe que a taxa varia conforme a localização.\n"
                                f"• {REGRA_LLM_PEDIR_LOCALIZACAO}\n"
                            )
                            if store.free_delivery_threshold:
                                delivery_text += f"• Grátis acima de: R$ {store.free_delivery_threshold}\n"
                            context_parts.append(delivery_text)

                except Exception:
                    logger.exception("[AGENT CONTEXT] Erro ao carregar produtos da loja")

        except Exception:
            logger.exception("[AGENT CONTEXT] Erro ao carregar cardápio da loja")

        # 3. Load business hours + pickup address
        try:
            if store and store.operating_hours:
                # Fonte única do "dia aberto" (a lista antiga ignorava dia
                # desligado: sábado da Cê Saladas saía como 08:00 às 17:00) e
                # o AGORA — modelo de linguagem não sabe que horas são.
                from django.utils import timezone as _tz
                from apps.agents.services.contexto_da_loja import texto_de_agora, texto_do_horario
                context_parts.append('\n' + texto_do_horario(store))
                agora = texto_de_agora(store, _tz.localtime())
                if agora:
                    context_parts.append(agora)
            if store:
                from apps.agents.services.contexto_da_loja import texto_do_prazo
                context_parts.append(texto_do_prazo(store))
        except Exception:
            logger.exception("[AGENT CONTEXT] Erro ao carregar horário de funcionamento")

        try:
            if store:
                location_parts = []
                address = getattr(store, 'address', '') or ''
                city = getattr(store, 'city', '') or ''
                full_address = ', '.join(p for p in [address, city] if p)
                if full_address:
                    location_parts.append(f"• Endereço da loja: {full_address}")
                if getattr(store, 'delivery_enabled', False) and not getattr(store, 'pickup_enabled', False):
                    location_parts.append("• Apenas entrega (sem retirada no local)")
                elif not getattr(store, 'delivery_enabled', False) and getattr(store, 'pickup_enabled', False):
                    location_parts.append("• Apenas retirada no local (sem entrega)")
                if location_parts:
                    context_parts.append("\n📍 LOCALIZAÇÃO:\n" + "\n".join(location_parts))
        except Exception:
            logger.exception("[AGENT CONTEXT] Erro ao carregar localização da loja")

        # 4. Active session state — lets the agent answer "what's in my order?" accurately
        if phone_number:
            try:
                from apps.automation.models import CustomerSession
                from apps.stores.models import StoreProduct as _SP

                phone_candidates = self._phone_candidates(phone_number)
                session_qs = CustomerSession.objects.filter(
                    phone_number__in=phone_candidates,
                    status__in=['active', 'cart_created', 'checkout', 'payment_pending'],
                )
                if store:
                    from apps.automation.models import CompanyProfile as _CP
                    try:
                        profile_ids = _CP.objects.filter(store=store).values_list('id', flat=True)
                        session_qs = session_qs.filter(company_id__in=profile_ids)
                    except Exception:
                        pass

                session = session_qs.order_by('-updated_at').first()
                if session and session.cart_data:
                    cart_data = session.cart_data
                    session_parts = []

                    pending_items = cart_data.get('pending_items') or []
                    if pending_items:
                        # Batch: 1 query para TODOS os produtos do carrinho (evita N+1 —
                        # antes era 1 query por item). Mesma saída de antes.
                        product_ids = [it.get('product_id') for it in pending_items if it.get('product_id')]
                        products_by_id = {
                            str(p.id): p
                            for p in _SP.objects.filter(id__in=product_ids).only('id', 'name', 'price')
                        }
                        item_lines = []
                        for it in pending_items:
                            prod = products_by_id.get(str(it.get('product_id')))
                            if prod is not None:
                                item_lines.append(f"  - {it['quantity']}x {prod.name} (R$ {prod.preco_vigente()})")
                            else:
                                item_lines.append(f"  - {it['quantity']}x produto #{it.get('product_id','?')}")
                        session_parts.append("Itens no carrinho atual:\n" + "\n".join(item_lines))

                    delivery_method = cart_data.get('pending_delivery_method')
                    if delivery_method:
                        session_parts.append(f"Método de entrega escolhido: {delivery_method}")

                    delivery_address = cart_data.get('delivery_address')
                    if delivery_address:
                        session_parts.append(f"Endereço de entrega: {delivery_address}")

                    delivery_fee = cart_data.get('delivery_fee_calculated')
                    if delivery_fee is not None:
                        session_parts.append(f"Taxa de entrega calculada: R$ {delivery_fee:.2f}")

                    if cart_data.get('waiting_for_address'):
                        session_parts.append("Status: aguardando endereço de entrega do cliente.")

                    last_order = cart_data.get('last_order') or {}
                    if last_order:
                        last_order_lines = [
                            f"Último pedido na sessão: #{last_order.get('order_number', '?')}",
                            f"Status: {last_order.get('status', '?')}",
                            f"Pagamento: {last_order.get('payment_status', '?')}",
                            f"Total: R$ {last_order.get('total', '?')}",
                            f"Entrega: {last_order.get('delivery_method', '?')}",
                        ]
                        order_items = last_order.get('items') or []
                        if order_items:
                            item_lines = [
                                f"  - {item.get('quantity', '?')}x {item.get('product_name', 'produto')} "
                                f"(R$ {item.get('subtotal', '?')})"
                                for item in order_items[:8]
                            ]
                            last_order_lines.append("Itens:\n" + "\n".join(item_lines))
                        session_parts.append("\n".join(last_order_lines))

                    # Só injeta PIX se o pagamento AINDA está pendente.
                    # Quando payment_status=paid ou order.status em fase de preparo/entrega,
                    # o LLM NÃO deve reenviar o código — já foi pago ou enviado antes.
                    _ctx_order = session.order if session.order_id else None
                    _order_paid = (
                        (_ctx_order and _ctx_order.payment_status == 'paid')
                        or session.status in ('payment_confirmed', 'completed', 'order_placed')
                    )
                    _ctx_pix_code = ((_ctx_order.pix_code if _ctx_order else None) or session.pix_code) if not _order_paid else None
                    _ctx_pix_qr = ((_ctx_order.pix_qr_code if _ctx_order else None) or session.pix_qr_code) if not _order_paid else None
                    if _ctx_pix_code:
                        session_parts.append(
                            f"Status: pagamento PIX gerado, aguardando confirmação.\n"
                            f"Código PIX (copia e cola): {_ctx_pix_code}"
                        )
                        if _ctx_pix_qr:
                            session_parts.append(f"QR Code PIX (base64): {_ctx_pix_qr[:50]}... [truncado]")

                    if session_parts:
                        context_parts.append("\n🛒 ESTADO DO PEDIDO ATUAL:\n" + "\n".join(session_parts))

            except Exception:
                logger.exception("[AGENT CONTEXT] Erro ao carregar estado da sessão")

            try:
                from apps.core.utils import normalize_phone_number
                from apps.stores.models import StoreOrder

                normalized_phone = normalize_phone_number(phone_number)
                phone_candidates = self._phone_candidates(phone_number)
                if normalized_phone:
                    phone_candidates.extend(self._phone_candidates(normalized_phone))
                phone_candidates = [value for value in dict.fromkeys(phone_candidates) if value]

                recent_order_qs = StoreOrder.objects.filter(
                    customer_phone__in=phone_candidates,
                )
                if store:
                    recent_order_qs = recent_order_qs.filter(store=store)

                recent_order = recent_order_qs.order_by('-created_at').first()
                if recent_order:
                    order_summary = [
                        f"Pedido mais recente: #{recent_order.order_number}",
                        f"Status: {recent_order.status}",
                        f"Pagamento: {recent_order.payment_status}",
                        f"Total: R$ {recent_order.total}",
                        f"Entrega: {recent_order.get_delivery_method_display()}",
                    ]
                    context_parts.append("\n🧾 ÚLTIMO PEDIDO DO CLIENTE:\n" + "\n".join(order_summary))

                    # Guardrail: quando pedido está pronto/em entrega/entregue,
                    # o LLM não deve perguntar confirmações nem reenviar PIX.
                    _terminal_statuses = {'ready', 'out_for_delivery', 'delivered', 'completed', 'preparing'}
                    if recent_order.status in _terminal_statuses or recent_order.payment_status == 'paid':
                        context_parts.append(
                            "\n⚠️ REGRA CRÍTICA: O pagamento já foi confirmado e o pedido está sendo processado/entregue. "
                            "NUNCA peça confirmação de envio ao cliente. "
                            "NUNCA reenvie o código PIX. "
                            "Se o cliente disser 'ok', 'entendi', 'certo' ou algo parecido, "
                            "responda brevemente (ex: 'Perfeito! 😊') e não inicie novo fluxo de pedido."
                        )
            except Exception:
                logger.exception("[AGENT CONTEXT] Erro ao carregar resumo do último pedido")

        # Combine all context parts
        full_context = "\n\n".join(context_parts)

        # DEBUG: Log tamanho do contexto
        logger.info(f"[AGENT CONTEXT] Context built: {len(full_context)} chars, {len(context_parts)} parts")

        # Only Kimi has encoding issues with accented chars; all other providers handle UTF-8 fine.
        if self.agent.provider == Agent.AgentProvider.KIMI:
            return remove_accents(full_context)
        return full_context

    # ── Composição do cardápio ───────────────────────────────────────────────
    # O modelo só para de inventar "o molho vem incluso" quando a composição
    # chega como DADO. Nada aqui é opinião: sai tudo do que está cadastrado.

    @staticmethod
    def _brl(valor) -> str:
        try:
            return f"R$ {Decimal(str(valor)):.2f}".replace('.', ',')
        except Exception:
            return "R$ —"

    @staticmethod
    def _slug_compare(texto: str) -> str:
        import unicodedata
        return unicodedata.normalize('NFD', texto or '').encode('ascii', 'ignore').decode().lower()

    #: Palavras que não distinguem nada: "molho DE mostarda COM mel".
    _PALAVRAS_VAZIAS = frozenset({'de', 'da', 'do', 'das', 'dos', 'com', 'e', 'a', 'o', 'sem', 'extra', 'extras'})

    @classmethod
    def _palavras(cls, texto: str) -> frozenset:
        """Palavras que identificam: sem acento, sem vazias, no singular ("molhos" → "molho")."""
        import re as _re
        palavras = set()
        for p in _re.findall(r'[a-z0-9]+', cls._slug_compare(texto or '')):
            if p in cls._PALAVRAS_VAZIAS:
                continue
            if len(p) > 3 and p.endswith('s'):
                p = p[:-1]
            palavras.add(p)
        return frozenset(palavras)

    def _resolver_variante(self, variantes, texto: str):
        """O sabor que o texto pede, ou None se não dá para dizer qual."""
        if not (texto or '').strip():
            return None
        alvo = self._slug_compare(texto).strip()
        exatos = [v for v in variantes if self._slug_compare(v.name).strip() == alvo]
        if exatos:
            return exatos[0]
        pedidas = self._palavras(texto)
        # Todas as palavras do sabor estão no texto ("mostarda com mel" ⊇ "mostarda e mel").
        contidas = [v for v in variantes if self._palavras(v.name) and self._palavras(v.name) <= pedidas]
        if contidas:
            maior = max(len(self._palavras(v.name)) for v in contidas)
            melhores = [v for v in contidas if len(self._palavras(v.name)) == maior]
            if len(melhores) == 1:
                return melhores[0]
        # Texto curto que só um sabor contém ("maracuja", "lemon").
        if pedidas:
            parciais = [v for v in variantes if pedidas <= self._palavras(v.name)]
            if len(parciais) == 1:
                return parciais[0]
        return None

    def _match_product(self, store, nome: str):
        """Melhor casamento por nome. Empate resolve pelo nome mais curto —
        'Molho' ganha de 'Molho Especial da Casa' quando o cliente diz 'molho'."""
        from apps.stores.models import StoreProduct
        alvo = self._slug_compare(nome).strip()
        if not alvo:
            return None
        candidatos = [
            p for p in StoreProduct.disponiveis(store)
                                           .select_related('category')
            if alvo in self._slug_compare(p.name)
        ]
        if not candidatos:
            return None
        return sorted(
            candidatos,
            key=lambda p: (self._slug_compare(p.name) != alvo, len(p.name)),
        )[0]

    def _match_combo(self, store, nome: str):
        from apps.stores.models import StoreCombo
        alvo = self._slug_compare(nome).strip()
        if not alvo:
            return None
        candidatos = [
            c for c in StoreCombo.objects.filter(store=store, is_active=True)
            if alvo in self._slug_compare(c.name)
        ]
        if not candidatos:
            # Do jeito que o cliente fala ("almondega + especial"): a mesma
            # busca por palavras do robô de botões (24/12).
            from apps.stores.services.busca_de_produto import casar_combo
            return casar_combo(store, nome)
        return sorted(
            candidatos,
            key=lambda c: (self._slug_compare(c.name) != alvo, len(c.name)),
        )[0]

    def _descrever_produto(self, produto) -> str:
        from apps.stores.models import ComboProductGroup

        cat = produto.category.name if produto.category else 'Geral'
        linhas = [f"{produto.name} — {self._brl(produto.preco_vigente())}  [{cat}]"]

        descricao = (getattr(produto, 'description', '') or '').strip()
        if descricao:
            linhas.append(descricao)
        else:
            # Dizer que NÃO SABE, em vez de omitir a linha.
            #
            # Para um modelo de linguagem, ausência de dado lê como permissão
            # para preencher com o que ele "sabe" de salada em geral; um
            # "não cadastrada" explícito lê como proibição. 7 dos 41 produtos
            # ativos da Cê Saladas estão assim — e numa loja de comida
            # ingrediente inventado é risco de alergia, não deslize de texto.
            linhas.append(
                'Composição NÃO CADASTRADA. Não descreva os ingredientes deste '
                'item: diga que vai confirmar com a equipe.'
            )

        variantes = [v for v in produto.variants.filter(is_active=True)]
        if variantes:
            opcoes = ", ".join(
                f"{v.name} ({self._brl(v.get_price())})" for v in variantes
            )
            linhas.append(f"Opções/sabores: {opcoes}")

        # Onde esse item REALMENTE vem incluso — o contraexemplo honesto.
        combos = ComboProductGroup.objects.filter(
            models.Q(product=produto) | models.Q(product_options__product=produto)
            | models.Q(variant_limits__variant__product=produto)
        ).select_related('combo').distinct()
        nomes_combo = sorted({g.combo.name for g in combos if g.combo.is_active})
        if nomes_combo:
            linhas.append("Vem incluso nestes combos: " + ", ".join(nomes_combo))

        # Prato composto que não é combo (ex.: "Sexta do Bacalhau" = 1 rondelli
        # + 1 molho por um preço só). `attributes` é JSON livre e o lojista
        # pode salvar string em vez de lista — normalizar, não confiar.
        inclui = self._itens_inclusos(getattr(produto, 'attributes', None))
        if inclui:
            linhas.append("Acompanha: " + ", ".join(inclui))
            linhas.append("Nada além disso está incluso — o resto é vendido à parte.")
        else:
            linhas.append(
                "Não acompanha nenhum item extra por padrão — molho, bebida e "
                "complementos são vendidos à parte, exceto dentro dos combos citados."
            )
        return "\n".join(linhas)

    @staticmethod
    def _itens_inclusos(attributes) -> list:
        """Lê attributes['inclui'] tolerando string, lista ou lixo."""
        if not isinstance(attributes, dict):
            return []
        bruto = attributes.get('inclui')
        if isinstance(bruto, str):
            bruto = [bruto]
        if not isinstance(bruto, (list, tuple)):
            return []
        return [str(item).strip() for item in bruto if str(item).strip()]

    def _descrever_combo(self, combo) -> str:
        linhas = [f"{combo.name} — {self._brl(combo.price)}"]
        if getattr(combo, 'description', ''):
            linhas.append(combo.description)

        grupos = combo.groups.all().select_related('product').prefetch_related(
            'product_options__product', 'variant_limits__variant__product'
        )
        if grupos:
            linhas.append("O que vem dentro:")
        for g in grupos:
            rotulo = g.title or (g.product.name if g.product else 'Escolha')
            regra = "obrigatório" if g.is_required else "opcional"
            if g.min_selections == g.max_selections:
                quantos = f"escolha {g.max_selections}"
            else:
                quantos = f"escolha de {g.min_selections} a {g.max_selections}"
            opcoes = [o.product.name for o in g.product_options.all()]
            opcoes += [
                f"{l.variant.product.name} {l.variant.name}".strip()
                for l in g.variant_limits.all()
            ]
            sufixo = f": {', '.join(opcoes)}" if opcoes else ""
            linhas.append(f"  • {rotulo} ({regra}, {quantos}){sufixo}")

        # Brinde/item fixo que não é grupo de escolha (ex.: "na compra de 8,
        # ganhe 2 molhos"). Sem isto a promessa só existe no texto solto da
        # descrição e a tool parecia contradizê-la.
        brindes = self._itens_inclusos(getattr(combo, 'metadata', None))
        if brindes:
            linhas.append("Também vem incluso: " + ", ".join(brindes))

        linhas.append("Só vem o que está listado acima. Qualquer outro item é à parte.")
        # O pedido por WhatsApp ainda não monta combo (order_service não tem
        # StoreOrderComboItem). Sem este aviso o agente promete "vou montar" e
        # fica preso — em 09/ago foram 40 minutos assim.
        linhas.append(
            "Para fechar este combo use adicionar_combo_ao_carrinho(nome, sabores) "
            "com os sabores que o cliente escolheu, separados por vírgula."
        )
        return "\n".join(linhas)

    def _build_tools(self, phone_number: str = "", store=None):
        """Build Langchain tools bound to the current customer/store context."""
        self._last_created_order = None

        @tool
        def buscar_produto(nome: str) -> str:
            """Busca um produto no cardápio pelo nome ou parte do nome."""
            if not store:
                return "Cardápio indisponível no momento."
            try:
                import unicodedata

                def _normalize(s: str) -> str:
                    return unicodedata.normalize("NFD", s).encode("ascii", "ignore").decode().lower()

                from apps.stores.models import StoreProduct
                all_products = (
                    StoreProduct.objects
                    .filter(store=store, is_active=True)
                    .exclude(tags__contains=["ingrediente"])
                    .select_related("category")
                )
                # Normaliza o nome da busca e faz matching em Python (tolerante a acentos)
                normalized_query = _normalize(nome)
                matched = [
                    p for p in all_products
                    if normalized_query in _normalize(p.name)
                ][:6]
                # Combo também é item do cardápio. Até 24/12 a busca só via
                # produto e o robô dizia que "Queridinha + Especial" não existia.
                from apps.stores.models import StoreCombo
                combos = [
                    c for c in StoreCombo.objects.filter(store=store, is_active=True)
                    if normalized_query in _normalize(c.name)
                ][:4]

                if not matched and not combos:
                    return f"Nenhum produto encontrado para '{nome}'."
                lines = []
                for p in matched:
                    cat = p.category.name if p.category else "Geral"
                    desc = f" — {p.description[:70]}..." if getattr(p, "description", "") else ""
                    lines.append(f"[{cat}] {p.name} — R$ {p.preco_vigente()}{desc} (id: {p.id})")
                for c in combos:
                    lines.append(
                        f"[Combo] {c.name} — {self._brl(c.price)} "
                        "(veja com detalhes_do_combo; feche com adicionar_combo_ao_carrinho)"
                    )
                return "\n".join(lines)
            except Exception as exc:
                return f"Erro ao buscar produto: {exc}"

        @tool
        def detalhes_do_produto(nome: str) -> str:
            """Composição EXATA de um produto: descrição completa, opções/sabores e o
            que acompanha ou não acompanha. Use SEMPRE antes de afirmar que algum
            item (molho, bebida, acompanhamento) vem incluso."""
            if not store:
                return "Cardápio indisponível no momento."
            try:
                produto = self._match_product(store, nome)
                if not produto:
                    return (
                        f"Não encontrei '{nome}' no cardápio. "
                        "Não afirme nada sobre esse item — ofereça buscar outro."
                    )
                return self._descrever_produto(produto)
            except Exception as exc:
                logger.exception("[AGENT TOOL] detalhes_do_produto falhou")
                return f"Erro ao consultar o produto: {exc}"

        @tool
        def detalhes_do_combo(nome: str) -> str:
            """Composição EXATA de um combo/kit: preço, grupos de escolha, quantos itens
            o cliente escolhe em cada grupo e quais opções existem. Use SEMPRE antes de
            dizer o que vem dentro de um combo."""
            if not store:
                return "Cardápio indisponível no momento."
            try:
                combo = self._match_combo(store, nome)
                if not combo:
                    return (
                        f"Não encontrei o combo '{nome}'. "
                        "Não invente o conteúdo — ofereça ver os combos disponíveis."
                    )
                return self._descrever_combo(combo)
            except Exception as exc:
                logger.exception("[AGENT TOOL] detalhes_do_combo falhou")
                return f"Erro ao consultar o combo: {exc}"

        @tool
        def adicionar_combo_ao_carrinho(nome: str, sabores: str = "", quantidade: int = 1) -> str:
            """Adiciona um COMBO ao carrinho com os sabores escolhidos pelo cliente.
            `sabores` é a lista separada por vírgula, na ordem que o cliente pediu
            (ex.: "Frango, 4 Queijos, Bacalhau, Linguiça" ou "Queridinha, Mostarda e mel").
            Combo sem escolha (cada parte com uma opção só) fecha com `sabores` vazio.
            Use SEMPRE que o cliente fechar um combo — não adicione os itens do combo um a um."""
            if not store:
                return "Loja não disponível."
            try:
                combo = self._match_combo(store, nome)
                if not combo:
                    return f"Combo '{nome}' não encontrado. Não invente — ofereça ver os combos."

                grupos = list(combo.groups.all().prefetch_related(
                    'product_options__product', 'variant_limits__variant__product',
                ))
                if not grupos:
                    return f"O combo {combo.name} está sem grupos de escolha cadastrados."

                # Cada sabor é casado com o GRUPO que o oferece. Assim um combo
                # com "escolha 2 saladas" + "escolha 1 molho" fecha numa frase
                # só, do jeito que o cliente fala, sem obrigar o agente a
                # entender a estrutura interna do combo.
                # A opção é PRODUTO (grupo de produtos) ou SABOR (grupo de
                # variantes, ex.: "escolha o molho"). Até 18/12 só produto era
                # lido e combo com grupo de sabores dava "sem opções".
                opcoes = []  # (grupo, nome, id que vai no group_selections, nome curto)
                for g in grupos:
                    for o in g.product_options.all():
                        opcoes.append((g, o.product.name, str(o.product.id), o.product.name))
                    for lim in g.variant_limits.all():
                        v = lim.variant
                        if not getattr(v, 'is_active', True):
                            continue
                        opcoes.append((g, v.name, str(v.id), f"{v.product.name} {v.name}"))
                        opcoes.append((g, f"{v.product.name} {v.name}", str(v.id), f"{v.product.name} {v.name}"))
                if not opcoes:
                    return f"O combo {combo.name} está sem opções cadastradas."

                escolhidos = [s.strip() for s in (sabores or '').split(',') if s.strip()]

                por_grupo, nao_encontrados, nomes = {}, [], []
                for termo in escolhidos:
                    alvo = self._slug_compare(termo)
                    exatos = [t for t in opcoes if self._slug_compare(t[1]) == alvo]
                    parciais = [t for t in opcoes if alvo in self._slug_compare(t[1])]
                    if not exatos and len({t[2] for t in parciais}) > 1:
                        parciais = []
                    achado = exatos[0] if exatos else (parciais[0] if parciais else None)
                    if not achado:
                        nao_encontrados.append(termo)
                        continue
                    grupo, _, ident, curto = achado
                    por_grupo.setdefault(str(grupo.id), []).append(ident)
                    nomes.append(curto)

                if nao_encontrados:
                    disponiveis = ", ".join(sorted({o[3] for o in opcoes}))
                    return (
                        f"Não achei no {combo.name}: {', '.join(nao_encontrados)}. "
                        f"Opções: {disponiveis}."
                    )

                # Grupo com UMA opção não é escolha ("Queridinha + Especial
                # Filé"): completa sozinho. Só pede quem tem o que escolher.
                for g in grupos:
                    exigidos = g.min_selections or 0
                    if not exigidos or por_grupo.get(str(g.id)):
                        continue
                    ids = list(dict.fromkeys(o[2] for o in opcoes if o[0] is g))
                    if len(ids) == 1:
                        por_grupo[str(g.id)] = ids * exigidos
                        nomes.extend([next(o[3] for o in opcoes if o[2] == ids[0])] * exigidos)

                # Cada grupo obrigatório precisa da própria cota. Fechar com
                # menos entrega combo incompleto para a cozinha.
                for g in grupos:
                    recebidos = len(por_grupo.get(str(g.id), []))
                    exigidos = g.min_selections or 0
                    if g.is_required and recebidos < exigidos:
                        rotulo = g.title or (g.product.name if g.product else 'grupo')
                        return (
                            f"O {combo.name} precisa de {exigidos} escolha(s) em "
                            f"\"{rotulo}\" e vieram {recebidos}. Peça as que faltam."
                        )
                    if g.max_selections and recebidos > g.max_selections:
                        rotulo = g.title or (g.product.name if g.product else 'grupo')
                        return (
                            f"O {combo.name} aceita no máximo {g.max_selections} em "
                            f"\"{rotulo}\" e vieram {recebidos}."
                        )

                cart = _get_cart()
                cart["items"].append({
                    "combo_id": str(combo.id),
                    "combo_name": combo.name,
                    "quantity": max(int(quantidade), 1),
                    # unit_price aqui é só para o resumo mostrado ao cliente; o
                    # pedido usa o preço do catálogo (StoreCartComboItem.save).
                    "unit_price": float(combo.price),
                    "total": float(combo.price) * max(int(quantidade), 1),
                    "group_selections": {gid: list(lista) for gid, lista in por_grupo.items()},
                })
                _save_cart(cart)

                total = sum(i.get("total", 0) for i in cart["items"])
                return (
                    f"✓ {quantidade}x {combo.name} ({', '.join(nomes)}) "
                    f"adicionado por R$ {combo.price} cada.\n"
                    f"Carrinho: {len(cart['items'])} item(ns) | Total: R$ {total:.2f}"
                )
            except Exception as exc:
                logger.exception("[AGENT TOOL] adicionar_combo_ao_carrinho falhou")
                return f"Erro ao adicionar o combo: {exc}"

        @tool
        def listar_categorias() -> str:
            """Lista as categorias de produtos disponíveis para venda (saladas, molhos, combos, etc)."""
            if not store:
                return "Cardápio indisponível no momento."
            try:
                from apps.stores.models import StoreCategory
                cats = StoreCategory.objects.filter(
                    store=store, is_active=True
                ).exclude(
                    name__istartswith='Ingrediente'
                ).order_by('sort_order')
                linhas = [f"• {c.name}" for c in cats]
                # Combo pode não ter categoria (na Cê nenhum tem): sem esta
                # linha o robô não sabia que eles existem (24/12).
                from apps.stores.models import StoreCombo
                combos = [
                    f"{c.name} ({self._brl(c.price)})"
                    for c in StoreCombo.objects.filter(store=store, is_active=True).order_by('sort_order', 'name')
                ]
                if combos:
                    linhas.append("• Combos: " + "; ".join(combos))
                if not linhas:
                    return "Nenhuma categoria encontrada."
                return "\n".join(linhas)
            except Exception as exc:
                return f"Erro ao listar categorias: {exc}"

        @tool
        def verificar_pedido_pendente() -> str:
            """Verifica se o cliente tem algum pedido pendente de pagamento."""
            if not phone_number:
                return "Telefone do cliente não disponível."
            try:
                from apps.stores.models import StoreOrder
                phone_candidates = self._phone_candidates(phone_number)
                order = StoreOrder.objects.filter(
                    customer_phone__in=phone_candidates,
                    payment_status='pending',
                ).order_by('-created_at').first()
                if not order:
                    return "Nenhum pedido pendente encontrado."
                items = ", ".join(
                    f"{i.quantity}x {i.product_name}" for i in order.items.all()
                )
                return (
                    f"Pedido #{order.order_number}\n"
                    f"Itens: {items}\n"
                    f"Total: R$ {order.total}\n"
                    f"Status: {order.payment_status}"
                )
            except Exception as exc:
                return f"Erro ao verificar pedido: {exc}"

        @tool
        def consultar_historico_pedidos() -> str:
            """Retorna os últimos pedidos concluídos do cliente."""
            if not phone_number:
                return "Telefone do cliente não disponível."
            try:
                from apps.stores.models import StoreOrder
                phone_candidates = self._phone_candidates(phone_number)
                orders = StoreOrder.objects.filter(
                    customer_phone__in=phone_candidates,
                ).order_by('-created_at')[:5]
                if not orders:
                    return "Nenhum pedido anterior encontrado."
                lines = []
                for o in orders:
                    items = ", ".join(f"{i.quantity}x {i.product_name}" for i in o.items.all()[:3])
                    lines.append(f"• {o.created_at.strftime('%d/%m/%Y')} — {items} — R$ {o.total}")
                return "\n".join(lines)
            except Exception as exc:
                return f"Erro ao consultar histórico: {exc}"

        @tool
        def informacoes_entrega() -> str:
            """Retorna a taxa de entrega e condições (frete grátis, prazo, etc)."""
            if not store:
                return "Informações de entrega não disponíveis."
            try:
                if not store.delivery_enabled:
                    return "Esta loja não faz entrega no momento. Apenas retirada no local."
                info = (
                    "A taxa de entrega varia conforme a localização do cliente."
                    "\nPara calcular, peça a localização ao cliente com exatamente este texto "
                    f'(NUNCA use a palavra "alfinete"):\n{PEDIR_LOCALIZACAO}'
                )
                if store.free_delivery_threshold:
                    info += f"\nEntrega GRÁTIS para pedidos acima de R$ {store.free_delivery_threshold}"
                if store.min_order_value:
                    info += f"\nPedido mínimo: R$ {store.min_order_value}"
                return info
            except Exception as exc:
                return f"Erro ao consultar entrega: {exc}"

        @tool
        def consultar_pagamento() -> str:
            """Consulta o status de pagamento e retorna o código PIX do pedido pendente do cliente."""
            pix_data = self._get_pending_pix_payment(phone_number=phone_number, store=store)
            if pix_data.get('found'):
                return pix_data['pix_code']
            return pix_data.get('message') or 'Nenhum PIX pendente encontrado.'

        # ── Cart tools (ordem completa sem intervenção humana) ─────────────────

        _cart_key = f"agent_cart:{self.agent.id}:{phone_number}"
        _sm_cache: list = [None]  # lazy-init CustomerSession manager

        def _session_manager():
            """Lazy-initialise the session manager once per agent call."""
            if _sm_cache[0] is None:
                try:
                    from apps.automation.services.session_manager import get_session_manager
                    from apps.automation.models import CompanyProfile as _CP
                    company = _CP.objects.filter(store=store).first()
                    if company and phone_number:
                        _sm_cache[0] = get_session_manager(company, phone_number)
                except Exception:
                    pass
            return _sm_cache[0]

        def _get_cart() -> dict:
            import json
            raw = self.redis_client.get(_cart_key)
            if raw:
                return json.loads(raw)
            # Fallback: seed from CustomerSession.pending_items (handler pipeline)
            try:
                # SessionManager não tem `.session` (é `_session`, via
                # get_or_create_session). O AttributeError era engolido e a IA
                # nunca via o que o catálogo pôs na sessão (Dr. Matheus, 07/10).
                sm = _session_manager()
                sessao = sm.get_or_create_session() if sm else None
                if sessao and sessao.cart_data:
                    from apps.stores.models import StoreCombo as _SC
                    from apps.stores.models import StoreProduct as _SP
                    pending = sessao.cart_data.get('pending_items') or []
                    items = []
                    for it in pending:
                        try:
                            # Combo montado pelos botões (ou pela IA em outra
                            # conversa): volta com as escolhas e o preço do catálogo.
                            if it.get('combo_id'):
                                combos = _SC.objects.filter(id=it['combo_id'], is_active=True)
                                if store is not None:
                                    combos = combos.filter(store=store)
                                combo = combos.first()
                                if combo is None:
                                    continue
                                qty = max(int(it.get('quantity', 1)), 1)
                                items.append({
                                    'combo_id': str(combo.id),
                                    'combo_name': combo.name,
                                    'quantity': qty,
                                    'unit_price': float(combo.price),
                                    'total': round(float(combo.price) * qty, 2),
                                    'group_selections': it.get('group_selections') or {},
                                })
                                continue
                            p = _SP.objects.get(id=it['product_id'])
                            qty = int(it.get('quantity', 1))
                            up = float(it.get('unit_price') or float(p.preco_vigente()))
                            linha = {
                                'product_id': str(p.id),
                                'product_name': p.name,
                                'quantity': qty,
                                'unit_price': up,
                                'total': round(up * qty, 2),
                            }
                            # O sabor vem junto: sem ele "2x Molho" não diz qual.
                            sabor = (
                                p.variants.filter(id=it['variant_id']).first()
                                if it.get('variant_id') else None
                            )
                            if sabor is not None:
                                linha['variant_id'] = str(sabor.id)
                                linha['product_name'] = f"{p.name} {sabor.name}"
                            items.append(linha)
                        except Exception:
                            pass
                    if items:
                        cart = {'items': items}
                        _save_cart(cart)
                        return cart
            except Exception:
                pass
            return {"items": []}

        def _save_cart(cart: dict) -> None:
            import json
            self.redis_client.setex(_cart_key, 3600 * 6, json.dumps(cart))
            # Sync back to CustomerSession so the handler pipeline stays in sync
            try:
                sm = _session_manager()
                # Lê do banco na hora de gravar: outro handler pode ter mexido
                # no cart_data desde que a sessão foi carregada.
                sessao = sm._sessao_fresca() if sm else None
                if sessao:
                    data = dict(sessao.cart_data or {})
                    items = cart.get('items', [])
                    # Antes a linha de combo (sem product_id) estourava KeyError
                    # e NENHUM item chegava ao pedido. Combo vai no formato que a
                    # montagem por botões já grava (montagem_de_combo):
                    # {combo_id, quantity, group_selections}.
                    pendentes = []
                    for it in items:
                        if it.get('combo_id'):
                            pendentes.append({
                                'combo_id': it['combo_id'],
                                'quantity': it['quantity'],
                                'group_selections': it.get('group_selections') or {},
                            })
                        elif it.get('product_id'):
                            pendentes.append({
                                'product_id': it['product_id'],
                                **({'variant_id': it['variant_id']} if it.get('variant_id') else {}),
                                'quantity': it['quantity'],
                                'unit_price': it.get('unit_price', 0),
                            })
                    if pendentes:
                        data['pending_items'] = pendentes
                    else:
                        data.pop('pending_items', None)
                    if cart.get('delivery_address'):
                        data['delivery_address'] = cart['delivery_address']
                    if cart.get('delivery_fee') is not None:
                        data['delivery_fee_calculated'] = float(cart['delivery_fee'])
                    sessao.cart_data = data
                    sessao.cart_items_count = sum(int(i.get('quantity') or 0) for i in items)
                    sessao.save(update_fields=['cart_data', 'cart_items_count', 'updated_at'])
            except Exception:
                # Falhar aqui deixa a IA e o fluxo do pedido com carrinhos
                # diferentes — tem que aparecer no log, não sumir.
                logger.exception('[agent cart] não sincronizou com a sessão do pedido')

        @tool
        def adicionar_ao_carrinho(produto_nome: str, quantidade: int = 1, opcao: str = "") -> str:
            """
            Adiciona um produto ao carrinho do cliente pelo nome.
            `opcao` é o SABOR/OPÇÃO quando o produto tem variações (ex.: produto "Molho",
            opcao "Mostarda e mel"). Passe sempre o sabor que o cliente pediu — sem ele,
            produto com sabores não entra. Item extra é uma chamada à parte (ex.: salada
            + 2 molhos = duas chamadas).
            Retorna confirmação com nome do produto, preço unitário e subtotal do carrinho.
            Use esta ferramenta quando o cliente quiser pedir um item.
            """
            if not store:
                return "Loja não disponível."
            try:
                from apps.stores.models import StoreProduct
                all_prods = list(
                    StoreProduct.disponiveis(store)
                    .exclude(tags__contains=["ingrediente"])
                    .select_related("category")
                )
                _norm = self._slug_compare
                nq = _norm(produto_nome).strip()
                matches = [p for p in all_prods if nq and nq in _norm(p.name)]
                sabor_no_nome = False
                if not matches:
                    # "molho de mostarda com mel": o produto é "Molho" e o resto
                    # é o sabor. Casa o produto cujas palavras estão todas na frase.
                    palavras = self._palavras(produto_nome)
                    matches = [
                        p for p in all_prods
                        if self._palavras(p.name) and self._palavras(p.name) <= palavras
                    ]
                    matches.sort(key=lambda p: -len(self._palavras(p.name)))
                    matches = matches[:1]
                    sabor_no_nome = bool(matches)
                if not matches:
                    return f"Produto '{produto_nome}' não encontrado no cardápio."

                # matches[0] era arbitrário: "Rondelli" casava com 6 produtos e
                # o carrinho recebia o primeiro que o Postgres devolvesse.
                matches.sort(key=lambda p: (_norm(p.name) != nq, len(p.name)))
                product = matches[0]
                # Sem nome exato e com mais de um candidato, o mais curto
                # ganhava: "camarão" virava o Combo Camarão de R$ 124,70 em vez
                # da Magnifico Camarão de R$ 36,74 (medido 28/09). Quem
                # escolhe é o cliente.
                if not sabor_no_nome and _norm(product.name) != nq and len(matches) > 1:
                    nomes = ", ".join(f"{p.name} (R$ {p.preco_vigente()})" for p in matches[:5])
                    return (
                        f"'{produto_nome}' casa com mais de um produto — NÃO adicione. "
                        f"Pergunte ao cliente qual: {nomes}."
                    )

                # Estoque no ATO, não na confirmação. Em 09/ago o cliente montou
                # o combo inteiro e só ao confirmar descobriu que o 4 Queijos
                # estava fora de estoque — 4 minutos de trabalho jogados fora.
                if not product.is_in_stock:  # @property — chamá-lo estourava a tool (28/09)
                    disponiveis = [
                        p.name for p in all_prods
                        if p.id != product.id and p.is_in_stock
                    ][:4]
                    sugestao = f" Disponíveis: {', '.join(disponiveis)}." if disponiveis else ""
                    return (
                        f"{product.name} está SEM ESTOQUE agora — não adicione."
                        f"{sugestao}"
                    )

                # Sabor (variante). 18/12: "2 molhos mostarda e mel" virava
                # "2x Molho" e a cozinha não sabia qual mandar.
                variante = None
                sabores = list(product.variants.filter(is_active=True).order_by('name'))
                if sabores:
                    texto_do_sabor = opcao or (produto_nome if (sabor_no_nome or nq != _norm(product.name)) else "")
                    variante = self._resolver_variante(sabores, texto_do_sabor)
                    if variante is None and not texto_do_sabor and len(sabores) == 1:
                        variante = sabores[0]
                    if variante is None:
                        lista = ", ".join(v.name for v in sabores)
                        pedido = f" ('{opcao}' não existe)" if opcao else ""
                        return (
                            f"{product.name} tem sabores{pedido} — NÃO adicione sem o sabor. "
                            f"Pergunte ao cliente qual: {lista}."
                        )

                if variante is not None:
                    preco = variante.preco_vigente()
                    nome_da_linha = f"{product.name} {variante.name}"
                else:
                    preco = product.preco_vigente()
                    nome_da_linha = product.name

                cart = _get_cart()
                items = cart["items"]
                variant_id = str(variante.id) if variante is not None else ""

                # Mesma linha = mesmo produto E mesmo sabor.
                existing = next(
                    (i for i in items
                     if i.get("product_id") == str(product.id)
                     and (i.get("variant_id") or "") == variant_id),
                    None,
                )
                if existing:
                    existing["quantity"] += quantidade
                    existing["total"] = float(preco) * existing["quantity"]
                else:
                    linha = {
                        "product_id": str(product.id),
                        "product_name": nome_da_linha,
                        "quantity": quantidade,
                        "unit_price": float(preco),
                        "total": float(preco) * quantidade,
                    }
                    if variant_id:
                        linha["variant_id"] = variant_id
                    items.append(linha)
                cart["items"] = items
                _save_cart(cart)

                cart_total = sum(i["total"] for i in items)
                return (
                    f"✓ {quantidade}x {nome_da_linha} (R$ {preco} cada) adicionado.\n"
                    f"Carrinho: {len(items)} item(ns) | Total: R$ {cart_total:.2f}"
                )
            except Exception as exc:
                return f"Erro ao adicionar ao carrinho: {exc}"

        @tool
        def ver_carrinho() -> str:
            """
            Mostra o carrinho atual do cliente com todos os itens e total.
            Use quando o cliente quiser revisar o pedido antes de confirmar.
            """
            cart = _get_cart()
            items = cart.get("items", [])
            if not items:
                return "Carrinho vazio."
            # Linha de combo tem `combo_name`, não `product_name` (KeyError até 18/12).
            lines = [
                f"• {i['quantity']}x {i.get('product_name') or i.get('combo_name') or 'item'} — R$ {i['total']:.2f}"
                for i in items
            ]
            cart_total = sum(i["total"] for i in items)
            lines.append(f"TOTAL: R$ {cart_total:.2f}")
            return "\n".join(lines)

        @tool
        def remover_do_carrinho(produto_nome: str) -> str:
            """Remove um item do carrinho pelo nome do produto."""
            import unicodedata

            def _norm(s: str) -> str:
                return unicodedata.normalize("NFD", s).encode("ascii", "ignore").decode().lower()

            cart = _get_cart()
            items = cart.get("items", [])
            nq = _norm(produto_nome)
            original_len = len(items)
            cart["items"] = [
                i for i in items
                if nq not in _norm(i.get("product_name") or i.get("combo_name") or "")
            ]
            if len(cart["items"]) == original_len:
                return f"'{produto_nome}' não está no carrinho."
            _save_cart(cart)
            return f"'{produto_nome}' removido do carrinho."

        @tool
        def salvar_endereco_entrega(endereco: str) -> str:
            """Salva ou atualiza o endereço de entrega para o pedido atual.
            Chame sempre que o cliente informar ou corrigir o endereço — inclusive quando disser
            que informou errado ou quiser mudar. Também calcula e confirma a taxa de entrega."""
            endereco = endereco.strip()
            if not endereco:
                return "Endereço inválido. Informe o endereço completo com quadra/rua e número."
            # "Retirada na loja" não é endereço (Carlos, 27/10): geocodificado,
            # virava um ponto no mapa e o pedido nascia entrega.
            from apps.agents.services.retirada import pediu_retirada
            if pediu_retirada(endereco):
                return escolher_retirada.invoke({})
            cart = _get_cart()
            cart['delivery_address'] = endereco
            cart['delivery_method'] = 'delivery'
            _save_cart(cart)
            if store:
                try:
                    cotacao = self._cotar_endereco(store, endereco)
                    if not cotacao['ok']:
                        cart.pop('delivery_address', None)
                        _save_cart(cart)
                        return cotacao['mensagem']
                    cart['delivery_fee'] = cotacao['fee']
                    _save_cart(cart)
                    return (
                        f"Endereço salvo: {cotacao['endereco']}{cotacao['distancia']}\n"
                        f"Taxa de entrega: {self._format_brl(cotacao['fee'])}"
                    )
                except Exception as exc:
                    logger.warning("[AGENT] salvar_endereco_entrega fee calc failed: %s", exc)
            return f"Endereço salvo: {endereco}"

        @tool
        def escolher_retirada() -> str:
            """Marca o pedido atual como RETIRADA NA LOJA (o cliente vem buscar).
            Use quando o cliente disser que vai retirar, buscar ou pegar na loja.
            Não há taxa de entrega e não precisa de endereço."""
            cart = _get_cart()
            cart['delivery_method'] = 'pickup'
            cart.pop('delivery_address', None)
            cart.pop('delivery_fee', None)
            _save_cart(cart)
            return "Retirada na loja marcada — sem taxa de entrega."

        @tool
        def finalizar_pedido(endereco: str = "", observacoes: str = "") -> str:
            """
            Finaliza o pedido: cria o pedido no sistema, calcula a taxa de entrega e gera o código PIX.
            Só chame DEPOIS de ter os itens no carrinho e o endereço confirmado via salvar_endereco_entrega
            — ou a retirada marcada via escolher_retirada (aí não precisa de endereço).
            Retorna o valor total, taxa de entrega e o código PIX para pagamento.
            """
            if not store:
                return "Loja não disponível."
            if not phone_number:
                return "Telefone do cliente não disponível."

            cart = _get_cart()
            items = cart.get("items", [])
            if not items:
                return "Carrinho vazio. Adicione itens antes de finalizar."
            from apps.agents.services.retirada import pediu_retirada
            metodo = cart.get('delivery_method') or ''
            if metodo != 'delivery' and (
                metodo == 'pickup' or pediu_retirada(endereco) or pediu_retirada(observacoes)
            ):
                metodo = 'pickup'
                endereco = ''
            else:
                metodo = 'delivery'
                effective_address = cart.get('delivery_address') or endereco.strip()
                if not effective_address:
                    return "Endereço não informado. Use salvar_endereco_entrega com o endereço do cliente."
                endereco = effective_address

            try:
                from apps.whatsapp.services.order_service import WhatsAppOrderService

                # Lia `StoreCustomer.name`, campo que não existe: o erro era
                # engolido e o pedido nascia "Cliente WhatsApp" (Enna, 14/10).
                from apps.core.services.customer_identity import CustomerIdentityService
                customer_name = CustomerIdentityService.melhor_nome(phone_number, store=store)

                svc = WhatsAppOrderService(
                    store=store,
                    phone_number=phone_number,
                    customer_name=customer_name,
                )
                result = svc.create_order_from_cart(
                    items=items,
                    delivery_address=endereco,
                    customer_notes=observacoes,
                    delivery_method=metodo,
                    payment_method="pix",
                )

                if not result.get("success"):
                    return f"Não foi possível criar o pedido: {result.get('error', 'erro desconhecido')}"

                # Limpa o carrinho após sucesso
                self.redis_client.delete(_cart_key)

                # O PIX vem em result['pix_data']; ler `pix_code` na raiz
                # nunca entregava o código (ver resposta_do_pedido.py).
                from apps.agents.services.resposta_do_pedido import resposta_do_pedido_criado
                return resposta_do_pedido_criado(result)

            except Exception as exc:
                logger.exception("[AGENT] Erro ao finalizar pedido: %s", exc)
                return f"Erro ao finalizar pedido: {exc}"

        return [
            buscar_produto, detalhes_do_produto, detalhes_do_combo, listar_categorias,
            adicionar_combo_ao_carrinho,
            adicionar_ao_carrinho, ver_carrinho, remover_do_carrinho,
            salvar_endereco_entrega, escolher_retirada, finalizar_pedido,
            verificar_pedido_pendente, consultar_historico_pedidos,
            informacoes_entrega, consultar_pagamento,
        ]

    def _get_store_for_context(self, conversation_id: Optional[str] = None):
        """Resolve the store for tool binding (same logic as _build_dynamic_context)."""
        store = None
        if conversation_id:
            try:
                from apps.conversations.models import Conversation
                from apps.automation.services.context_service import AutomationContextService
                conv = Conversation.objects.select_related('account').get(id=conversation_id)
                store = AutomationContextService.resolve(conversation=conv).store
            except Exception:
                pass
        if not store:
            try:
                first_account = self.agent.accounts.first()
                if first_account:
                    store = getattr(first_account, 'store', None) or (
                        first_account.stores.first() if hasattr(first_account, 'stores') else None
                    )
            except Exception:
                pass
        return store

    def process_message(
        self,
        message: str,
        session_id: Optional[str] = None,
        phone_number: Optional[str] = None,
        conversation_id: Optional[str] = None,
        store=None,
    ) -> Dict[str, Any]:
        """
        Process a message through the agent.

        Args:
            message: The user's message
            session_id: Optional session ID for memory
            phone_number: Optional phone number for context
            conversation_id: Optional conversation ID for context

        Returns:
            Dict with response text and metadata
        """
        start_time = time.time()

        # Generate or use session ID
        if not session_id:
            session_id = self._generate_session_id()

        # Get memory
        memory = self._get_memory(session_id)

        # Build dynamic context - ALWAYS build to ensure store data is loaded
        dynamic_context = self._build_dynamic_context(phone_number or "", conversation_id)

        # Kimi API has encoding issues with accented chars; all other providers are fine.
        _kimi = (self.agent.provider == Agent.AgentProvider.KIMI)
        _sanitize = remove_accents if _kimi else (lambda x: x)

        # Prepare messages
        messages = []

        # Add system prompt with dynamic context — use ONLY the agent's own system_prompt
        # from the database. Never inject hardcoded behavioral rules here.
        system_prompt = self.agent.system_prompt or "Você é um assistente virtual. Responda em português."
        if dynamic_context:
            system_prompt = f"{system_prompt}\n\n{dynamic_context}"
        messages.append(SystemMessage(content=_sanitize(system_prompt)))

        # Add memory/context if available
        if memory:
            try:
                history = memory.messages
                for hist_msg in history[-self.agent.max_context_messages:]:
                    if _kimi and hasattr(hist_msg, 'content') and hist_msg.content:
                        hist_msg.content = remove_accents(hist_msg.content)
                    messages.append(hist_msg)
            except Exception as e:
                logger.warning(f"Error loading memory: {e}")

        # Add user message
        messages.append(HumanMessage(content=_sanitize(message)))

        # Build tools and bind to LLM (tool calling).
        # Kimi doesn't handle tool loops reliably.  NVIDIA (Llama 70b+), OpenAI,
        # and Anthropic support function calling correctly.
        # `store` explícito ganha da descoberta automática.
        #
        # No WhatsApp a loja vem da conversa ou da conta vinculada ao agente.
        # Na tela "Testar Assistente" não existe conversa, e um agente sem
        # conta vinculada resolvia `None` — aí toda pergunta sobre produto
        # respondia "Cardápio indisponível no momento", e quem testava concluía
        # que o catálogo tinha caído.
        store = store or self._get_store_for_context(conversation_id)
        direct_reply = self._get_direct_runtime_reply(message, store=store)
        if direct_reply:
            processing_time = time.time() - start_time
            if memory:
                try:
                    memory.add_user_message(message)
                    memory.add_ai_message(direct_reply)
                except Exception as e:
                    logger.warning(f"Error saving memory for direct runtime reply: {e}")
            return {
                'response': direct_reply,
                'session_id': session_id,
                'processing_time': processing_time,
                'model': self.agent.model_name,
                'tokens_used': 0,
                'order_created': None,
            }

        tools = self._build_tools(phone_number=phone_number or "", store=store)
        allowed_tools = self._resolve_allowed_tools(message)
        if allowed_tools == {'consultar_pagamento'}:
            pix_data = self._get_pending_pix_payment(phone_number=phone_number or "", store=store)
            processing_time = time.time() - start_time
            if pix_data.get('found'):
                pix_code = pix_data['pix_code']
                if memory:
                    try:
                        memory.add_user_message(message)
                        memory.add_ai_message(pix_code)
                    except Exception as e:
                        logger.warning(f"Error saving memory for PIX response: {e}")
                return {
                    'response': pix_code,
                    'session_id': session_id,
                    'processing_time': processing_time,
                    'model': self.agent.model_name,
                    'tokens_used': 0,
                    'order_created': None,
                    'whatsapp_response': {
                        'type': 'template',
                        'template_name': 'codigo_verificacao',
                        'language_code': 'pt_BR',
                        'components': [
                            {
                                'type': 'body',
                                'parameters': [
                                    {'type': 'text', 'text': pix_code},
                                ],
                            },
                        ],
                    },
                }

            response_text = texto_ao_cliente_do_pix(pix_data)
            if memory:
                try:
                    memory.add_user_message(message)
                    memory.add_ai_message(response_text)
                except Exception as e:
                    logger.warning(f"Error saving memory for PIX fallback: {e}")
            return {
                'response': response_text,
                'session_id': session_id,
                'processing_time': processing_time,
                'model': self.agent.model_name,
                'tokens_used': 0,
                'order_created': None,
            }
        if allowed_tools:
            tools = [tool for tool in tools if tool.name in allowed_tools]
        tool_map = {t.name: t for t in tools}
        _TOOL_CAPABLE_PROVIDERS = {Agent.AgentProvider.OPENAI, Agent.AgentProvider.ANTHROPIC, Agent.AgentProvider.NVIDIA}
        _use_tools = self.agent.provider in _TOOL_CAPABLE_PROVIDERS and bool(tools)
        llm_with_tools = self.llm.bind_tools(tools) if _use_tools else self.llm

        def _clean(msg):
            """Normalize message content. For Kimi: strip accents. For others: decode bytes only."""
            if not hasattr(msg, 'content') or not msg.content:
                return msg
            content = msg.content
            if isinstance(content, bytes):
                content = content.decode('utf-8')
            if isinstance(content, str):
                if _kimi:
                    content = remove_accents(content)
                if isinstance(msg, SystemMessage):
                    return SystemMessage(content=content)
                if isinstance(msg, HumanMessage):
                    return HumanMessage(content=content)
                if isinstance(msg, AIMessage):
                    return AIMessage(content=content, tool_calls=getattr(msg, 'tool_calls', []))
            return msg

        try:
            current_messages = [_clean(m) for m in messages]

            # Agentic loop: invoke → handle tool calls → repeat (max 5 iterations)
            response_text = ""
            finish_reason = None
            usage_acc = {}
            max_iterations = 2 if allowed_tools else 5
            for _iteration in range(max_iterations):
                response = llm_with_tools.invoke(current_messages)
                usage_acc = accumulate_usage(usage_acc, response)
                tool_calls = getattr(response, 'tool_calls', [])

                if not tool_calls:
                    # Final text response
                    content = response.content
                    if isinstance(content, bytes):
                        content = content.decode('utf-8')
                    response_text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                    finish_reason = (getattr(response, 'response_metadata', None) or {}).get('finish_reason')
                    break

                # Execute each tool and feed results back
                logger.info(f"[AGENT TOOLS] Iteration {_iteration+1}, tool calls: {[tc['name'] for tc in tool_calls]}")
                current_messages.append(response)  # AIMessage with tool_calls
                for tc in tool_calls:
                    fn = tool_map.get(tc['name'])
                    if fn:
                        try:
                            result = fn.invoke(tc['args'])
                        except Exception as exc:
                            result = f"Erro ao executar ferramenta {tc['name']}: {exc}"
                    else:
                        result = f"Ferramenta '{tc['name']}' não encontrada."
                    logger.info(f"[AGENT TOOLS] {tc['name']} → {str(result)[:120]}")
                    current_messages.append(ToolMessage(content=str(result), tool_call_id=tc['id']))
            else:
                # Loop exhausted without a text response — the model kept calling tools.
                # Force a final text response by invoking the plain LLM (no tools).
                logger.warning(
                    '[AGENT] Tool loop exhausted after 5 iterations — forcing final text call. '
                    'model=%s provider=%s',
                    self.agent.model_name, self.agent.provider,
                )
                try:
                    # Append a nudge so the model knows to respond in text now
                    current_messages.append(
                        HumanMessage(content="Com base nas informações acima, responda ao cliente agora.")
                    )
                    final_response = self.llm.invoke(current_messages)
                    usage_acc = accumulate_usage(usage_acc, final_response)
                    content = final_response.content
                    if isinstance(content, bytes):
                        content = content.decode('utf-8')
                    response_text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                    finish_reason = (getattr(final_response, 'response_metadata', None) or {}).get('finish_reason')
                except Exception as final_exc:
                    logger.error('[AGENT] Final text call also failed: %s', final_exc)
                    response_text = ""

            # Segunda camada contra o 17/09: texto truncado ou com cara de
            # raciocínio NÃO vai para o cliente. Levanta; quem chama trata como
            # falha da IA e passa a conversa para o atendente.
            from apps.agents.services.resposta_do_modelo import (
                RespostaDoModeloInvalida, texto_para_o_cliente,
            )
            try:
                if response_text:
                    response_text = texto_para_o_cliente(response_text, finish_reason)
            except RespostaDoModeloInvalida as invalida:
                self._registrar_resposta_barrada(invalida, finish_reason, start_time)
                raise

            logger.info(f"[AGENT RESPONSE] {response_text[:120]!r}")

            created_order = getattr(self, '_last_created_order', None)
            if created_order:
                order_number = created_order.get('order_number')
                if order_number and order_number not in response_text:
                    response_text = (
                        f"{response_text.strip()}\n\n"
                        f"Pedido #{order_number} criado no sistema.\n"
                        f"Total: R$ {created_order.get('total', 0):.2f}.\n"
                        f"Status: {created_order.get('status')} / pagamento {created_order.get('payment_status')}."
                    ).strip()

            # Save to memory if enabled
            if memory:
                try:
                    memory.add_user_message(message)
                    memory.add_ai_message(response_text)
                except Exception as e:
                    logger.warning(f"Error saving to memory: {e}")

            processing_time = time.time() - start_time

            model_name = self.agent.model_name
            input_tokens = usage_acc.get('input_tokens', 0)
            output_tokens = usage_acc.get('output_tokens', 0)
            total_tokens = usage_acc.get('total_tokens', 0)
            cost_brl = estimate_cost_brl(model_name, input_tokens, output_tokens)

            logger.info(
                "[LLM COST] model=%s in=%s out=%s total=%s cost_brl=%s agent=%s session=%s",
                model_name, input_tokens, output_tokens, total_tokens,
                cost_brl, self.agent.id, session_id,
            )
            # Uma linha por resposta com o que diz se o modelo está saudável:
            # tempo e motivo de término. Um finish=length ou um tempo de 20s
            # aparecem aqui ANTES de virarem reclamação de cliente.
            logger.info(
                "[LLM SAUDE] model=%s finish=%s segundos=%.1f out_tokens=%s agent=%s",
                model_name, finish_reason, processing_time, output_tokens, self.agent.id,
            )

            return {
                'response': response_text,
                'session_id': session_id,
                'processing_time': processing_time,
                'model': model_name,
                'tokens_used': total_tokens,        # agora soma de TODAS as iterações
                'input_tokens': input_tokens,
                'output_tokens': output_tokens,
                'cost_brl': str(cost_brl),          # str p/ serialização JSON segura
                'order_created': created_order,
            }

        except Exception as e:
            from apps.agents.services.resposta_do_modelo import RespostaDoModeloInvalida
            if isinstance(e, RespostaDoModeloInvalida):
                # Tipo preservado: quem chama vê que foi a resposta, não a rede.
                raise
            logger.error("Erro ao processar mensagem: %s", type(e).__name__)
            raise BaseAPIException("Erro ao processar mensagem")

    def _registrar_resposta_barrada(self, invalida, finish_reason, start_time):
        """Resposta do modelo recusada: log de erro + alerta no GlitchTip.

        Até 17/09 nada disso existia — o vazamento só foi visto porque o dono
        leu a conversa. Agora cada recusa vira evento no GlitchTip com modelo,
        motivo e o começo do texto, e não depende de alguém ler o WhatsApp.
        """
        segundos = time.time() - start_time
        logger.error(
            "[LLM BARRADA] motivo=%s model=%s finish=%s segundos=%.1f agent=%s inicio=%r",
            invalida.motivo, self.agent.model_name, finish_reason, segundos,
            self.agent.id, (invalida.texto or '')[:200],
        )
        try:
            import sentry_sdk
            with sentry_sdk.push_scope() as escopo:
                escopo.set_tag('llm_model', self.agent.model_name)
                escopo.set_tag('llm_motivo', invalida.motivo)
                escopo.set_extra('finish_reason', finish_reason)
                escopo.set_extra('inicio_do_texto', (invalida.texto or '')[:500])
                sentry_sdk.capture_message(
                    f'Resposta do modelo barrada: {invalida.motivo}', level='error',
                )
        except Exception:  # noqa: BLE001 — alerta nunca derruba o atendimento
            pass

    def get_conversation_history(self, session_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        """
        Return serialized conversation history from Redis memory.
        """
        if not session_id:
            return []

        memory = self._get_memory(session_id)
        if not memory:
            return []

        try:
            messages = memory.messages[-max(1, int(limit)):]
            history: List[Dict[str, Any]] = []

            for msg in messages:
                role = 'assistant'
                if isinstance(msg, HumanMessage):
                    role = 'user'
                elif isinstance(msg, SystemMessage):
                    role = 'system'

                history.append({
                    'role': role,
                    'content': getattr(msg, 'content', '') or '',
                })

            return history
        except Exception:
            logger.exception("Erro ao buscar histórico da sessão %s", session_id)
            return []

    def clear_memory(self, session_id: str) -> bool:
        """
        Clear Redis-backed memory for a specific session.
        """
        if not session_id:
            return False

        memory = self._get_memory(session_id)
        if not memory:
            return False

        try:
            memory.clear()
            return True
        except Exception:
            logger.exception("Erro ao limpar memória da sessão %s", session_id)
            return False

    def process_message_stream(
        self,
        message: str,
        session_id: Optional[str] = None,
        phone_number: Optional[str] = None,
        conversation_id: Optional[str] = None
    ):
        """
        Process a message with streaming response.

        Yields chunks of the response as they arrive.
        """
        start_time = time.time()

        # Generate or use session ID
        if not session_id:
            session_id = self._generate_session_id()

        # Get memory
        memory = self._get_memory(session_id)

        # Build dynamic context
        dynamic_context = ""
        if phone_number or conversation_id:
            dynamic_context = self._build_dynamic_context(phone_number, conversation_id)

        # Prepare messages
        messages = []

        # Add system prompt with dynamic context
        system_prompt = self.agent.system_prompt or "Você é um assistente virtual. Responda em português."
        if dynamic_context:
            system_prompt = f"{system_prompt}\n\n{dynamic_context}"
        messages.append(SystemMessage(content=system_prompt))

        # Add memory/context if available
        if memory:
            try:
                history = memory.messages
                messages.extend(history[-self.agent.max_context_messages:])
            except Exception as e:
                logger.warning(f"Error loading memory: {e}")

        # Add user message
        messages.append(HumanMessage(content=message))

        try:
            # Call LLM with streaming
            full_response = ""
            for chunk in self.llm.stream(messages):
                if chunk.content:
                    full_response += chunk.content
                    yield {
                        'type': 'chunk',
                        'content': chunk.content,
                        'session_id': session_id,
                    }

            # Save to memory if enabled
            if memory:
                try:
                    memory.add_user_message(message)
                    memory.add_ai_message(full_response)
                except Exception as e:
                    logger.warning(f"Error saving to memory: {e}")

            # Calculate processing time
            processing_time = time.time() - start_time

            # Yield final message
            yield {
                'type': 'final',
                'response': full_response,
                'session_id': session_id,
                'processing_time': processing_time,
                'model': self.agent.model_name,
            }

        except Exception:
            logger.exception("Erro ao processar stream de mensagem")
            yield {
                'type': 'error',
                'error': 'Erro ao processar mensagem',
                'session_id': session_id,
            }
