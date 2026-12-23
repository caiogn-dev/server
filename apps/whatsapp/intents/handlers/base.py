"""
Base classes for WhatsApp intent handlers: HandlerResult + IntentHandler.
Also contains shared module-level helpers for product text parsing.
"""
import logging
import re
import unicodedata
from typing import Any, Dict, List, Optional

from decimal import Decimal
from apps.stores.models import StoreProduct

from apps.whatsapp.formatacao import moeda
from apps.whatsapp.pedir_localizacao import PEDIR_LOCALIZACAO, PEDIR_LOCALIZACAO_BOTAO

logger = logging.getLogger(__name__)


# ─── Shared helpers ───────────────────────────────────────────────────────────

def _normalize_text(s: str) -> str:
    """Remove accents and lowercase for fuzzy product matching."""
    return ''.join(
        c for c in unicodedata.normalize('NFD', s.lower())
        if unicodedata.category(c) != 'Mn'
    )


def nome_e_preco_do_item(produto, item):
    """Linha da sessão → ("Molho Mostarda e mel", preço unitário).

    O robô grava o sabor em `variant_id`; os resumos por botão liam só o
    produto e mostravam "Molho" com o preço do produto, mesmo quando o sabor
    tem preço próprio. O preço sai de StoreProductVariant.preco_vigente(), a
    mesma regra do carrinho.
    """
    variant_id = item.get('variant_id')
    if variant_id:
        try:
            sabor = produto.variants.filter(id=variant_id, is_active=True).first()
        except Exception:  # id torto na sessão: cai para o produto puro
            sabor = None
        if sabor:
            return f'{produto.name} {sabor.name}', sabor.preco_vigente()
    return produto.name, produto.preco_vigente()


def pedido_de_localizacao(prefixo: str = '', sufixo: str = '') -> 'HandlerResult':
    """Pede a localização com o botão nativo; reserva = texto do Anexar."""
    antes = f"{prefixo}\n\n" if prefixo else ''
    return HandlerResult.location_request(
        body=antes + PEDIR_LOCALIZACAO_BOTAO + sufixo,
        fallback_text=antes + PEDIR_LOCALIZACAO + sufixo,
    )


# ─── HandlerResult ─────────────────────────────────────────────────────────────

class HandlerResult:
    """Resultado do processamento de um handler."""

    def __init__(
        self,
        response_text: Optional[str] = None,
        use_interactive: bool = False,
        interactive_type: Optional[str] = None,
        interactive_data: Optional[Dict] = None,
        requires_llm: bool = False,
        suppress: bool = False,
    ):
        self.response_text = response_text
        self.use_interactive = use_interactive
        self.interactive_type = interactive_type
        self.interactive_data = interactive_data or {}
        self.requires_llm = requires_llm
        self.suppress = suppress

    @classmethod
    def silent(cls) -> 'HandlerResult':
        """Sem resposta nenhuma — o pipeline suprime o envio."""
        return cls(suppress=True)

    @classmethod
    def text(cls, text: str) -> 'HandlerResult':
        return cls(response_text=text)

    @classmethod
    def buttons(cls, body: str, buttons: list, header: Optional[str] = None,
                footer: Optional[str] = None) -> 'HandlerResult':
        return cls(
            response_text="BUTTONS_SENT",
            use_interactive=True,
            interactive_type='buttons',
            interactive_data={'body': body, 'buttons': buttons, 'header': header, 'footer': footer},
        )

    @classmethod
    def location_request(cls, body: str, fallback_text: str) -> 'HandlerResult':
        """Botão nativo "Enviar localização" (location_request_message).

        `response_text` é o texto de reserva (Anexar → Localização): quem não envia
        interativo — task, outro canal — manda o texto; e o webhook cai nele
        quando a Cloud API recusa o botão.
        """
        return cls(
            response_text=fallback_text,
            use_interactive=True,
            interactive_type='location_request',
            interactive_data={'body': body, 'fallback_text': fallback_text},
        )

    @classmethod
    def list_message(cls, body: str, button: str, sections: list) -> 'HandlerResult':
        return cls(
            response_text="LIST_SENT",
            use_interactive=True,
            interactive_type='list',
            interactive_data={'body': body, 'button': button, 'sections': sections},
        )

    @classmethod
    def product_list(
        cls,
        body: str,
        sections: list,
        header: Optional[str] = None,
        footer: Optional[str] = None,
        catalog_id: Optional[str] = None,
        fallback_sections: Optional[list] = None,
    ) -> 'HandlerResult':
        return cls(
            response_text="PRODUCT_LIST_SENT",
            use_interactive=True,
            interactive_type='product_list',
            interactive_data={
                'body': body,
                'sections': sections,
                'header': header,
                'footer': footer,
                'catalog_id': catalog_id,
                'fallback_sections': fallback_sections or [],
            },
        )

    @classmethod
    def catalog_message(
        cls,
        body: str,
        footer: Optional[str] = None,
        thumbnail_product_retailer_id: Optional[str] = None,
        fallback_sections: Optional[list] = None,
    ) -> 'HandlerResult':
        """Encaminha pro catálogo oficial do WhatsApp (carrinho nativo)."""
        return cls(
            response_text="CATALOG_SENT",
            use_interactive=True,
            interactive_type='catalog_message',
            interactive_data={
                'body': body,
                'footer': footer,
                'thumbnail_product_retailer_id': thumbnail_product_retailer_id,
                'fallback_sections': fallback_sections or [],
            },
        )

    @classmethod
    def cardapio_no_site(
        cls,
        body: str,
        url: str,
        foto: Optional[str] = None,
        botao: str = 'Ver cardápio',
    ) -> 'HandlerResult':
        """Foto nossa + botão que abre o cardápio no site (dono, 23/12)."""
        return cls(
            response_text=f"{body}\n{url}",
            use_interactive=True,
            interactive_type='cta_url',
            interactive_data={
                'body': body,
                'url': url,
                'display_text': botao,
                'header_image_url': foto or None,
                'footer': None,
            },
        )

    @classmethod
    def needs_llm(cls) -> 'HandlerResult':
        return cls(requires_llm=True)

    @classmethod
    def none(cls) -> 'HandlerResult':
        return cls()


# ─── IntentHandler base ────────────────────────────────────────────────────────

class IntentHandler:
    """Handler base para intenções."""

    def __init__(self, account, conversation, company_profile=None):
        self.account = account
        self.conversation = conversation
        self.company_profile = company_profile or getattr(account, 'company_profile', None)
        self._whatsapp_service = None
        self.store = self._get_store()

    @property
    def whatsapp_service(self):
        if self._whatsapp_service is None:
            from apps.whatsapp.services.whatsapp_api_service import WhatsAppAPIService
            self._whatsapp_service = WhatsAppAPIService(self.account)
        return self._whatsapp_service

    @property
    def company(self):
        return self.company_profile

    def _get_session_manager(self):
        from apps.automation.services import get_session_manager
        context_owner = self.company_profile or self.store or self.account
        return get_session_manager(context_owner, self.conversation.phone_number)

    def _get_store(self):
        if self.company_profile and hasattr(self.company_profile, 'store'):
            return self.company_profile.store
        return None

    def _bot_order_enabled(self) -> bool:
        """Toggle do lojista: o bot pode fechar pedidos pelo WhatsApp?"""
        settings_data = getattr(self.company_profile, 'settings', None) or {}
        return bool(settings_data.get('bot_order_enabled', True))

    def _order_cta_button(self):
        """CTA de pedido multi-tenant: configurável via settings['bot_cta']
        (ex.: Cê Saladas usa Montar Salada). Sem CTA custom retorna None —
        o default "Fazer Pedido" duplicava o Cardápio (fluxo enxuto 29/jul).
        Também retorna None quando o lojista desligou pedidos pelo bot."""
        if not self._bot_order_enabled():
            return None
        settings_data = getattr(self.company_profile, 'settings', None) or {}
        cta = settings_data.get('bot_cta') or {}
        if cta.get('id') and cta.get('title'):
            return {'id': str(cta['id']), 'title': str(cta['title'])[:20]}
        return None

    def _normalize_lookup_text(self, value: str) -> str:
        if not value:
            return ""
        normalized = unicodedata.normalize('NFD', str(value).lower())
        return ''.join(ch for ch in normalized if unicodedata.category(ch) != 'Mn')

    def _match_fixed_delivery_zone_from_text(self, message: str) -> Optional[Dict[str, Any]]:
        if not self.store:
            return None
        metadata = getattr(self.store, 'metadata', None) or {}
        zones = metadata.get('fixed_price_zones') or []
        if not zones:
            return None
        normalized_message = self._normalize_lookup_text(message)
        if not normalized_message:
            return None
        for zone in zones:
            keywords = list(zone.get('keywords') or [])
            if zone.get('name'):
                keywords.append(zone['name'])
            for keyword in keywords:
                normalized_keyword = self._normalize_lookup_text(keyword)
                if normalized_keyword and normalized_keyword in normalized_message:
                    return zone
        return None

    def _resultado_info_de_entrega(self, message: str = "") -> 'HandlerResult':
        """Info de entrega; sem endereço ainda, vai com o botão "Enviar localização"."""
        texto = self._build_delivery_info_text(message)
        if PEDIR_LOCALIZACAO not in texto:
            return HandlerResult.text(texto)
        return HandlerResult.location_request(
            body=texto.replace(PEDIR_LOCALIZACAO, PEDIR_LOCALIZACAO_BOTAO),
            fallback_text=texto,
        )

    def _build_delivery_info_text(self, message: str = "") -> str:
        if not self.store:
            return (
                "🚚 *Informações de entrega*\n\n"
                "Não consegui carregar os dados da loja agora. Tente novamente em instantes."
            )
        delivery_enabled = getattr(self.store, 'delivery_enabled', True)
        pickup_enabled = getattr(self.store, 'pickup_enabled', True)
        if not delivery_enabled and pickup_enabled:
            lines = ["🏪 *Retirada no local*", ""]
            address_parts = [
                getattr(self.store, 'address', ''),
                getattr(self.store, 'city', ''),
            ]
            address = ", ".join(p for p in address_parts if p)
            if address:
                lines.append(f"📍 {address}")
            lines.append("\nPara pedir, escolha os produtos no cardápio e selecione *Retirada* na finalização!")
            return "\n".join(lines)
        # Endereço que o cliente JÁ mandou não pode ser pedido de novo.
        # Em 09/ago o cliente enviou a localização, recebeu o frete de R$ 7,00
        # calculado, disse "esse é o endereço de entrega" — e 15 segundos depois
        # ouviu o pedido de localização de novo.
        salvo = {}
        try:
            salvo = self._get_session_manager().get_delivery_address_info() or {}
        except Exception:
            salvo = {}
        if salvo.get('address'):
            lines = ["🚚 *Entrega*", "", f"📍 {salvo['address']}"]
            taxa = salvo.get('fee')
            if taxa is not None:
                distancia = salvo.get('distance_km')
                sufixo = f" ({distancia} km)" if distancia else ""
                lines.append(f"🛵 Taxa de entrega{sufixo}: *{moeda(taxa)}*".replace('.', ','))
            else:
                lines.append("🛵 Vou calcular a taxa para esse endereço.")
            if self.store.min_order_value:
                lines.extend(["", f"Pedido mínimo: *{moeda(self.store.min_order_value)}*"])
            return "\n".join(lines)

        lines = [
            "🚚 *Entrega e Retirada*",
            "",
            "🛵 *Entrega:* Taxa varia conforme a localização.",
            PEDIR_LOCALIZACAO,
        ]
        if pickup_enabled:
            address_parts = [
                getattr(self.store, 'address', ''),
                getattr(self.store, 'city', ''),
            ]
            address = ", ".join(p for p in address_parts if p)
            lines.append("")
            if address:
                lines.append(f"🏪 *Retirada:* {address}")
            else:
                lines.append("🏪 *Retirada:* disponível em nossa loja!")
        if self.store.min_order_value:
            lines.extend(["", f"Pedido mínimo: *{moeda(self.store.min_order_value)}*"])
        return "\n".join(lines)

    def _build_location_text(self) -> str:
        if not self.store:
            return "📍 Não consegui localizar o endereço da loja agora."
        lines = [f"📍 *{self.store.name}*"]
        address_parts = [
            getattr(self.store, 'address', ''),
            getattr(self.store, 'city', ''),
            getattr(self.store, 'state', ''),
            getattr(self.store, 'zip_code', ''),
        ]
        formatted = ", ".join(part for part in address_parts if part)
        if formatted:
            lines.extend(["", formatted])
        whatsapp_number = getattr(self.store, 'whatsapp_number', '') or getattr(self.account, 'phone_number', '')
        if whatsapp_number:
            lines.extend(["", f"WhatsApp: {whatsapp_number}"])
        return "\n".join(lines)

    def _build_contact_text(self) -> str:
        if not self.store:
            return "📞 Não consegui carregar o contato da loja agora."
        lines = [f"📞 *Contato - {self.store.name}*"]
        if getattr(self.store, 'phone', ''):
            lines.append(f"• Telefone: {self.store.phone}")
        if getattr(self.store, 'whatsapp_number', ''):
            lines.append(f"• WhatsApp: {self.store.whatsapp_number}")
        if getattr(self.store, 'email', ''):
            lines.append(f"• E-mail: {self.store.email}")
        return "\n".join(lines)

    @staticmethod
    def _scheduled_line(order) -> str:
        """Linha "agendado para" quando o pedido tem scheduled_date."""
        sd = getattr(order, 'scheduled_date', None)
        if not sd:
            return ''
        st = getattr(order, 'scheduled_time', '') or ''
        when = sd.strftime('%d/%m') if hasattr(sd, 'strftime') else str(sd)
        return f"📅 *Agendado para:* {when}{f' às {st}' if st else ''}\n\n"

    def _send_pix_confirmation(self, order, pix_code: str) -> 'HandlerResult':
        from apps.stores.models import StoreOrderItem
        order_items = StoreOrderItem.objects.filter(order_id=order.id)
        items_text = '\n'.join(
            f"• {item.quantity}x {item.product_name}"
            for item in order_items
        )
        msg1 = (
            f"🧾 *Pedido #{order.order_number} recebido!*\n\n"
            f"{items_text}\n\n"
            f"{self._scheduled_line(order)}"
            f"💰 *Total: {moeda(order.total)}*\n\n"
            f"💳 *Para confirmar seu pedido, realize o pagamento via PIX* — "
            f"o código está na próxima mensagem 👇\n\n"
            f"_Mudou de ideia? Responda *cancelar*._"
        )
        try:
            self.whatsapp_service.send_text_message(to=self.conversation.phone_number, text=msg1)
        except Exception as exc:
            logger.warning("[_send_pix_confirmation] Erro ao enviar msg1: %s", exc)
        # Código copia-e-cola SOZINHO na mensagem: segurar → copiar. Botão
        # quick-reply "copiar" não copia nada, só ecoa o título na conversa.
        return HandlerResult.text(pix_code)

    def _handle_address_input(self, address_text: str) -> 'HandlerResult':
        session_manager = self._get_session_manager()
        if not self.store:
            session_manager.set_waiting_for_address(False)
            return self._ask_payment_method('delivery')
        address_text = self._endereco_com_quadra(session_manager, address_text)
        if address_text is None:
            return HandlerResult.text(
                "Qual a quadra? (ex.: 307 Norte, ARSE 72)\n\n"
                "Em Palmas alameda e lote se repetem em todas as quadras."
            )
        try:
            from apps.stores.services.geo import geo_service
            from apps.stores.services.endereco_de_palmas import (
                consulta_para_geocodificar, resultado_bate_com_o_setor, setor_digitado,
            )

            # Em Palmas a quadra localiza; alameda e lote se repetem em todas.
            # 25/09: "307 norte Al 19 lote 53" cru virou Plano Diretor SUL, 14 km.
            # localizar: nome de lugar ("Colégio Marista") vira o lugar, nunca
            # o centro genérico da cidade (Nair, 20/10).
            geo = geo_service.localizar(consulta_para_geocodificar(address_text))
            if geo and geo.get('lat') and not resultado_bate_com_o_setor(address_text, geo):
                logger.warning(
                    "[_handle_address_input] geocode devolveu outro setor para %r: %s",
                    address_text[:60], geo.get('formatted_address'),
                )
                session_manager.bump_address_attempts()
                return pedido_de_localizacao(
                    f"Não achei esse endereço na *{setor_digitado(address_text)}*."
                )
            if not geo or not geo.get('lat'):
                # Anti-loop: na 2ª falha consecutiva (geo fora do ar, key
                # bloqueada etc.) aceita o endereço como digitado com a taxa
                # padrão e segue o checkout — nunca prende o cliente aqui.
                attempts = session_manager.bump_address_attempts()
                if attempts >= 2 and not _parece_endereco(address_text):
                    # 07/10: "desisto" virou o endereço do Dr. Matheus e o bot
                    # pediu o pagamento. Texto sem cara de endereço não é
                    # aceito às cegas: oferece a localização ou um atendente.
                    # Sem botão de Atendente (11/12): a localização resolve, e quem
                    # escrever "atendente" continua indo para a equipe.
                    return pedido_de_localizacao("Ainda não achei esse endereço aqui 😔")
                if attempts >= 2:
                    logger.warning(
                        "[_handle_address_input] Geocode falhou %s vezes — "
                        "aceitando endereço como digitado", attempts,
                    )
                    default_fee = float(getattr(self.store, 'default_delivery_fee', 0) or 0)
                    session_manager.save_delivery_address_info(address=address_text, fee=default_fee)
                    session_manager.clear_address_attempts()
                    return self._ask_payment_method('delivery')
                city = getattr(self.store, 'city', '') or ''
                where = f" em {city}" if city else ""
                return pedido_de_localizacao(f"Não consegui localizar esse endereço{where}.")
            session_manager.clear_address_attempts()
            return self._process_location_and_ask_payment(
                session_manager=session_manager,
                geo_svc=geo_service,
                lat=geo['lat'],
                lng=geo['lng'],
                formatted_address=geo.get('formatted_address', address_text),
                address_components=geo.get('address', {}),
            )
        except Exception as exc:
            logger.error("[_handle_address_input] Erro geocode: %s", exc, exc_info=True)
            default_fee = float(getattr(self.store, 'default_delivery_fee', 0) or 0)
            session_manager.save_delivery_address_info(address=address_text, fee=default_fee)
        return self._ask_payment_method('delivery')

    def _endereco_com_quadra(self, session_manager, texto: str) -> Optional[str]:
        """Em Palmas, sem quadra + setor o bot pergunta a quadra UMA vez.

        None = acabou de perguntar. Na resposta, a quadra vem na FRENTE do que
        foi guardado: `analisar` lê a primeira dezena como quadra, e
        "Alameda 19 …, 307 norte" viraria quadra 19.
        """
        from apps.stores.services.busca_de_produto import normalizar
        from apps.stores.services.endereco_de_palmas import analisar

        if normalizar(getattr(self.store, 'city', '')) != 'palmas':
            return texto
        perguntou, guardado = session_manager.tirar_endereco_sem_quadra()
        if guardado:
            return f'{texto}, {guardado}'
        dado = analisar(texto)
        if perguntou or ('quadra' in dado and 'setor' in dado):
            return texto
        session_manager.pedir_quadra(texto)
        return None

    def _handle_location_input(self, lat: float, lng: float, address_hint: str = '') -> 'HandlerResult':
        session_manager = self._get_session_manager()
        if not self.store:
            session_manager.set_waiting_for_address(False)
            return self._ask_payment_method('delivery')
        try:
            from apps.stores.services.geo import geo_service
            address_display = address_hint
            rev_components: dict = {}
            if not address_display:
                try:
                    rev = geo_service.reverse_geocode(lat, lng)
                    if rev:
                        address_display = rev.get('formatted_address', f"{lat:.6f}, {lng:.6f}")
                        rev_components = {
                            k: v for k, v in rev.items()
                            if k in ('street', 'house_number', 'neighborhood', 'city', 'state', 'state_code', 'zip_code')
                            and v
                        }
                except Exception:
                    address_display = f"{lat:.6f}, {lng:.6f}"
            # Ponto sem nome no Google (Orla da Graciosa, 07/10): sem texto, o
            # "Entregar no mesmo endereço?" não aparecia e o cliente digitava
            # tudo de novo. O pino vale — o rótulo diz de onde ele veio.
            if not (address_display or '').strip():
                address_display = 'Localização enviada pelo WhatsApp'
            return self._process_location_and_ask_payment(
                session_manager=session_manager,
                geo_svc=geo_service,
                lat=lat,
                lng=lng,
                formatted_address=address_display,
                address_components=rev_components,
            )
        except Exception as exc:
            logger.error("[_handle_location_input] Erro: %s", exc, exc_info=True)
            default_fee = float(getattr(self.store, 'default_delivery_fee', 0) or 0)
            session_manager.save_delivery_address_info(address=address_hint or f"{lat},{lng}", fee=default_fee)
        return self._ask_payment_method('delivery')

    def _process_location_and_ask_payment(
        self,
        session_manager,
        geo_svc,
        lat: float,
        lng: float,
        formatted_address: str,
        address_components: dict = None,
    ) -> 'HandlerResult':
        from apps.stores.services.unified_delivery_service import UnifiedDeliveryService

        fee_result = UnifiedDeliveryService.calculate_delivery_fee(
            store=self.store,
            delivery_method='delivery',
            lat=lat,
            lng=lng,
        )

        if not fee_result.get('success'):
            return HandlerResult.text(
                "😔 Infelizmente seu endereço está fora da nossa área de entrega.\n\n"
                "Você pode retirar o pedido em nossa loja! Digite *retirada* para continuar."
            )

        fee = Decimal(str(fee_result.get('fee', 0)))
        distance_km = fee_result.get('distance_km')
        duration_minutes = fee_result.get('duration_minutes')
        session_manager.save_delivery_address_info(
            address=formatted_address,
            fee=float(fee),
            distance_km=distance_km,
            duration_minutes=duration_minutes,
            lat=lat,
            lng=lng,
            address_components=address_components or {},
        )
        try:
            pending = session_manager.get_pending_order_items()
        except Exception:
            pending = []
        if not pending:
            dist_text = f" ({distance_km:.1f} km)" if distance_km else ""
            time_text = f" (~{int(duration_minutes)} min)" if duration_minutes else ""
            fee_fmt = moeda(fee) if fee > 0 else "Grátis 🎉"
            session_manager.set_waiting_for_notes(False)
            return HandlerResult.buttons(
                body=(
                    f"✅ *Entregamos aí!*\n\n"
                    f"📍 {formatted_address}\n"
                    f"🛵 Taxa de entrega{dist_text}{time_text}: *{fee_fmt}*\n\n"
                    f"Escolha um item no cardápio para montar seu pedido 👇"
                ),
                buttons=[{'id': 'view_menu', 'title': '📋 Ver Cardápio'}],
            )
        # 25/09: 307 Norte virou Plano Diretor Sul, 14 km, e o frete de R$ 19,30
        # foi cobrado sem pergunta. Longe demais, o cliente confere antes.
        limite = float((getattr(self.store, 'metadata', None) or {}).get('distancia_maxima_sem_confirmar_km', 10))
        if distance_km and float(distance_km) > limite:
            km = f'{float(distance_km):.1f}'.rstrip('0').rstrip('.').replace('.', ',')
            return HandlerResult.buttons(
                body=f"📍 {formatted_address}\n\n🤔 Ficou a {km} km — confirma esse endereço?",
                buttons=[
                    {'id': 'endereco_confirmado', 'title': '✅ Confirmo'},
                    {'id': 'new_address', 'title': '✏️ Outro endereço'},
                ],
            )
        return self._show_order_summary_and_ask_notes(
            delivery_method='delivery',
            delivery_address=formatted_address,
            delivery_fee=float(fee),
            distance_km=distance_km,
            duration_minutes=duration_minutes,
        )

    def _ask_delivery_method(self, items: List[Dict[str, Any]]) -> 'HandlerResult':
        try:
            session_manager = self._get_session_manager()
            session_manager.save_pending_order_items(items)
        except Exception as exc:
            logger.warning("[_ask_delivery_method] Erro ao salvar itens pendentes: %s", exc)
        store = self.store
        delivery_enabled = getattr(store, 'delivery_enabled', True) if store else True
        pickup_enabled = getattr(store, 'pickup_enabled', True) if store else True
        buttons = []
        if delivery_enabled:
            buttons.append({'id': 'order_delivery', 'title': '🛵 Entrega'})
        if pickup_enabled:
            buttons.append({'id': 'order_pickup', 'title': '🏪 Retirada'})
        if not buttons:
            buttons = [{'id': 'order_delivery', 'title': '🛵 Entrega'}]
        return HandlerResult.buttons(body="📦 *Como prefere receber seu pedido?*", buttons=buttons)

    def _ask_payment_method(self, delivery_method: str) -> 'HandlerResult':
        try:
            session_manager = self._get_session_manager()
            session_manager.save_pending_delivery_method(delivery_method)
        except Exception as exc:
            logger.warning("[_ask_payment_method] Erro ao salvar delivery_method: %s", exc)
        buttons = [
            {'id': 'pay_pix', 'title': '💠 PIX'},
            {'id': 'pay_card', 'title': '💳 Cartão Crédito/Débito'},
        ]
        if delivery_method == 'pickup':
            buttons.append({'id': 'pay_pickup', 'title': '💵 Pagar na Retirada'})
        return HandlerResult.buttons(body="💳 *Como prefere pagar?*", buttons=buttons)

    def _show_order_summary_and_ask_notes(
        self,
        delivery_method: str,
        delivery_address: str = '',
        delivery_fee: float = 0.0,
        distance_km: float = None,
        duration_minutes: float = None,
        include_change_button: bool = False,
    ) -> 'HandlerResult':
        try:
            session_manager = self._get_session_manager()
            items = session_manager.get_pending_order_items()
            session_manager.set_waiting_for_notes(True)
        except Exception as exc:
            logger.warning("[_show_order_summary_and_ask_notes] Erro ao acessar sessão: %s", exc)
            items = []
        lines = ["📋 *Resumo do seu pedido:*\n"]
        subtotal = 0.0
        if items and self.store:
            for it in items:
                try:
                    p = StoreProduct.objects.get(id=it['product_id'], is_active=True)
                    qty = int(it.get('quantity', 1))
                    nome, preco = nome_e_preco_do_item(p, it)
                    item_total = qty * float(preco)
                    subtotal += item_total
                    price_fmt = moeda(item_total)
                    lines.append(f"• {qty}x {nome} — {price_fmt}")
                except Exception as exc:
                    logger.warning("[_show_order_summary_and_ask_notes] Produto %s: %s", it.get('product_id'), exc)
        fee = float(delivery_fee or 0)
        total = subtotal + fee
        if delivery_method == 'delivery':
            dist_text = f" ({distance_km:.1f} km)" if distance_km else ""
            time_text = f" (~{int(duration_minutes)} min)" if duration_minutes else ""
            fee_fmt = moeda(fee) if fee > 0 else "Grátis 🎉"
            addr_display = delivery_address or 'a definir'
            lines.append(f"\n📍 *Endereço:* {addr_display}")
            lines.append(f"🛵 *Taxa de entrega{dist_text}{time_text}:* {fee_fmt}")
        else:
            lines.append("\n🏪 *Retirada no local*")
        total_fmt = moeda(total)
        lines.append(f"\n💰 *Total: {total_fmt}*")
        # Observação é OPT-IN (menos 1 passo pra todo mundo): os botões de
        # pagamento já vêm aqui; texto digitado antes vira observação
        # (waiting_for_notes segue True → _handle_notes_input captura).
        lines.append(
            "\n📝 Alguma observação? É só digitar _(ex: sem cebola)_.\n"
            "Ou escolha o pagamento pra fechar:"
        )
        return HandlerResult.buttons(
            body="\n".join(lines),
            buttons=self._payment_buttons(delivery_method, include_change=include_change_button),
        )

    @staticmethod
    def _payment_buttons(delivery_method: str, include_change: bool = False) -> List[Dict[str, str]]:
        buttons = [
            {'id': 'pay_pix', 'title': '💠 PIX'},
            {'id': 'pay_card', 'title': '💳 Cartão'},
        ]
        if include_change:
            buttons.append({'id': 'change_details', 'title': '✏️ Alterar'})
        elif delivery_method == 'pickup':
            buttons.append({'id': 'pay_pickup', 'title': '💵 Pagar na Retirada'})
        return buttons

    def _responder_sobre_pagamento_ja_feito(self) -> 'HandlerResult':
        """Responde a quem diz que já pagou, olhando o pedido de verdade.

        Nunca oferece um novo link antes de olhar: o pedido pode estar pago
        (basta confirmar), ou ter cobrança pendente que só falta o gateway
        avisar — e nos dois casos mandar cobrar de novo é o pior movimento.
        """
        pedido = self._pedido_recente_do_cliente()

        if pedido is None:
            return HandlerResult.text(
                "Obrigado pelo aviso! 🙏 Só que aqui ainda não encontrei um "
                "pedido no seu nome.\n\n"
                "Se você pagou por um link, me manda o comprovante que a gente "
                "confere pra você agora."
            )

        from apps.stores.models import StoreOrder

        if pedido.payment_status == StoreOrder.PaymentStatus.PAID:
            return HandlerResult.text(
                f"Pagamento confirmado! ✅\n\n"
                f"Pedido *#{pedido.order_number}* — {moeda(pedido.total)}\n\n"
                "Já está com a cozinha. Obrigado! 🎉"
            )

        # Pagou mas o gateway ainda não avisou (ou o aviso se perdeu). Não
        # oferecer nova cobrança — conferir.
        return HandlerResult.text(
            f"Obrigado pelo aviso! 🙏 Anotei aqui que o pedido "
            f"*#{pedido.order_number}* foi pago.\n\n"
            "A confirmação do banco às vezes demora alguns minutinhos. Se você "
            "puder mandar o comprovante, a gente já libera na hora — e não "
            "precisa pagar de novo."
        )

    def _pedido_recente_do_cliente(self):
        """Último pedido deste telefone nesta loja. None quando não houver."""
        from apps.stores.models import StoreOrder

        telefone = getattr(getattr(self, 'conversation', None), 'phone_number', None)
        if not telefone:
            return None
        sufixo = ''.join(c for c in str(telefone) if c.isdigit())[-8:]
        if not sufixo:
            return None
        return (
            StoreOrder.objects
            .filter(store=self.store, customer_phone__endswith=sufixo)
            .exclude(status__in=['cancelled', 'refunded'])
            .order_by('-created_at')
            .first()
        )

    @staticmethod
    def _forma_de_pagamento_digitada(normalizado: str) -> str:
        """'pay_pix' / 'pay_card' quando a frase curta é escolha de pagamento."""
        import re
        if not normalizado or len(normalizado) > 40:
            return ''
        if re.search(r'\bpix\b', normalizado):
            return 'pay_pix'
        if re.search(r'\b(cartao|credito|debito)\b', normalizado):
            return 'pay_card'
        return ''

    def _handle_notes_input(self, notes_text: str) -> 'HandlerResult':
        _SKIP_WORDS = {
            'nao', 'n', 'nn', 'no', 'nope', 'nada', 'ok', 'okay', 'tudo bem',
            'tudo certo', 'sem observacao', 'sem observacoes', 'nenhuma',
            'nenhum', 'negativo', 'pode ser', 'pode', 'ta', 'ta bom', 'tá', 'tá bom',
            'sem obs', 'sem nada', 'nao tem', 'nao ha', 'sem', 'nothing',
        }
        session_manager = self._get_session_manager()
        normalized = self._normalize_lookup_text(notes_text)

        # Pedir produto não é observação.
        #
        # 13/ago, Yeda × Cê Saladas: com o resumo na tela, ela escreveu "Quero
        # salada" e recebeu "✅ Anotado: Quero salada". O carrinho ficou com 1
        # suco, o PIX saiu R$ 20,00, a dona cancelou o pedido e refez R$ 100,01
        # na mão. Tudo porque aqui só existiam duas saídas: palavra de pular, ou
        # observação.
        # Forma de pagamento digitada não é recado pra cozinha.
        #
        # 06/10, Ray: com o resumo na tela escreveu "Pode ser pix" e recebeu
        # "✅ Anotado: Pode ser pix" + os botões de novo.
        # "Foi pago com cartão" é aviso de pagamento feito, não escolha — esse
        # caso é tratado abaixo e não pode virar uma segunda cobrança.
        from apps.stores.services.busca_de_produto import parece_aviso_de_pagamento as _ja_pagou
        forma = '' if _ja_pagou(notes_text) else self._forma_de_pagamento_digitada(normalized)
        if forma:
            from .interactive import InteractiveReplyHandler
            return InteractiveReplyHandler(
                self.account, self.conversation, self.company_profile,
            )._handle_payment_choice(forma)

        if normalized not in _SKIP_WORDS:
            from apps.stores.services.busca_de_produto import (
                parece_aviso_de_pagamento,
                parece_pedido_de_produto,
            )

            # Avisar que pagou não é observação.
            #
            # 31/08, Dênia × Cê Saladas: ela pagou R$ 35,99 no cartão e voltou
            # pelo botão do Mercado Pago, que abre o WhatsApp com o texto pronto
            # da página de sucesso. O bot respondeu "✅ Anotado: Olá! Gostaria de
            # confirmar meu pedido #ac83efdc-…" e perguntou "Como prefere
            # pagar?" a quem já tinha pagado — e depois mandou um SEGUNDO link
            # de cobrança. Guardar isso como recado pra cozinha, além de sujar a
            # comanda, arrisca cobrar a mesma pessoa duas vezes.
            if parece_aviso_de_pagamento(notes_text):
                return self._responder_sobre_pagamento_ja_feito()

            achado = parece_pedido_de_produto(self.store, notes_text)
            if achado is not None:
                return HandlerResult.buttons(
                    body=(
                        f"Ah, você quer *{achado.name}*? 🥗\n\n"
                        "Isso é um item, não uma observação — então não anotei "
                        "como recado pra cozinha.\n\n"
                        "Toque abaixo pra escolher no cardápio e adicionar ao "
                        "pedido, ou me diga a observação de outro jeito."
                    ),
                    buttons=[
                        {'id': 'add_more_items', 'title': '➕ Adicionar item'},
                        {'id': 'pay_pix', 'title': '💠 Fechar assim'},
                    ],
                )

        notes = '' if normalized in _SKIP_WORDS else notes_text.strip()
        try:
            session_manager.save_customer_notes(notes)
            delivery_method = session_manager.get_pending_delivery_method()
        except Exception as exc:
            logger.warning("[_handle_notes_input] Erro ao salvar observações: %s", exc)
            delivery_method = 'delivery'
        note_line = f"✅ _Anotado: {notes}_\n\n" if notes else ""
        return HandlerResult.buttons(
            body=f"{note_line}💳 *Como prefere pagar?*",
            buttons=self._payment_buttons(delivery_method),
        )

    def _finalize_order(
        self,
        items: List[Dict[str, Any]],
        delivery_method: str,
        payment_method: str = 'pix',
        delivery_address: str = '',
        customer_notes: str = '',
        delivery_fee_override: float = None,
        addr_info: dict = None,
    ) -> 'HandlerResult':
        from apps.whatsapp.services import create_order_from_whatsapp
        store_slug = getattr(self.store, 'slug', '') if self.store else ''
        if not store_slug:
            return HandlerResult.text("❌ Loja não disponível no momento.")
        scheduled_date, scheduled_time = None, ''
        try:
            sched = self._get_session_manager().get_scheduling()
            if sched.get('date'):
                from datetime import date as _date
                scheduled_date = _date.fromisoformat(sched['date'])
                scheduled_time = sched.get('time') or ''
        except Exception as exc:
            logger.warning("[_finalize_order] Erro ao ler agendamento: %s", exc)
        result = create_order_from_whatsapp(
            store_slug=store_slug,
            phone_number=self.conversation.phone_number,
            items=items,
            customer_name=self.get_customer_name(),
            delivery_address=delivery_address,
            customer_notes=customer_notes,
            delivery_method=delivery_method,
            payment_method=payment_method,
            delivery_fee_override=delivery_fee_override,
            addr_info=addr_info,
            scheduled_date=scheduled_date,
            scheduled_time=scheduled_time,
        )
        if not result.get('success'):
            error = result.get('error', 'Erro desconhecido')
            if result.get('regiao'):
                return HandlerResult.text(
                    f"⚠️ {error}\n\nQuer ajustar o pedido? Digite *cardápio* ou fale com um atendente. 🙏"
                )
            if 'Erros de estoque' in error or 'fora de estoque' in error.lower() or 'estoque insuficiente' in error.lower():
                import re
                esgotados = list(dict.fromkeys(re.findall(r"'product_name': '([^']+)'", error)))
                if esgotados:
                    lista = '\n'.join(f'• {nome}' for nome in esgotados)
                    return HandlerResult.text(
                        f"⚠️ *Acabou por agora:*\n{lista}\n\n"
                        "Seu pedido ainda não foi feito e nada foi cobrado. "
                        "Digite *cardápio* para trocar o item ou fale com um atendente. 🙏"
                    )
                return HandlerResult.text(
                    "⚠️ *Um ou mais itens do seu pedido estão indisponíveis no momento.*\n\n"
                    "Por favor, revise seu pedido ou fale com um atendente para verificar o cardápio atualizado. 🙏"
                )
            return HandlerResult.text(
                "❌ Não conseguimos finalizar seu pedido agora.\n\nTente novamente em instantes ou fale com um atendente."
            )
        order = result['order']
        payment_data = result.get('payment_data', {})
        pm = result.get('payment_method', payment_method)

        # O pedido existe: o checkout FECHA aqui.
        #
        # 31/08, Dênia: o bot perguntou "alguma observação?" (sessão marcada
        # `waiting_for_notes`), ela não digitou — tocou no botão *Cartão*. O
        # pedido nasceu, o link foi enviado, e a sessão continuou parada nesse
        # passo. `fallback.py` roteia por `is_waiting_for_notes()`, então TODA
        # mensagem seguinte dela virou observação: a confirmação de pagamento
        # que o Mercado Pago devolveu foi "anotada" e o bot pediu pagamento de
        # novo. O handler estava certo; a HORA em que ele rodava é que não.
        #
        # Só no sucesso: pedido que falhou (estoque, gateway fora) precisa
        # deixar o cliente corrigir e tentar de novo.
        self._fechar_checkout()
        if pm == 'pix':
            if payment_data.get('success'):
                return self._send_pix_confirmation(order, payment_data['pix_code'])
            # Mercado Pago não gerou: com chave cadastrada, o cliente paga assim
            # mesmo — antes ficava "tente novamente" até um atendente aparecer.
            if self._chave_pix_da_loja()[0]:
                return HandlerResult.text(self._mensagem_pix_pela_chave(order))
            error_msg = payment_data.get('error', 'Tente novamente em instantes')
            return HandlerResult.text(
                f"✅ *Pedido #{order.order_number} criado!*\n\n"
                f"💰 Total: {moeda(order.total)}\n\n"
                f"⚠️ Erro ao gerar PIX: {error_msg}\n\n"
                f"Por favor, tente novamente ou fale com um atendente."
            )
        if pm == 'card':
            if payment_data.get('success'):
                checkout_link = payment_data.get('checkout_link', '')
                return HandlerResult.text(
                    f"🧾 *Pedido #{order.order_number} recebido!*\n\n"
                    f"{self._scheduled_line(order)}"
                    f"💰 *Total: {moeda(order.total)}*\n\n"
                    f"💳 *Para confirmar seu pedido, pague com cartão pelo link seguro do Mercado Pago:*\n"
                    f"{checkout_link}"
                )
            error_msg = payment_data.get('error', 'Tente novamente')
            return HandlerResult.text(
                f"🧾 *Pedido #{order.order_number} recebido!*\n\n"
                f"💰 Total: {moeda(order.total)}\n"
                f"⚠️ Erro ao gerar link de pagamento: {error_msg}"
            )
        return HandlerResult.text(
            f"🧾 *Pedido #{order.order_number} recebido!*\n\n"
            f"{self._scheduled_line(order)}"
            f"💰 *Total: {moeda(order.total)}*\n\n"
            f"💵 Pagamento na retirada — nos vemos em breve! 🏪"
        )

    def _chave_pix_da_loja(self):
        """(chave, titular) cadastrados em `store.metadata`. ('', '') sem chave."""
        meta = getattr(self.store, 'metadata', None) or {}
        return (str(meta.get('chave_pix') or '').strip(), str(meta.get('chave_pix_titular') or '').strip())

    def _mensagem_pix_pela_chave(self, order) -> str:
        chave, titular = self._chave_pix_da_loja()
        linha_titular = f"\n👤 {titular}" if titular else ''
        return (
            f"🧾 *Pedido #{order.order_number}*\n\n"
            f"💰 *Total: {moeda(order.total)}*\n\n"
            f"💠 Pague pela *chave PIX* da loja:\n{chave}{linha_titular}\n\n"
            "Depois é só mandar o comprovante aqui. 🙏"
        )

    def _cobrar_por_pix(self, order) -> 'HandlerResult':
        """Cobra por PIX um pedido que JÁ existe (o cliente escolheu cartão e mudou de ideia).

        06/10, Lívia e Ray: depois do link de cartão, tocar em PIX respondia
        "Não encontrei itens no seu pedido" — o carrinho já tinha virado pedido.
        """
        from apps.whatsapp.services.order_service import WhatsAppOrderService

        if order.payment_method != 'pix':
            order.payment_method = 'pix'
            order.save(update_fields=['payment_method', 'updated_at'])
        try:
            servico = WhatsAppOrderService(self.store, self.conversation.phone_number, order.customer_name or '')
            pix = servico._generate_pix(order)
        except Exception:
            logger.exception('[_cobrar_por_pix] Falha ao gerar PIX do pedido %s', order.order_number)
            pix = {'success': False}
        if pix.get('success') and pix.get('pix_code'):
            return self._send_pix_confirmation(order, pix['pix_code'])
        if self._chave_pix_da_loja()[0]:
            return HandlerResult.text(self._mensagem_pix_pela_chave(order))
        return HandlerResult.text(
            f"Não consegui gerar o PIX do pedido *#{order.order_number}* agora. 😕\n\n"
            "Digite *atendente* que alguém da loja te passa a chave."
        )

    def _pedido_esperando_pagamento(self):
        """Pedido recente (6 h) deste cliente que ainda não foi pago. None se não houver."""
        from datetime import timedelta
        from django.utils import timezone
        pedido = self._pedido_recente_do_cliente()
        if pedido is None:
            return None
        if pedido.payment_status in ('paid', 'refunded'):
            return None
        if pedido.created_at < timezone.now() - timedelta(hours=6):
            return None
        return pedido

    def _fechar_checkout(self) -> None:
        """Encerra os estados de espera do checkout depois que o pedido nasce.

        Nunca levanta: falhar aqui não pode derrubar a confirmação de um pedido
        que já existe no banco — o cliente ficaria sem resposta com o dinheiro
        a caminho.
        """
        try:
            sessao = self._get_session_manager()
            sessao.set_waiting_for_notes(False)
            sessao.set_waiting_for_address(False)
            # Sem isto o próximo pedido nasce com os itens do anterior colados.
            sessao.clear_pending_order_items()
        except Exception as exc:
            logger.warning("[_fechar_checkout] Erro ao encerrar o checkout: %s", exc)

    def handle(self, intent_data: Dict[str, Any]) -> HandlerResult:
        raise NotImplementedError

    def get_customer_name(self) -> str:
        """Nome sem letra ("." e emoji são nomes comuns no WhatsApp) vira 'Cliente'.

        28/09: "Olá, .! 👋 Bem-vindo(a)".
        """
        nome = (getattr(self.conversation, 'contact_name', None) or '').strip()
        return nome if any(c.isalpha() for c in nome) else 'Cliente'


_RE_SINAL_DE_ENDERECO = re.compile(
    r'\d|\b(rua|r\.|quadra|qd|q\.|alameda|al\.?|avenida|av\.?|lote|lt|casa|apto|apartamento'
    r'|setor|bairro|jardim|jd|condominio|condomínio|residencial|travessa|tv|rodovia|chacara|chácara)\b',
    re.IGNORECASE,
)


def _parece_endereco(texto: str) -> bool:
    """Tem número ou palavra de endereço — o mínimo para aceitar sem achar no mapa."""
    return bool(_RE_SINAL_DE_ENDERECO.search(texto or ''))
