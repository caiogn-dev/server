import logging
from datetime import timedelta
from typing import Any, Dict, List

from django.core.cache import cache
from django.utils import timezone

from apps.stores.models import StoreProduct

from .base import HandlerResult, IntentHandler, nome_e_preco_do_item, pedido_de_localizacao
from .catalog import MenuRequestHandler
from .fallback import HumanHandoffHandler
from .order import CancelOrderHandler, TrackOrderHandler
from .pedido_digitado import CONFIRMAR, CORRIGIR, PREFIXO_ESCOLHA, PedidoDigitadoHandler
from .payment import CopyPixHandler

from apps.whatsapp.formatacao import moeda
from apps.whatsapp.pedir_localizacao import PEDIR_LOCALIZACAO

logger = logging.getLogger(__name__)


class InteractiveReplyHandler(IntentHandler):
    """
    Handles interactive replies from WhatsApp (button clicks / list selections).

    ID routing conventions:
      product_<uuid>          — user selected a product from a list menu
      add_<uuid>_<qty>        — user clicked an "add N units" button
      view_menu | view_catalog | order_catalog
                              — show the product catalog list
      start_order | order_quick
                              — start/fast order flow
      track_<order_id>        — track an existing order
      contact_support         — handoff to human agent
    """

    def handle(self, intent_data: Dict[str, Any]) -> HandlerResult:
        reply_id = intent_data.get('reply_id', '')
        reply_title = intent_data.get('reply_title', '')
        logger.info('[InteractiveReplyHandler] reply_id=%s', reply_id)

        if reply_id.startswith('product_'):
            return self._handle_product_selection(reply_id, reply_title)

        # "Qual destes?" e "Entendi: … Certo?" do pedido digitado.
        if reply_id.startswith(PREFIXO_ESCOLHA) or reply_id in (CONFIRMAR, CORRIGIR):
            pedido = PedidoDigitadoHandler(self.account, self.conversation, self.company_profile)
            if reply_id == CONFIRMAR:
                return pedido.confirmar()
            if reply_id == CORRIGIR:
                return pedido.corrigir()
            return pedido.escolher(reply_id[len(PREFIXO_ESCOLHA):])

        # 'add_more_items' antes do prefixo 'add_' — senão cai no parser de
        # add_{produto}_{qty} e vira "Erro ao processar pedido".
        if reply_id in ('view_menu', 'view_catalog', 'order_catalog', 'add_more_items'):
            return MenuRequestHandler(self.account, self.conversation, self.company_profile).handle(intent_data)

        if reply_id.startswith('add_'):
            return self._handle_add_to_cart(reply_id)

        # Fluxo enxuto (29/jul): pedido é SEMPRE pelo catálogo — clique em
        # "fazer pedido"/"pedido rápido" abre o catálogo direto, sem o passo
        # "Como prefere começar?" (que virava loop).
        if reply_id in ('start_order', 'order_quick'):
            return MenuRequestHandler(self.account, self.conversation, self.company_profile).handle(intent_data)

        # Botão antigo "Preciso de Ajuda" ainda vivo em conversas abertas
        if reply_id == 'order_help':
            return HumanHandoffHandler(self.account, self.conversation, self.company_profile).handle(intent_data)

        if reply_id in ('order_delivery', 'order_pickup'):
            return self._handle_delivery_choice(reply_id)

        if reply_id == 'view_cart':
            return self._handle_view_cart()

        if reply_id == 'edit_cart':
            return self._handle_edit_cart()

        if reply_id.startswith('remove_'):
            return self._handle_remove_item(reply_id[len('remove_'):])

        if reply_id == 'clear_cart':
            return self._handle_clear_cart()

        if reply_id == 'use_saved_address':
            return self._handle_use_saved_address()

        if reply_id == 'new_address':
            return self._handle_new_address()

        if reply_id == 'endereco_confirmado':
            return self._handle_endereco_confirmado()

        if reply_id == 'change_details':
            return self._handle_change_details()

        if reply_id.startswith('sched_'):
            return self._handle_schedule_slot(reply_id[len('sched_'):])

        if reply_id in ('pay_pix', 'pay_card', 'pay_pickup'):
            return self._handle_payment_choice(reply_id)

        if reply_id.startswith('pix_copy'):
            return CopyPixHandler(self.account, self.conversation, self.company_profile).handle(intent_data)

        if reply_id == 'send_comprovante':
            return HandlerResult.text(
                "📤 Para enviar o comprovante, tire uma foto ou screenshot do pagamento "
                "e envie aqui na conversa.\n\n"
                "Vamos verificar e confirmar seu pedido! ✅"
            )

        if reply_id == 'continue_checkout':
            # "Continuar pedido" retoma o PEDIDO. Antes ia para o
            # PaymentStatusHandler, que responde "não encontrei pagamentos
            # pendentes — quer fazer um pedido novo?"; o "Sim" do cliente
            # voltava para os mesmos dois botões. Loop fechado, 4 minutos
            # perdidos em 09/ago. Pagamento só entra se houver um pendente.
            try:
                from apps.automation.models import CustomerSession
                sessao = self._get_session_manager().get_or_create_session()
                if sessao and sessao.status == CustomerSession.SessionStatus.PAYMENT_PENDING:
                    from .payment import PaymentStatusHandler
                    return PaymentStatusHandler(
                        self.account, self.conversation, self.company_profile
                    ).handle(intent_data)
            except Exception as exc:
                logger.warning('[InteractiveReply] Falha ao ler sessão em continue_checkout: %s', exc)
            return MenuRequestHandler(self.account, self.conversation, self.company_profile).handle(intent_data)

        if reply_id == 'cancel_order':
            return CancelOrderHandler(self.account, self.conversation, self.company_profile).handle(intent_data)

        if reply_id.startswith('track_'):
            return TrackOrderHandler(self.account, self.conversation, self.company_profile).handle(intent_data)

        # Botões de avaliação pós-entrega (request_feedback envia
        # rating_{5|3|1}_{order_id}). Antes NINGUÉM tratava — o voto sumia.
        if reply_id.startswith('rating_'):
            return self._handle_feedback_rating(reply_id)

        if reply_id.startswith('review_done_'):
            return self._handle_google_review_done(reply_id)

        if reply_id.startswith('refer_friend_'):
            return self._handle_refer_friend(reply_id)

        if reply_id == 'show_options':
            return HandlerResult.list_message(
                body="O que você gostaria de fazer? 😊",
                button="Ver Opções",
                sections=[{
                    'title': 'Escolha uma opção',
                    'rows': [
                        {'id': 'view_menu',       'title': '📋 Ver Cardápio',        'description': 'Veja nossos pratos e preços'},
                    ],
                }],
            )

        if reply_id == 'montar_salada':
            # Multi-tenant: link dinâmico do profile, sem hardcode de loja/cupom.
            menu_url = self.company_profile.get_menu_url() if self.company_profile else ''
            link = f"\n\n👉 {menu_url}" if menu_url else ""
            return HandlerResult.text(
                "🛒 *Monte seu pedido do seu jeito pelo nosso site!*\n\n"
                "Acesse o cardápio e escolha cada detalhe:"
                f"{link}\n\n"
                "Por lá você também faz o pedido completo, acompanha o status e paga com PIX ou cartão. 😊"
            )

        if reply_id.startswith('qty_'):
            return self._handle_quantity_picker(reply_id)

        if reply_id.startswith('setqty_'):
            return self._handle_set_quantity(reply_id)

        if reply_id == 'checkout_now':
            return self._handle_checkout_now()

        if reply_id == 'contact_support':
            return HumanHandoffHandler(self.account, self.conversation, self.company_profile).handle(intent_data)

        if reply_id == 'repeat_order':
            return self._handle_repeat_order()

        if reply_id.startswith('upsell_'):
            return self._handle_generic_upsell(reply_id[len('upsell_'):])

        # Compat: ids antigos de upsell (bebida/molho) em conversas em andamento
        if reply_id.startswith('drink_'):
            return self._handle_generic_upsell(reply_id[len('drink_'):])

        if reply_id.startswith('sauce_'):
            return self._handle_generic_upsell(reply_id[len('sauce_'):])

        if reply_id in ('skip_upsell', 'skip_sauce'):
            return self._handle_skip_upsell()

        logger.warning('[InteractiveReplyHandler] Unhandled reply_id=%s', reply_id)
        return HandlerResult.buttons(
            body="Oii! Me conta o que você precisa ☺️",
            buttons=[{'id': 'view_menu', 'title': '📋 Cardápio'}],
        )

    _EXEMPLO_DE_ENDERECO = "\n_Ex.: Quadra 304 Sul, Alameda 2, Lote 5_"
    _ASK_ADDRESS_TEXT = PEDIR_LOCALIZACAO + _EXEMPLO_DE_ENDERECO

    def _ask_address(self, session_manager) -> HandlerResult:
        try:
            session_manager.save_pending_delivery_method('delivery')
            session_manager.set_waiting_for_address(True)
        except Exception as exc:
            logger.warning('[InteractiveReplyHandler] Erro ao salvar estado de endereço: %s', exc)
        return pedido_de_localizacao(sufixo=self._EXEMPLO_DE_ENDERECO)

    def _handle_feedback_rating(self, reply_id: str) -> HandlerResult:
        """Grava a nota dos botões de avaliação (rating_{n}_{order_id}).

        Guarda de tenant/identidade: o pedido tem que ser da loja desta conta
        E do telefone desta conversa — id chutado não avalia pedido alheio.
        """
        from apps.core.utils import phone_variants
        from apps.stores.models import StoreOrder, StoreReview

        try:
            _, rating_raw, order_id = reply_id.split('_', 2)
            rating = max(1, min(5, int(rating_raw)))
        except (ValueError, IndexError):
            return HandlerResult.text('Não consegui registrar sua avaliação. 😕')

        order = StoreOrder.objects.filter(id=order_id).select_related('store').first()
        # phone_variants e não igualdade normalizada: o wa_id do WhatsApp vem
        # sem o nono dígito e o pedido do site grava com ele. A guarda rejeitava
        # o próprio dono do pedido (06/ago: Leani e Marilene não conseguiram
        # avaliar; a resposta seria "Não encontrei esse pedido para avaliar").
        conv_phones = set(phone_variants(self.conversation.phone_number or ''))
        order_phones = set(phone_variants(order.customer_phone or '')) if order else set()
        if not order or not conv_phones or not (conv_phones & order_phones):
            return HandlerResult.text('Não encontrei esse pedido para avaliar. 😕')
        if self.company_profile and self.company_profile.store_id and order.store_id != self.company_profile.store_id:
            return HandlerResult.text('Não encontrei esse pedido para avaliar. 😕')

        StoreReview.objects.update_or_create(
            order=order,
            defaults={
                'store': order.store,
                'rating': rating,
                'customer_name': order.customer_name or '',
            },
        )

        google_url = (order.store.metadata or {}).get('google_review_url', '').strip()
        if rating >= 4:
            from apps.stores.services.links_da_vitrine import link_da_vitrine
            estrelas = '⭐' * rating

            # DOIS botões, não um `if/return` que escolhe um.
            #
            # Antes o 5★ com link do Google retornava ANTES de chegar aqui, e o
            # botão de indicar ficava atrás desse return. Como a Cê Saladas tem
            # google_review_url preenchido e das 42 avaliações 41 são 5★ e
            # NENHUMA é 4★, o convite para indicar nunca foi exibido uma única
            # vez — INDICA-: 0 criados desde que o código existe.
            #
            # E é o inverso do que interessa: quem dá 5★ é justamente quem
            # indica. Estava escondido de quem mais converteria.
            botoes = [{'id': f'refer_friend_{order.id}', 'title': '🎁 Indicar um amigo'}]
            # 4 OU 5: quem saiu satisfeito vai para o Google. A régua é a
            # intenção ("gostou"), não o número — antes só o 5★ recebia o
            # convite, e o 4★ caía num agradecimento sem destino. Decisão do
            # dono em 21/09: 3 ou menos é que vem para o formulário da casa,
            # onde existe o que explicar.
            if google_url:
                corpo = (
                    f'Que bom que você amou! {estrelas}\n\n'
                    f'Avalia a gente no Google também? Leva 30 segundos:\n{google_url}\n\n'
                    'Depois toca no botão e ganha desconto no próximo pedido. 🎁'
                )
                botoes.insert(0, {'id': f'review_done_{order.id}', 'title': '✅ Avaliei no Google'})
            else:
                corpo = (
                    f'Obrigado pela avaliação! {estrelas}\n\n'
                    'Se quiser, avalie também cada prato: '
                    f'{link_da_vitrine(order.store, f"orders/{order.access_token}")}'
                )
            return HandlerResult.buttons(body=corpo, buttons=botoes)
        # Nota baixa vai para a avaliação PRÓPRIA, não para o Google: pedir
        # nota pública a quem acabou de reclamar é pedir uma nota ruim no
        # Google. E sem cupom — cupom antes de o cliente dizer o que houve soa
        # como compra de silêncio, e o que interessa é o motivo.
        #
        # Antes esta resposta não tinha link nenhum: "responda aqui se quiser
        # contar" transformava a insatisfação numa estrela solta na média, e o
        # dono ficava sabendo que alguém não gostou sem saber de quê.
        # Link canônico, não o domínio próprio da loja: em 21/09 o convite
        # apontava para `cesaladas.com.br/orders/<token>` e respondia 404 —
        # todo convite mandado levava ao vazio. Ver `links_da_vitrine`.
        from apps.stores.services.links_da_vitrine import link_da_vitrine

        return HandlerResult.text(
            'Sentimos muito que a experiência não tenha sido boa. 😔\n\n'
            # Nomear os três diz que a resposta cabe em três toques — bem mais
            # provável que um "conte o que aconteceu" em aberto.
            'Conta pra gente o que deu errado: a comida, a entrega ou o '
            f'atendimento?\n{link_da_vitrine(order.store, f"orders/{order.access_token}")}\n\n'
            'Leva menos de um minuto e é o que nos ajuda a melhorar.'
        )

    def _handle_refer_friend(self, reply_id: str) -> HandlerResult:
        """Botão '🎁 Indicar um amigo' → o código FIXO da loja + texto pronto.

        Antes gerava um INDICA-XXXX por pessoa. Foram 0 criados desde que
        existe: o botão fica atrás de um `return` para nota 5 com link do
        Google, e das 42 avaliações da Cê Saladas 41 são 5 estrelas e nenhuma
        é 4 — o caminho nunca foi alcançado. E mesmo se tivesse rodado, o
        irmão dele já provou o problema: 13 AVALIA5-XXXXXX criados, 0 usados.
        Ninguém digita hash no carrinho.

        Quem indica não ganha mais cupom pessoal — ganha CASHBACK quando o
        amigo compra. O código pode ser o mesmo para todos porque não precisa
        mais carregar identidade.
        """
        from apps.core.utils import phone_variants
        from apps.stores.models import StoreOrder
        from apps.stores.services.cupons_fixos import CuponsFixos
        from apps.stores.services.indicacao import link_de_indicacao

        order_id = reply_id[len('refer_friend_'):]
        order = StoreOrder.objects.filter(id=order_id).select_related('store').first()
        # phone_variants e não igualdade normalizada: o wa_id do WhatsApp vem
        # sem o nono dígito e o pedido do site grava com ele.
        conv_phones = set(phone_variants(self.conversation.phone_number or ''))
        order_phones = set(phone_variants(order.customer_phone or '')) if order else set()
        if not order or not conv_phones or not (conv_phones & order_phones):
            return HandlerResult.text('Não encontrei esse pedido. 😕')

        cupom = CuponsFixos.de_indicacao(order.store)
        link = link_de_indicacao(order.store, order.customer_phone)
        return HandlerResult.text(
            'Show! É só encaminhar a mensagem abaixo para os amigos 🎁\n\n'
            f'—\n{int(cupom.discount_value)}% de desconto no primeiro pedido na '
            f'{order.store.name}! Usa o cupom *{cupom.code}*:\n{link} 🥗\n—\n\n'
            'O link tem o seu número: é assim que a gente sabe que a indicação '
            'foi sua e te credita o cashback quando seu amigo comprar. 💛'
        )

    def _handle_google_review_done(self, reply_id: str) -> HandlerResult:
        """Botão '✅ Avaliei no Google' → cupom pessoal de 5% (1 uso, 30 dias).

        Idempotente: o código fica em order.metadata['google_review_coupon'];
        clique repetido reapresenta o mesmo cupom em vez de criar outro.
        """
        from apps.core.utils import phone_variants
        from apps.stores.models import StoreOrder
        from apps.stores.services.cupons_fixos import CuponsFixos

        order_id = reply_id[len('review_done_'):]
        order = StoreOrder.objects.filter(id=order_id).select_related('store').first()
        # phone_variants e não igualdade normalizada: o wa_id do WhatsApp vem
        # sem o nono dígito e o pedido do site grava com ele. A guarda rejeitava
        # o próprio dono do pedido (06/ago: Leani e Marilene não conseguiram
        # avaliar; a resposta seria "Não encontrei esse pedido para avaliar").
        conv_phones = set(phone_variants(self.conversation.phone_number or ''))
        order_phones = set(phone_variants(order.customer_phone or '')) if order else set()
        if not order or not conv_phones or not (conv_phones & order_phones):
            return HandlerResult.text('Não encontrei esse pedido. 😕')
        if self.company_profile and self.company_profile.store_id and order.store_id != self.company_profile.store_id:
            return HandlerResult.text('Não encontrei esse pedido. 😕')

        # Código FIXO da loja, não mais um AVALIA5-XXXXXX por pessoa: foram
        # 13 gerados e ZERO usados. O limite de 1 por cliente agora é do
        # próprio cupom (usage_limit_per_user), não do código ser único.
        cupom = CuponsFixos.de_feedback(order.store)
        order.metadata['google_review_coupon'] = cupom.code
        order.save(update_fields=['metadata'])

        return HandlerResult.text(
            'Obrigado por avaliar no Google! 💛\n\n'
            f'Aqui está seu cupom de *{int(cupom.discount_value)}% de desconto*: '
            f'*{cupom.code}*\n'
            'É só usar no próximo pedido. 🥗'
        )


    def _handle_delivery_choice(self, reply_id: str) -> HandlerResult:
        delivery_method = 'pickup' if reply_id == 'order_pickup' else 'delivery'
        try:
            session_manager = self._get_session_manager()
            items = session_manager.get_pending_order_items()
        except Exception as exc:
            logger.error('[InteractiveReplyHandler] Erro ao recuperar itens pendentes: %s', exc)
            items = []
        if not items:
            return HandlerResult.text(
                "❌ Não encontrei itens no seu pedido.\n\n"
                "Por favor, selecione os produtos novamente. Digite *cardápio* para ver as opções."
            )
        if delivery_method == 'delivery':
            # Cliente recorrente: endereço já validado nesta sessão → oferece reusar
            try:
                addr = session_manager.get_delivery_address_info()
            except Exception:
                addr = {}
            if addr.get('address') and addr.get('fee') is not None:
                try:
                    session_manager.save_pending_delivery_method('delivery')
                except Exception:
                    pass
                fee = float(addr['fee'] or 0)
                fee_fmt = moeda(fee) if fee > 0 else "Grátis 🎉"
                return HandlerResult.buttons(
                    body=(
                        f"📍 *Entregar no mesmo endereço?*\n\n"
                        f"{addr['address']}\n"
                        f"🛵 Taxa: {fee_fmt}"
                    ),
                    buttons=[
                        {'id': 'use_saved_address', 'title': '✅ Usar este'},
                        {'id': 'new_address', 'title': '✍️ Novo endereço'},
                    ],
                )
            return self._ask_address(session_manager)
        logger.info('[InteractiveReplyHandler] Pickup — mostrando resumo e pedindo observações')
        try:
            session_manager.save_pending_delivery_method('pickup')
        except Exception as exc:
            logger.warning('[InteractiveReplyHandler] Erro ao salvar pickup: %s', exc)
        return self._show_order_summary_and_ask_notes(delivery_method='pickup')

    def _handle_use_saved_address(self) -> HandlerResult:
        session_manager = self._get_session_manager()
        try:
            addr = session_manager.get_delivery_address_info()
        except Exception:
            addr = {}
        if not (addr.get('address') and addr.get('fee') is not None):
            return self._ask_address(session_manager)
        try:
            session_manager.set_waiting_for_address(False)
        except Exception:
            pass
        return self._show_order_summary_and_ask_notes(
            delivery_method='delivery',
            delivery_address=addr['address'],
            delivery_fee=float(addr['fee'] or 0),
            distance_km=addr.get('distance_km'),
            duration_minutes=addr.get('duration_minutes'),
        )

    def _handle_endereco_confirmado(self) -> HandlerResult:
        """"Ficou a 14 km — confirma?" → ✅: segue para o resumo com pagamento."""
        info = self._get_session_manager().get_delivery_address_info()
        if not info.get('address'):
            return self._handle_new_address()
        return self._show_order_summary_and_ask_notes(
            delivery_method='delivery',
            delivery_address=info['address'],
            delivery_fee=float(info.get('fee') or 0),
            distance_km=info.get('distance_km'),
            duration_minutes=info.get('duration_minutes'),
        )

    def _handle_new_address(self) -> HandlerResult:
        return self._ask_address(self._get_session_manager())

    def _handle_view_cart(self) -> HandlerResult:
        try:
            items = self._get_session_manager().get_pending_order_items() or []
        except Exception:
            items = []
        if not items:
            return HandlerResult.buttons(
                body="🛒 Seu carrinho está vazio.\n\nQue tal dar uma olhada no cardápio? 😊",
                buttons=[{'id': 'view_menu', 'title': '📋 Ver Cardápio'}],
            )
        return self._cart_summary_result(items)

    def _handle_edit_cart(self) -> HandlerResult:
        try:
            items = self._get_session_manager().get_pending_order_items() or []
        except Exception:
            items = []
        if not items:
            return self._handle_view_cart()
        products = {
            str(p.id): p
            for p in StoreProduct.objects.filter(id__in=[i['product_id'] for i in items])
        }
        qty_rows, remove_rows = [], []
        for it in items[:4]:  # lista do WhatsApp: máx 10 linhas no total
            p = products.get(str(it['product_id']))
            if not p:
                continue
            qty = int(it.get('quantity', 1))
            qty_rows.append({
                'id': f'qty_{p.id}', 'title': f'✏️ {p.name}'[:24],
                'description': f'Alterar quantidade (hoje: {qty})',
            })
            remove_rows.append({
                'id': f'remove_{p.id}', 'title': f'❌ {p.name}'[:24],
                'description': 'Remover do carrinho',
            })
        sections = [
            {'title': 'Alterar quantidade', 'rows': qty_rows},
            {'title': 'Remover', 'rows': remove_rows + [
                {'id': 'clear_cart', 'title': '🗑️ Esvaziar carrinho',
                 'description': 'Remove todos os itens'},
            ]},
        ]
        return HandlerResult.list_message(
            body="✏️ *O que você quer ajustar no carrinho?*",
            button="Editar carrinho",
            sections=sections,
        )

    def _handle_remove_item(self, product_id: str) -> HandlerResult:
        try:
            session_manager = self._get_session_manager()
            items = session_manager.get_pending_order_items() or []
        except Exception:
            return HandlerResult.text("Erro ao acessar o carrinho. Tente novamente.")
        items = [i for i in items if str(i.get('product_id')) != str(product_id)]
        try:
            session_manager.save_pending_order_items(items)
        except Exception as exc:
            logger.warning('[InteractiveReplyHandler] Erro ao salvar remoção: %s', exc)
        if not items:
            return HandlerResult.buttons(
                body="🗑️ Item removido — seu carrinho ficou vazio.\n\nQuer recomeçar?",
                buttons=[{'id': 'view_menu', 'title': '📋 Ver Cardápio'}],
            )
        return self._cart_summary_result(items)

    def _handle_clear_cart(self) -> HandlerResult:
        try:
            session_manager = self._get_session_manager()
            session_manager.save_pending_order_items([])
            session_manager.clear_pending_order_items()
        except Exception as exc:
            logger.warning('[InteractiveReplyHandler] Erro ao esvaziar carrinho: %s', exc)
        self._reset_upsell_progress()
        return HandlerResult.buttons(
            body="🗑️ *Carrinho esvaziado!*\n\nQuando quiser, é só escolher de novo. 😊",
            buttons=[{'id': 'view_menu', 'title': '📋 Ver Cardápio'}],
        )

    # ── Agendamento (loja fechada aceita pedido AGENDADO, nunca bloqueia) ────

    def _store_is_open(self) -> bool:
        try:
            return bool(self.store.is_open()) if self.store else True
        except Exception:
            return True

    def _next_open_slots(self, max_slots: int = 8) -> List[Dict[str, str]]:
        """Próximos horários pela agenda da loja — a mesma da vitrine.

        Antes andava de hora em hora sozinho; agora vem de `agendamento`, que
        respeita turnos, pausa programada, intervalo e antecedência do dono.
        """
        from datetime import date as _date
        from django.utils import timezone as _tz
        from apps.stores.services.agendamento import agenda
        if not self.store or not getattr(self.store, 'operating_hours', None):
            return []
        hoje = _tz.localdate()
        day_labels = ['Seg', 'Ter', 'Qua', 'Qui', 'Sex', 'Sáb', 'Dom']
        slots = []
        for dia in agenda(self.store):
            day = _date.fromisoformat(dia['data'])
            for faixa in dia['faixas']:
                inicio = faixa.split('-')[0]
                offset = (day - hoje).days
                if offset == 0:
                    label = f"Hoje {inicio}"
                elif offset == 1:
                    label = f"Amanhã {inicio}"
                else:
                    label = f"{day_labels[day.weekday()]} {day.strftime('%d/%m')} {inicio}"
                slots.append({
                    'id': f"sched_{day.isoformat()}_{inicio}",
                    'title': label[:24],
                    'description': 'Agendar para este horário',
                })
                if len(slots) >= max_slots:
                    return slots
        return slots

    def _offer_scheduling(self, items: List[Dict]) -> HandlerResult:
        slots = self._next_open_slots()
        if not slots:
            # Sem horários configurados p/ agendar — segue o fluxo normal
            self._reset_upsell_progress()
            return self._show_next_upsell(items)
        store_name = getattr(self.store, 'name', 'A loja')
        # Regra do dono (18/09): loja fechada leva o link do cardápio — quem
        # prefere escolher pelo site agenda por lá.
        from apps.agents.services.contexto_da_loja import link_do_cardapio
        return HandlerResult.list_message(
            body=(
                f"😴 *{store_name} está fechada agora* — mas seu pedido não se perde!\n\n"
                f"🛒 Faça seu pedido agendado pelo cardápio: {link_do_cardapio(self.store)}\n\n"
                f"📅 Ou *escolha aqui quando quer receber* e deixamos tudo agendado:"
            ),
            button="📅 Agendar pedido",
            sections=[{'title': 'Próximos horários', 'rows': slots}],
        )

    def _handle_schedule_slot(self, slot: str) -> HandlerResult:
        try:
            date_str, time_str = slot.rsplit('_', 1)
            from datetime import date as _date
            _date.fromisoformat(date_str)  # valida formato
        except (ValueError, TypeError):
            return HandlerResult.text("❌ Horário inválido. Tente novamente.")
        try:
            session_manager = self._get_session_manager()
            session_manager.save_scheduling(date_str, time_str)
            items = session_manager.get_pending_order_items() or []
        except Exception as exc:
            logger.error('[InteractiveReplyHandler] Erro ao salvar agendamento: %s', exc)
            return HandlerResult.text("❌ Erro ao agendar. Tente novamente.")
        if not items:
            return HandlerResult.text(
                "📅 Agendado! Agora escolha os itens — digite *cardápio* para ver as opções."
            )
        from datetime import date as _date
        d = _date.fromisoformat(date_str)
        confirm = f"📅 *Agendado para {d.strftime('%d/%m')} às {time_str}!*"
        self._reset_upsell_progress()
        return self._show_next_upsell(items, confirm=confirm)

    def _handle_payment_choice(self, reply_id: str) -> HandlerResult:
        payment_map = {'pay_pix': 'pix', 'pay_card': 'card', 'pay_pickup': 'cash'}
        payment_method = payment_map.get(reply_id, 'pix')
        try:
            session_manager = self._get_session_manager()
            session = session_manager.get_or_create_session()
            lock_key = f"whatsapp:checkout:{getattr(session, 'id', self.conversation.id)}"
            if not cache.add(lock_key, '1', timeout=240):
                return HandlerResult.text(
                    "Estou finalizando seu pedido e gerando o pagamento. "
                    "Pode levar alguns instantes, já te envio aqui."
                )
            items = session_manager.get_pending_order_items()
            delivery_method = session_manager.get_pending_delivery_method()
            addr_info = session_manager.get_delivery_address_info()
            customer_notes = session_manager.get_customer_notes()
        except Exception as exc:
            logger.error('[InteractiveReplyHandler] Erro ao recuperar dados pendentes: %s', exc)
            lock_key = None
            session_manager = None
            items = []
            delivery_method = 'delivery'
            addr_info = {}
            customer_notes = ''
        try:
            session_data = session_manager.get_session_data() if session_manager else {}
        except Exception:
            session_data = {}

        # Idempotência ESCOPADA ao checkout atual: só reenvia o PIX existente se
        # for reclique de pay_pix SEM itens novos no carrinho. Com itens novos é
        # um pedido NOVO — reenviar o código antigo cobraria o valor errado.
        if (
            reply_id == 'pay_pix'
            and session_data.get('pix_code')
            and not items
            and session_data.get('status') == 'payment_pending'
        ):
            if lock_key:
                cache.delete(lock_key)
            logger.info('[InteractiveReplyHandler] Reclique de PIX no mesmo checkout — reenviando código')
            return HandlerResult.text(session_data['pix_code'])

        if not items:
            if lock_key:
                cache.delete(lock_key)
            # O carrinho já virou pedido: quem toca em PIX depois do link de
            # cartão quer pagar ESSE pedido por PIX (Lívia e Ray, 06/10).
            if reply_id == 'pay_pix':
                pedido = self._pedido_esperando_pagamento()
                if pedido is not None:
                    return self._cobrar_por_pix(pedido)
            # Só pedido de AGORA: sem janela, o pedido entregue de 8 dias atrás
            # virou "seu pedido já está pago" (Juliana, 09/10).
            recente = self._pedido_recente_do_cliente()
            if (
                recente is not None
                and recente.payment_status == 'paid'
                and recente.created_at >= timezone.now() - timedelta(hours=6)
            ):
                return HandlerResult.text(
                    f"Seu pedido *#{recente.order_number}* já está pago ✅ — "
                    "não precisa pagar de novo. 🙏"
                )
            return HandlerResult.text(
                "❌ Não encontrei itens no seu pedido.\n\n"
                "Por favor, selecione os produtos novamente. Digite *cardápio* para ver as opções."
            )
        # Loja fechada sem agendamento: oferece agendar antes de cobrar
        if not self._store_is_open():
            try:
                has_schedule = bool(session_manager and session_manager.get_scheduling()['date'])
            except Exception:
                has_schedule = True
            if not has_schedule:
                if lock_key:
                    cache.delete(lock_key)
                return self._offer_scheduling(items)
        logger.info(
            '[InteractiveReplyHandler] Enfileirando finalização: delivery=%s payment=%s itens=%d',
            delivery_method, payment_method, len(items),
        )
        # Parte lenta (criar pedido + Mercado Pago) roda em task — cliente
        # recebe ack na hora e o pagamento chega em seguida. O lock segura
        # recliques até o task terminar (ele libera no finally).
        try:
            from apps.whatsapp.tasks.checkout_tasks import finalize_whatsapp_order_task
            # Atraso curto: a tarefa leva <1 s e o resultado (ex.: item
            # esgotado) chegava ANTES do "Pedido recebido" deste ack.
            finalize_whatsapp_order_task.apply_async(
                kwargs=dict(
                    account_id=str(self.account.id),
                    conversation_id=str(self.conversation.id),
                    profile_id=str(self.company_profile.id) if self.company_profile else None,
                    payment_method=payment_method,
                    lock_key=lock_key,
                ),
                countdown=2,
            )
        except Exception:
            logger.exception('[InteractiveReplyHandler] Falha ao enfileirar — finalizando síncrono')
            try:
                result = self._finalize_order(
                    items,
                    delivery_method=delivery_method,
                    payment_method=payment_method,
                    delivery_address=addr_info.get('address', ''),
                    customer_notes=customer_notes,
                    delivery_fee_override=addr_info.get('fee'),
                    addr_info=addr_info,
                )
            except Exception:
                logger.exception('[InteractiveReplyHandler] _finalize_order falhou')
                result = HandlerResult.text("❌ Erro ao criar pedido. Por favor, tente novamente.")
            finally:
                if lock_key:
                    cache.delete(lock_key)
            return result

        ack_by_method = {
            'pix': "🧾 *Pedido recebido!*\n\n⏳ Estou gerando seu código PIX — chega aqui em instantes! 🙏",
            'card': "🧾 *Pedido recebido!*\n\n⏳ Gerando seu link de pagamento seguro do Mercado Pago...",
            'cash': "🧾 *Pedido recebido!*\n\n⏳ Registrando seu pedido...",
        }
        return HandlerResult.text(ack_by_method.get(payment_method, ack_by_method['pix']))

    def _handle_product_selection(self, reply_id: str, reply_title: str) -> HandlerResult:
        product_uuid = reply_id[len('product_'):]
        try:
            product = StoreProduct.objects.get(id=product_uuid, is_active=True)
        except StoreProduct.DoesNotExist:
            logger.warning('[InteractiveReplyHandler] product_id not found: %s', product_uuid)
            return HandlerResult.text(
                "Produto não encontrado. 😕\n\nQuer ver o cardápio completo? Digite *cardápio*."
            )
        except Exception as exc:
            logger.error('[InteractiveReplyHandler] Error fetching product %s: %s', product_uuid, exc)
            return HandlerResult.text("Erro ao buscar produto. Tente novamente.")
        return self._create_order_for_product(product, 1)

    def _handle_add_to_cart(self, reply_id: str) -> HandlerResult:
        if reply_id.startswith('add_combo_'):
            return self._handle_add_combo(reply_id)
        parts = reply_id.split('_')
        if len(parts) < 3:
            return HandlerResult.text("Erro ao processar pedido. Tente novamente.")
        try:
            quantity = int(parts[-1])
            product_id = '_'.join(parts[1:-1])
        except (ValueError, IndexError):
            return HandlerResult.text("Erro ao processar pedido. Tente novamente.")
        try:
            product = StoreProduct.objects.get(id=product_id, is_active=True)
        except StoreProduct.DoesNotExist:
            return HandlerResult.text("Produto não encontrado. 😕")
        except Exception as exc:
            logger.error('[InteractiveReplyHandler] Error fetching product %s: %s', product_id, exc)
            return HandlerResult.text("Erro ao buscar produto. Tente novamente.")
        return self._create_order_for_product(product, quantity)

    def _handle_add_combo(self, reply_id: str) -> HandlerResult:
        """Botão "🛒 Quero esse" de combo sem escolha: `add_combo_<uuid>_<qtd>`.

        Até 24/12 caía no parser de produto, que buscava o id "combo_<uuid>"
        em StoreProduct e respondia "Erro ao buscar produto" — o combo sem
        escolha não fechava pelo botão que o próprio robô oferecia.
        """
        from apps.stores.models import StoreCombo
        from apps.stores.services.selecao_de_combo import item_do_combo

        resto = reply_id[len('add_combo_'):]
        combo_id, _, qtd = resto.rpartition('_')
        try:
            quantidade = max(int(qtd), 1)
        except ValueError:
            combo_id, quantidade = resto, 1
        if not self.store:
            return HandlerResult.text("Loja não disponível no momento. 😔")
        try:
            combo = StoreCombo.objects.filter(id=combo_id, store=self.store, is_active=True).first()
        except Exception:  # noqa: BLE001 — id que não é UUID
            combo = None
        if combo is None:
            return HandlerResult.text("Esse combo não está disponível agora. 😕")
        item = item_do_combo(combo, quantidade)
        if item is None:
            return HandlerResult.text(f"O *{combo.name}* tem opções para escolher — me diz quais você quer. 😊")
        try:
            session_manager = self._get_session_manager()
            items = session_manager.get_pending_order_items() or []
            items.append(item)
            session_manager.save_pending_order_items(items)
        except Exception as exc:
            logger.warning('[InteractiveReplyHandler] combo não foi para o carrinho: %s', exc)
            return HandlerResult.text("Não consegui adicionar agora — me chama que eu resolvo.")
        return self._cart_summary_result(items, last_product=combo)

    def _create_order_for_product(self, product, quantity: int) -> HandlerResult:
        if not self.store:
            return HandlerResult.text("Loja não disponível no momento. 😔")
        # MULTI-PRODUTO: acumula nos itens pendentes (mesmo produto soma qty);
        # antes cada seleção descartava o carrinho anterior.
        try:
            session_manager = self._get_session_manager()
            items = session_manager.get_pending_order_items() or []
        except Exception as exc:
            logger.warning('[InteractiveReplyHandler] Erro ao ler itens pendentes: %s', exc)
            session_manager = None
            items = []
        for it in items:
            if str(it.get('product_id')) == str(product.id):
                it['quantity'] = int(it.get('quantity', 1)) + quantity
                break
        else:
            items.append({'product_id': str(product.id), 'quantity': quantity})
        if session_manager:
            try:
                session_manager.save_pending_order_items(items)
            except Exception as exc:
                logger.warning('[InteractiveReplyHandler] Erro ao salvar itens: %s', exc)
        return self._cart_summary_result(items, last_product=product)

    def _texto_do_carrinho(self, items) -> str:
        """As linhas do carrinho + subtotal, sem os botões.

        Separado do `_cart_summary_result` porque a montagem de combo precisa do
        MESMO texto e não do mesmo componente interativo. Duas versões do resumo
        divergiriam — e resumo divergente é o cliente conferindo um total que
        não é o que vai ser cobrado.
        """
        from apps.stores.models import StoreCombo

        ids_de_produto = [i['product_id'] for i in items if i.get('product_id')]
        ids_de_combo = [i['combo_id'] for i in items if i.get('combo_id')]

        products = {
            str(pr.id): pr for pr in StoreProduct.objects.filter(id__in=ids_de_produto)
        }
        combos = {
            str(c.id): c for c in StoreCombo.objects.filter(id__in=ids_de_combo)
        }

        lines, total = [], 0.0
        for it in items:
            qty = int(it.get('quantity', 1))

            # Linha de COMBO. Sem este ramo o combo entrava no carrinho e
            # sumia do resumo: o cliente via um total menor do que ia pagar.
            if it.get('combo_id'):
                combo = combos.get(str(it['combo_id']))
                if not combo:
                    continue
                total += qty * float(combo.price)
                lines.append(f"• {qty}x {combo.name} — {moeda(qty * float(combo.price))}")
                sabores = self._sabores_do_combo(it)
                if sabores:
                    lines.append(f"   _{sabores}_")
                continue

            pr = products.get(str(it.get('product_id')))
            if not pr:
                continue
            nome, preco = nome_e_preco_do_item(pr, it)
            total += qty * float(preco)
            lines.append(f"• {qty}x {nome} — {moeda(qty * float(preco))}")

        return (
            "🛒 *Seu pedido até agora:*\n"
            + "\n".join(lines)
            + f"\n\n💰 Subtotal: *{moeda(total)}*"
        )

    @staticmethod
    def _sabores_do_combo(item) -> str:
        """"2x Especial Filé de Frango, 3x Magnifico Camarão".

        O cliente acabou de escolher: não ver a escolha de volta é o momento em
        que ele desconfia que o bot não anotou.
        """
        ids = [
            i for lista in (item.get('group_selections') or {}).values() for i in lista
        ]
        if not ids:
            return ''
        nomes = {str(p.id): p.name for p in StoreProduct.objects.filter(id__in=ids)}
        contagem = {}
        for i in ids:
            nome = nomes.get(str(i))
            if nome:
                contagem[nome] = contagem.get(nome, 0) + 1
        return ', '.join(
            f'{n}x {nome}' if n > 1 else nome for nome, n in contagem.items()
        )

    def _cart_summary_result(self, items, last_product=None) -> HandlerResult:
        """Resumo parcial do pedido + ações: adicionar mais, quantidade, fechar."""
        header = f"✅ *{last_product.name}* adicionado!\n\n" if last_product else ""
        body = header + self._texto_do_carrinho(items)
        buttons = [
            {'id': 'add_more_items', 'title': '➕ Adicionar mais'},
            {'id': 'edit_cart', 'title': '✏️ Editar carrinho'},
            {'id': 'checkout_now', 'title': '✅ Fechar pedido'},
        ]
        return HandlerResult.buttons(body=body, buttons=buttons)

    def _handle_quantity_picker(self, reply_id: str) -> HandlerResult:
        product_id = reply_id[len('qty_'):]
        try:
            product = StoreProduct.objects.get(id=product_id, is_active=True)
        except Exception:
            return HandlerResult.text("Produto não encontrado. 😕")
        rows = [
            {'id': f'setqty_{product.id}_{n}', 'title': f'{n} unidade' + ('s' if n > 1 else ''),
             'description': moeda(n * float(product.preco_vigente()))}
            for n in range(1, 10)
        ]
        return HandlerResult.list_message(
            body=f"Quantas unidades de *{product.name}*?",
            button="Escolher quantidade",
            sections=[{'title': 'Quantidade', 'rows': rows}],
        )

    def _handle_set_quantity(self, reply_id: str) -> HandlerResult:
        parts = reply_id.split('_')
        try:
            quantity = max(1, int(parts[-1]))
            product_id = '_'.join(parts[1:-1])
            product = StoreProduct.objects.get(id=product_id, is_active=True)
        except Exception:
            return HandlerResult.text("Erro ao ajustar quantidade. Tente novamente.")
        try:
            session_manager = self._get_session_manager()
            items = session_manager.get_pending_order_items() or []
        except Exception:
            session_manager, items = None, []
        for it in items:
            if str(it.get('product_id')) == str(product.id):
                it['quantity'] = quantity
                break
        else:
            items.append({'product_id': str(product.id), 'quantity': quantity})
        if session_manager:
            try:
                session_manager.save_pending_order_items(items)
            except Exception as exc:
                logger.warning('[InteractiveReplyHandler] Erro ao salvar qty: %s', exc)
        return self._cart_summary_result(items, last_product=product)

    # Palavras-chave de categorias "complemento" que disparam upsell.
    # Dinâmico por loja: só oferece o que EXISTE no cardápio dela; o lojista
    # pode fixar as categorias via settings['bot_upsell_categories'].
    UPSELL_CATEGORY_KEYWORDS = [
        'bebida', 'molho', 'acompanhamento', 'sobremesa', 'adicional',
        'extra', 'complemento', 'porção', 'porcao',
    ]
    MAX_UPSELL_STAGES = 2

    def _handle_checkout_now(self) -> HandlerResult:
        try:
            session_manager = self._get_session_manager()
            items = session_manager.get_pending_order_items() or []
        except Exception:
            items = []
        if not items:
            return HandlerResult.text(
                "❌ Não encontrei itens no seu pedido.\n\nDigite *cardápio* para ver as opções."
            )
        # Loja fechada: aceita o pedido, mas AGENDADO (nunca bloqueia)
        if not self._store_is_open():
            try:
                if not session_manager.get_scheduling()['date']:
                    return self._offer_scheduling(items)
            except Exception:
                pass
        self._reset_upsell_progress()
        return self._show_next_upsell(items)

    def _get_upsell_stages(self, items: List[Dict]) -> List:
        """[(categoria, produtos)] das categorias-complemento DO CARDÁPIO DA LOJA.

        Pula categorias já representadas no carrinho. Nada de bebida/molho
        hardcoded: se a loja não tem categoria-complemento, não há upsell.
        """
        if not self.store:
            return []
        try:
            from apps.stores.models import StoreCategory
            configured = [
                str(c).lower()
                for c in ((getattr(self.company, 'settings', None) or {}).get('bot_upsell_categories') or [])
            ]
            categories = list(StoreCategory.objects.filter(store=self.store, is_active=True))

            def is_upsell_category(cat) -> bool:
                name = (cat.name or '').lower()
                if configured:
                    return any(c in name for c in configured)
                return any(k in name for k in self.UPSELL_CATEGORY_KEYWORDS)

            upsell_cats = [c for c in categories if is_upsell_category(c)]
            if not upsell_cats:
                return []
            cart_ids = [i['product_id'] for i in items]
            cart_cat_ids = {
                str(cid)
                for cid in StoreProduct.objects.filter(id__in=cart_ids).values_list('category_id', flat=True)
                if cid
            }
            stages = []
            for cat in upsell_cats:
                if str(cat.id) in cart_cat_ids:
                    continue
                products = list(
                    StoreProduct.objects.filter(
                        store=self.store, is_active=True, category=cat,
                    ).order_by('sort_order', 'name')[:2]
                )
                if products:
                    stages.append((cat, products))
            # Conversão > upsell: heurística faz UMA pergunta só; duas etapas
            # apenas quando o lojista configurou as categorias de propósito.
            max_stages = self.MAX_UPSELL_STAGES if configured else 1
            return stages[:max_stages]
        except Exception as exc:
            logger.warning('[InteractiveReplyHandler] Erro ao montar upsell: %s', exc)
            return []

    def _upsell_offered(self) -> set:
        try:
            session = self._get_session_manager().get_or_create_session()
            return set((session.cart_data or {}).get('upsell_offered') or [])
        except Exception:
            return set()

    def _mark_upsell_offered(self, category_id: str) -> None:
        try:
            session_manager = self._get_session_manager()
            session = session_manager.get_or_create_session()
            data = dict(session.cart_data or {})
            offered = list(data.get('upsell_offered') or [])
            if category_id not in offered:
                offered.append(category_id)
            data['upsell_offered'] = offered
            session.cart_data = data
            session.save(update_fields=['cart_data'])
        except Exception as exc:
            logger.warning('[InteractiveReplyHandler] Erro ao marcar upsell: %s', exc)

    def _reset_upsell_progress(self) -> None:
        try:
            session_manager = self._get_session_manager()
            session = session_manager.get_or_create_session()
            data = dict(session.cart_data or {})
            if data.pop('upsell_offered', None) is not None:
                session.cart_data = data
                session.save(update_fields=['cart_data'])
        except Exception as exc:
            logger.warning('[InteractiveReplyHandler] Erro ao resetar upsell: %s', exc)

    def _show_next_upsell(self, items: List[Dict], confirm: str = None) -> HandlerResult:
        """Mostra a próxima etapa de upsell pendente, ou segue para a entrega."""
        offered = self._upsell_offered()
        for cat, products in self._get_upsell_stages(items):
            if str(cat.id) in offered:
                continue
            self._mark_upsell_offered(str(cat.id))
            try:
                session_manager = self._get_session_manager()
                session_manager.save_pending_order_items(items)
            except Exception as exc:
                logger.warning('[InteractiveReplyHandler] Erro ao salvar itens antes do upsell: %s', exc)
            buttons = [{'id': f'upsell_{p.id}', 'title': p.name[:20]} for p in products]
            buttons.append({'id': 'skip_upsell', 'title': '✅ Não, obrigado'})
            result = HandlerResult.buttons(
                body=f"✨ *Que tal adicionar de {cat.name}?*\n\nCombina com o seu pedido 😊",
                buttons=buttons,
            )
            return self._prepend_body(result, confirm) if confirm else result
        result = self._ask_delivery_or_express(items)
        return self._prepend_body(result, confirm) if confirm else result

    def _ask_delivery_or_express(self, items: List[Dict]) -> HandlerResult:
        """Checkout expresso: endereço já validado na sessão → pagamento direto.

        Colapsa entrega + endereço + observações em UMA mensagem com botões
        PIX/Cartão/Alterar. Sem endereço salvo, segue o fluxo normal.
        """
        try:
            session_manager = self._get_session_manager()
            addr = session_manager.get_delivery_address_info()
        except Exception:
            return self._ask_delivery_method(items)
        delivery_ok = getattr(self.store, 'delivery_enabled', True) if self.store else True
        if not (delivery_ok and addr.get('address') and addr.get('fee') is not None):
            return self._ask_delivery_method(items)
        try:
            session_manager.save_pending_order_items(items)
            session_manager.save_pending_delivery_method('delivery')
            session_manager.set_waiting_for_address(False)
        except Exception as exc:
            logger.warning('[InteractiveReplyHandler] Erro no checkout expresso: %s', exc)
        return self._show_order_summary_and_ask_notes(
            delivery_method='delivery',
            delivery_address=addr['address'],
            delivery_fee=float(addr['fee'] or 0),
            distance_km=addr.get('distance_km'),
            duration_minutes=addr.get('duration_minutes'),
            include_change_button=True,
        )

    def _handle_change_details(self) -> HandlerResult:
        try:
            items = self._get_session_manager().get_pending_order_items() or []
        except Exception:
            items = []
        if not items:
            return HandlerResult.text(
                "❌ Não encontrei itens no seu pedido.\n\nDigite *cardápio* para ver as opções."
            )
        return self._ask_delivery_method(items)

    def _handle_generic_upsell(self, product_id: str) -> HandlerResult:
        """Adiciona o item de upsell escolhido e mostra a próxima etapa."""
        try:
            product = StoreProduct.objects.get(id=product_id, is_active=True)
        except StoreProduct.DoesNotExist:
            return self._handle_skip_upsell()
        except Exception as exc:
            logger.error('[InteractiveReplyHandler] Erro ao buscar upsell %s: %s', product_id, exc)
            return self._handle_skip_upsell()
        try:
            session_manager = self._get_session_manager()
            items = session_manager.get_pending_order_items() or []
            for it in items:
                if str(it.get('product_id')) == str(product.id):
                    it['quantity'] = int(it.get('quantity', 1)) + 1
                    break
            else:
                items.append({'product_id': str(product.id), 'quantity': 1})
            session_manager.save_pending_order_items(items)
        except Exception as exc:
            logger.error('[InteractiveReplyHandler] Erro ao adicionar upsell: %s', exc)
            items = [{'product_id': str(product.id), 'quantity': 1}]
        return self._show_next_upsell(items, confirm=f"✅ *{product.name}* adicionado ao seu pedido!")

    def _handle_skip_upsell(self) -> HandlerResult:
        """Pula a etapa atual e mostra a próxima (ou segue para entrega)."""
        try:
            session_manager = self._get_session_manager()
            items = session_manager.get_pending_order_items() or []
        except Exception as exc:
            logger.error('[InteractiveReplyHandler] Erro ao recuperar itens na sessão: %s', exc)
            items = []
        if not items:
            return HandlerResult.text(
                "❌ Não encontrei itens no carrinho.\n\nDigite *cardápio* para ver as opções."
            )
        return self._show_next_upsell(items)

    @staticmethod
    def _prepend_body(result: HandlerResult, text: str) -> HandlerResult:
        """Antepõe uma confirmação ao corpo da próxima mensagem do fluxo."""
        if result.interactive_data and result.interactive_data.get('body'):
            result.interactive_data['body'] = f"{text}\n\n{result.interactive_data['body']}"
        elif result.response_text and result.response_text not in (
            'BUTTONS_SENT', 'LIST_SENT', 'PRODUCT_LIST_SENT',
        ):
            result.response_text = f"{text}\n\n{result.response_text}"
        return result

    def _handle_repeat_order(self) -> HandlerResult:
        if not self.store:
            return HandlerResult.text("Loja não disponível no momento. 😔")
        try:
            from django.utils import timezone
            from datetime import timedelta
            from apps.stores.models import StoreOrder, StoreOrderItem, StoreProduct
            cutoff = timezone.now() - timedelta(days=7)
            phone = self.conversation.phone_number
            last_order = StoreOrder.objects.filter(
                store=self.store,
                customer_phone__endswith=phone[-8:],
                status__in=[
                    StoreOrder.OrderStatus.DELIVERED,
                    StoreOrder.OrderStatus.PICKED_UP,
                    StoreOrder.OrderStatus.CONFIRMED,
                    StoreOrder.OrderStatus.PAID,
                ],
                created_at__gte=cutoff,
            ).order_by('-created_at').first()
        except Exception as exc:
            logger.error('[InteractiveReplyHandler] Erro ao buscar pedido para repetir: %s', exc)
            last_order = None

        if not last_order:
            return HandlerResult.buttons(
                body="Não achei um pedido recente pra repetir 😔\n\nQual seria o pedido hoje?",
                buttons=[{'id': 'view_menu', 'title': '📋 Cardápio'}],
            )

        try:
            order_items = StoreOrderItem.objects.filter(order=last_order).select_related('product')
            items = []
            for oi in order_items:
                if oi.product and oi.product.is_active:
                    items.append({'product_id': str(oi.product.id), 'quantity': oi.quantity})
        except Exception as exc:
            logger.error('[InteractiveReplyHandler] Erro ao carregar itens do pedido: %s', exc)
            items = []

        if not items:
            return HandlerResult.buttons(
                body="😕 Os produtos do seu último pedido não estão mais disponíveis.\n\nQuer ver o cardápio?",
                buttons=[{'id': 'view_menu', 'title': '📋 Ver Cardápio'}],
            )

        try:
            session_manager = self._get_session_manager()
            session_manager.save_pending_order_items(items)
        except Exception as exc:
            logger.warning('[InteractiveReplyHandler] Erro ao salvar itens do repeat: %s', exc)

        self._reset_upsell_progress()
        return self._show_next_upsell(items, confirm="🔁 *Pedido repetido!*")
