import logging
from typing import Any, Dict, Optional

from .base import HandlerResult, IntentHandler, pedido_de_localizacao

logger = logging.getLogger(__name__)


class HumanHandoffHandler(IntentHandler):
    """Handler para transferência para humano."""

    #: chave de `atendimento_humano.MOTIVOS` — o que o atendente lê na fila.
    motivo = 'cliente_pediu'

    def handle(self, intent_data: Dict[str, Any]) -> HandlerResult:
        logger.info(f"[HumanHandoffHandler] Human handoff requested by {self.get_customer_name()}")
        try:
            from apps.conversations.services.atendimento_humano import MOTIVOS
            from apps.conversations.services.conversation_service import ConversationService
            ConversationService().switch_to_human(
                str(self.conversation.id), motivo=MOTIVOS.get(self.motivo, self.motivo),
            )
            logger.info(f"[HumanHandoffHandler] Conversation {self.conversation.id} switched to human mode")
        except Exception as exc:
            logger.warning(f"[HumanHandoffHandler] switch_to_human failed: {exc}")
        # Quem chama gente sai do checkout. 25/09: a transferência limpava só as
        # esperas; itens e notas ficavam, e o botão 💠 PIX da mensagem anterior
        # (que passa pelo modo humano) fechava o pedido errado por cima do
        # atendente.
        havia_pedido = False
        try:
            havia_pedido = self._get_session_manager().deixar_pedido_de_lado()
        except Exception as exc:
            logger.warning("[HumanHandoffHandler] Failed to clear session state: %s", exc)
        return self._resposta(havia_pedido)

    def _resposta(self, havia_pedido: bool) -> HandlerResult:
        # No jeito do dono (11/12): quem responde a seguir é ele mesmo — nada
        # de "Transferindo para atendimento humano".
        if havia_pedido:
            return HandlerResult.text(
                "Claro! Já deixei seu pedido de lado, só um instante que monto com você aqui ☺️"
            )
        return HandlerResult.text("Claro! Só um instante que já te respondo ☺️")


class ClienteBravoHandler(HumanHandoffHandler):
    """Cliente muito bravo (raiva.py): perdão no jeito do dono e a conversa é dele (11/12)."""

    motivo = 'cliente_bravo'

    def _resposta(self, havia_pedido: bool) -> HandlerResult:
        return HandlerResult.text("Peço perdão de coração 🙏\n\nJá tô vendo isso aqui agora pra você")


class PerguntouSeERoboHandler(HumanHandoffHandler):
    """"É robô?" a sério: o bot não mente — e chama a equipe (11/12)."""

    motivo = 'perguntou_se_e_robo'

    def _resposta(self, havia_pedido: bool) -> HandlerResult:
        loja = getattr(self.store, 'name', '') if getattr(self, 'store', None) else ''
        daqui = f" da {loja}" if loja else ""
        return HandlerResult.text(
            f"Aqui é o atendimento automático{daqui} ☺️\n\nJá chamei a equipe pra falar com você"
        )


class TravouNoPedidoHandler(HumanHandoffHandler):
    """Quer comprar e travou no meio do pedido: gente fecha (07/10, Dr. Matheus).

    O que estava sendo montado vai na resposta — fica no chat para o
    atendente ler sem perguntar de novo. O checkout automático sai de cena
    como em toda transferência (`deixar_pedido_de_lado`).
    """

    motivo = 'travou_no_pedido'

    def handle(self, intent_data: Dict[str, Any]) -> HandlerResult:
        self._resumo = ''
        try:
            from apps.stores.models import StoreProduct
            sessao = self._get_session_manager()
            itens = sessao.get_pending_order_items() or []
            nomes = dict(StoreProduct.objects.filter(
                id__in=[i.get('product_id') for i in itens if i.get('product_id')],
            ).values_list('id', 'name'))
            linhas = [
                f"• {int(i.get('quantity') or 1)}x {nomes.get(_uuid(i.get('product_id')), 'item')}"
                for i in itens if i.get('product_id')
            ]
            endereco = (sessao.get_delivery_address_info() or {}).get('address') or ''
            if linhas:
                self._resumo = "\n".join(linhas) + (f"\n📍 {endereco}" if endereco else "")
        except Exception as exc:
            logger.warning("[TravouNoPedidoHandler] resumo do pedido falhou: %s", exc)
        return super().handle(intent_data)

    def _resposta(self, havia_pedido: bool) -> HandlerResult:
        pedido = f"\n\nSeu pedido:\n{self._resumo}" if self._resumo else ""
        return HandlerResult.text(
            "Peço perdão pela volta toda 🙏\n\n"
            "Já vou fechar seu pedido com você aqui"
            f"{pedido}"
        )


def _uuid(valor):
    import uuid
    try:
        return uuid.UUID(str(valor))
    except (TypeError, ValueError):
        return valor


class ReclamacaoHandler(HumanHandoffHandler):
    """Pedido que chegou com problema: gente resolve, não menu (25/09)."""

    motivo = 'reclamacao'

    def _resposta(self, havia_pedido: bool) -> HandlerResult:
        return HandlerResult.text(
            "Poxa, peço perdão 😔\n\n"
            "Me manda uma foto do pedido por gentileza, que já vejo isso pra você"
        )


class AffirmativeHandler(IntentHandler):
    """
    Handler para mensagens afirmativas ("Sim", "Ok", "Pode ser") sem contexto de botão.
    Interpreta a resposta com base no estado atual da sessão para evitar cair no LLM
    e causar busca de produto com o texto literal da confirmação.
    """

    def handle(self, intent_data: Dict[str, Any]) -> HandlerResult:
        logger.info('[AffirmativeHandler] Afirmativo recebido — verificando contexto de sessão')
        try:
            session_manager = self._get_session_manager()

            # "Entendi: 1× … Certo?" respondido digitando em vez de tocar no botão.
            from .pedido_digitado import PedidoDigitadoHandler
            pedido = PedidoDigitadoHandler(self.account, self.conversation, self.company_profile)
            if pedido.ha_pedido_para_confirmar():
                return pedido.confirmar()

            # Esperando observações → "Sim" = sem observações, prosseguir
            if session_manager.is_waiting_for_notes():
                logger.info('[AffirmativeHandler] Sessão waiting_for_notes — tratando como sem obs.')
                return self._handle_notes_input('')

            # Esperando endereço → "Sim" ambíguo, pedir endereço de novo
            if session_manager.is_waiting_for_address():
                return pedido_de_localizacao()

            session = session_manager.get_or_create_session()
            if session:
                from apps.automation.models import CustomerSession
                if session.status == CustomerSession.SessionStatus.PAYMENT_PENDING:
                    from .payment import PaymentStatusHandler
                    return PaymentStatusHandler(
                        self.account, self.conversation, self.company_profile
                    ).handle(intent_data)

                if session.status in (
                    CustomerSession.SessionStatus.CART_CREATED,
                    CustomerSession.SessionStatus.CHECKOUT,
                ):
                    # "Sim" com carrinho aberto significa CONTINUAR — mandar o
                    # catálogo é a ação. Devolver a pergunta "quer continuar ou
                    # ver o cardápio?" era exatamente o botão que o cliente
                    # tinha acabado de apertar: o loop de 09/ago.
                    from .catalog import MenuRequestHandler
                    return MenuRequestHandler(
                        self.account, self.conversation, self.company_profile
                    ).handle(intent_data)
        except Exception as exc:
            logger.warning('[AffirmativeHandler] Erro ao verificar sessão: %s', exc)

        # Nenhum estado fixo explica o "sim": quem perguntou foi a IA ("Quer que
        # eu adicione no seu pedido?"), e só ela tem o histórico para saber a
        # que o cliente disse sim. 05/10: "Isso" virou "O que você gostaria de
        # fazer?" e o cliente desistiu para o atendente.
        if intent_data.get('llm_available'):
            logger.info('[AffirmativeHandler] Sim sem contexto fixo — devolvendo para a IA')
            return HandlerResult.needs_llm()

        # Sem contexto claro — só as duas saídas reais: catálogo ou humano
        return HandlerResult.buttons(
            body="Combinado! Qual seria o pedido? ☺️",
            buttons=[{'id': 'view_menu', 'title': '📋 Cardápio'}],
        )


class UnknownHandler(IntentHandler):
    """Handler para intenções desconhecidas."""

    def handle(self, intent_data: Dict[str, Any]) -> HandlerResult:
        logger.info(f"Unknown intent detected")
        original_message = intent_data.get('original_message', '').strip()
        message = original_message.lower()

        # Mensagem de localização compartilhada via WhatsApp (tem prioridade)
        location_data = intent_data.get('location')
        if location_data and location_data.get('lat') and location_data.get('lng'):
            try:
                session_manager = self._get_session_manager()
                logger.info(
                    "[UnknownHandler] Localização recebida: lat=%s lng=%s",
                    location_data['lat'], location_data['lng'],
                )
                session_manager.set_waiting_for_address(True)
                return self._handle_location_input(
                    lat=float(location_data['lat']),
                    lng=float(location_data['lng']),
                    address_hint=location_data.get('address') or location_data.get('name') or '',
                )
            except Exception as exc:
                logger.warning("[UnknownHandler] Erro ao processar localização: %s", exc)

        # Verifica estado de checkout pendente (endereço ou observações)
        try:
            session_manager = self._get_session_manager()
            if session_manager.is_waiting_for_address() and len(original_message) >= 5:
                if intent_data.get('llm_available'):
                    logger.info("[UnknownHandler] Delegando address-waiting ao LLM: %s", original_message[:60])
                    return HandlerResult.needs_llm()
                logger.info("[UnknownHandler] Interceptando como endereço de entrega: %s", original_message[:60])
                return self._handle_address_input(original_message)
            if session_manager.is_waiting_for_notes():
                logger.info("[UnknownHandler] Interceptando como observação do pedido: %s", original_message[:60])
                return self._handle_notes_input(original_message)
        except Exception as exc:
            logger.warning("[UnknownHandler] Erro ao verificar estado da sessão: %s", exc)

        # Quantidade depois de o bot apresentar um produto: "2", "2 unidades",
        # "quero duas". 28/09: "2 unidades" caía em "Como posso te ajudar?".
        qty = self._quantidade_digitada(message)
        if qty:
            result = self._try_pending_product_order(qty)
            if result:
                return result

        if intent_data.get('llm_available'):
            logger.info("[UnknownHandler] Mensagem desconhecida delegada ao LLM")
            return HandlerResult.needs_llm()

        # Sem "não consegui identificar": 1ª vez oferece atalhos úteis; se o
        # cliente seguir mandando coisas que não entendemos dentro do cooldown,
        # o bot fica QUIETO (provavelmente é conversa pra atendente, não spam).
        try:
            if not self._get_session_manager().should_send_unknown_helper():
                logger.info("[UnknownHandler] Unknown repetido dentro do cooldown — silêncio")
                return HandlerResult.silent()
        except Exception as exc:
            logger.warning("[UnknownHandler] Erro no cooldown de unknown: %s", exc)
        logger.info("[UnknownHandler] Mensagem não reconhecida — enviando atalhos")
        # Sem menu de botões (11/12): o dono pergunta direto. Botão, só o do cardápio.
        return HandlerResult.buttons(
            body="Oii! Me conta o que você precisa ☺️",
            buttons=[{'id': 'view_menu', 'title': '📋 Cardápio'}],
        )

    _POR_EXTENSO = {
        'um': 1, 'uma': 1, 'dois': 2, 'duas': 2, 'tres': 3, 'três': 3, 'quatro': 4,
        'cinco': 5, 'seis': 6, 'sete': 7, 'oito': 8, 'nove': 9, 'dez': 10,
    }

    @classmethod
    def _quantidade_digitada(cls, mensagem: str) -> int:
        """1–20 quando a frase curta é só uma quantidade; 0 caso contrário."""
        import re
        m = re.fullmatch(
            r'\s*(?:quero|vou querer|manda|pode ser|sao|são)?\s*'
            r'(\d{1,2}|um|uma|dois|duas|tr[eê]s|quatro|cinco|seis|sete|oito|nove|dez)'
            r'\s*(?:unidades?|un|x|porç(?:ões|ao|ão)|pratos?|saladas?)?\s*[.!]?\s*',
            (mensagem or '').lower(),
        )
        if not m:
            return 0
        bruto = m.group(1)
        qtd = int(bruto) if bruto.isdigit() else cls._POR_EXTENSO.get(bruto, 0)
        return qtd if 1 <= qtd <= 20 else 0

    def _try_pending_product_order(self, qty: int) -> Optional[HandlerResult]:
        try:
            session_manager = self._get_session_manager()
            session = session_manager.get_or_create_session()
            context_data = session.context or {}
            product_id = context_data.get('pending_product_id')
            if not product_id:
                return None
            # Oferta velha não captura número de outra conversa: o "2" da tarde
            # não é a quantidade do prato oferecido de manhã.
            from datetime import timedelta
            from django.utils import timezone
            from django.utils.dateparse import parse_datetime
            quando = parse_datetime(context_data.get('pending_product_at') or '')
            if quando is None or timezone.now() - quando > timedelta(minutes=30):
                session.update_context('pending_product_id', None)
                return None
            from apps.stores.models import StoreProduct
            product = StoreProduct.objects.get(id=product_id, is_active=True)
            session.update_context('pending_product_id', None)
            session.update_context('pending_product_name', None)
            session.update_context('pending_product_price', None)
            # Lazy import to avoid circular dependency: fallback.py → interactive.py
            from .interactive import InteractiveReplyHandler
            return InteractiveReplyHandler(
                self.account, self.conversation, self.company_profile
            )._create_order_for_product(product, qty)
        except Exception as exc:
            logger.warning('[UnknownHandler] pending product order failed: %s', exc)
            return None
