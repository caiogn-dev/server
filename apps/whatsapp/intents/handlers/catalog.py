import logging
from typing import Any, Dict, Optional

from apps.stores.models import StoreProduct
from apps.stores.services.links_da_vitrine import link_da_vitrine

from apps.whatsapp.formatacao import moeda

from .base import HandlerResult, IntentHandler

logger = logging.getLogger(__name__)

_DRINK_KEYWORDS = ('bebida', 'drink', 'refresc', 'suco', 'refrigerante', 'beber')


def capa_do_catalogo(loja) -> Optional[str]:
    """SKU do item cuja foto vai na capa do catálogo do WhatsApp (dono, 23/12).

    Sem isso a Meta põe a foto do primeiro item do catálogo — na Cê, um combo.
    Fica em `Store.metadata['atendimento']['capa_do_catalogo']` (o "Content ID"
    do item no catálogo do WhatsApp).
    """
    sku = str(_atendimento_da_loja(loja).get('capa_do_catalogo') or '').strip()
    return sku or None


def cardapio_no_site(loja) -> bool:
    """Cardápio vai como foto + botão "Ver cardápio" para o site (dono, 23/12).

    `Store.metadata['atendimento']['cardapio'] = 'site'`. Sem isso, segue o
    catálogo do WhatsApp ("View catalog" fixo em inglês, capa da miniatura).
    """
    return _atendimento_da_loja(loja).get('cardapio') == 'site'


def foto_do_cardapio(loja) -> Optional[str]:
    """URL de JPEG/PNG no cabeçalho do cardápio (WebP o WhatsApp recusa)."""
    return str(_atendimento_da_loja(loja).get('foto_do_cardapio') or '').strip() or None


def _atendimento_da_loja(loja) -> dict:
    return ((getattr(loja, 'metadata', None) or {}).get('atendimento') or {})


def _is_drink_category(cat_name: str) -> bool:
    n = cat_name.lower()
    return any(kw in n for kw in _DRINK_KEYWORDS)


def _is_drink_product(product) -> bool:
    cat = getattr(product, 'category', None)
    if cat and _is_drink_category(cat.name):
        return True
    tags = list(product.tags or [])
    return any(kw in ' '.join(tags).lower() for kw in _DRINK_KEYWORDS)


def _build_price_list_text(store, intro: Optional[str] = None) -> str:
    """Retorna lista de preços categorizada como texto."""
    all_products = StoreProduct.disponiveis(store).exclude(tags__contains=['ingrediente']).select_related('category').order_by(
        'category__sort_order', 'category__name', 'name'
    )
    if not all_products.exists():
        return "Cardápio em atualização. Tente novamente em breve! 🔄"
    by_cat: dict = {}
    for p in all_products:
        cat = p.category.name if p.category else 'Outros'
        if ' - ' in cat:
            cat = cat.split(' - ')[-1]
        by_cat.setdefault(cat, []).append(p)
    lines = [intro or "💰 *Tabela de preços:*", ""]
    for cat, products in by_cat.items():
        lines.append(f"*{cat}*")
        for p in products:
            lines.append(f"  • {p.name} — R$ {p.preco_vigente()}")
        lines.append("")
    lines.append("Para pedir, é só dizer o nome ou a quantidade. Ex: _2 rondelli de frango_ 😊")
    return "\n".join(lines)


class PriceCheckHandler(IntentHandler):
    """Handler para consulta de preços."""

    def handle(self, intent_data: Dict[str, Any]) -> HandlerResult:
        message = intent_data.get('original_message', '')
        normalized_message = self._normalize_lookup_text(message)
        if any(term in normalized_message for term in ('taxa', 'frete', 'entrega', 'delivery')):
            logger.info("[PriceCheckHandler] Respondendo taxa de entrega de forma determinística")
            return self._resultado_info_de_entrega(message)
        logger.info("[PriceCheckHandler] Respondendo preço de produto de forma determinística")
        return self._legacy_handle(intent_data)

    def _legacy_handle(self, intent_data: Dict[str, Any]) -> HandlerResult:
        entities = intent_data.get('entities', {})
        product_name = entities.get('product_name')
        logger.info(f"Price check for: {product_name}")
        if not self.store:
            return HandlerResult.text("Desculpe, não encontrei informações da loja no momento. 😔")
        if product_name:
            products = StoreProduct.objects.filter(
                store=self.store, name__icontains=product_name, is_active=True
            ).exclude(tags__contains=['ingrediente'])[:5]
            if products:
                if len(products) == 1:
                    p = products[0]
                    response = f"💰 *{p.name}*\nPreço: *R$ {p.preco_vigente()}*\n\n"
                    if p.description:
                        response += f"{p.description}\n\n"
                    return HandlerResult.buttons(
                        body=response,
                        buttons=[
                            {'id': f'add_{p.id}_1', 'title': '🛒 Adicionar ao pedido'},
                            {'id': 'view_menu', 'title': '📋 Ver Cardápio'},
                        ],
                    )
                response = "💰 Encontrei esses produtos:\n\n"
                for p in products:
                    response += f"• *{p.name}*: R$ {p.preco_vigente()}\n"
                response += "\nQual você quer?"
                return HandlerResult.text(response)
            intro = f"😕 Não encontrei *{product_name}* no cardápio.\n\nMas temos:"
            return HandlerResult.text(_build_price_list_text(self.store, intro))
        return HandlerResult.text(_build_price_list_text(self.store))


class ProductMentionHandler(IntentHandler):
    """Handler quando usuário menciona produto — usa somente o catálogo real da loja."""

    def handle(self, intent_data: Dict[str, Any]) -> HandlerResult:
        logger.info("[ProductMentionHandler] Respondendo via busca determinística")
        return self._legacy_handle(intent_data)

    def _legacy_handle(self, intent_data: Dict[str, Any]) -> HandlerResult:
        message = intent_data.get('original_message', '').strip()
        logger.info(f"[ProductMentionHandler] Mensagem: {message}")
        if not self.store:
            return HandlerResult.text("Cardápio não disponível. 😔")

        # COMBO PRIMEIRO. Esta busca varria só `StoreProduct`, então combo não
        # existia para o bot: medido em 14/ago, "combo 5 saladas" — R$ 239,98,
        # o item mais caro da Cê Saladas — recebia "😕 Não encontrei no
        # cardápio". O cliente pedia o carro-chefe e ouvia que não existe.
        resposta_de_combo = self._tentar_combo(message)
        if resposta_de_combo is not None:
            return resposta_de_combo

        all_products = StoreProduct.disponiveis(self.store).exclude(tags__contains=['ingrediente'])
        search_term = message.lower().strip()
        normalized_search = self._normalize_lookup_text(search_term)
        search_term = search_term.replace('de ', '').replace('com ', '').replace('e ', '')
        matched_products = []
        for product in all_products:
            product_name_lower = product.name.lower()
            normalized_name = self._normalize_lookup_text(product.name)
            if (
                search_term in product_name_lower
                or normalized_search == normalized_name
                or (len(normalized_search) >= 5 and normalized_search in normalized_name)
                or (len(normalized_name) >= 5 and normalized_name in normalized_search)
            ):
                matched_products.append(product)
        if matched_products:
            if len(matched_products) == 1:
                p = matched_products[0]
                try:
                    session_manager = self._get_session_manager()
                    session = session_manager.get_or_create_session()
                    session.update_context('pending_product_id', str(p.id))
                    session.update_context('pending_product_name', p.name)
                    session.update_context('pending_product_price', float(p.preco_vigente()))
                    from django.utils import timezone as _tz
                    session.update_context('pending_product_at', _tz.now().isoformat())
                except Exception as exc:
                    logger.warning('[ProductMentionHandler] session context save failed: %s', exc)
                # Jeito do dono (14/12): frase de gente, preço com vírgula —
                # o cartão "🥗 *X* 💰 R$ 9.99" saía cru e fora de contexto.
                body = f"*{p.name}* sai por *{moeda(p.preco_vigente())}* 😋"
                if getattr(p, 'description', ''):
                    body += f"\n{p.description[:120]}"
                body += "\nQuer que eu coloque no seu pedido?"
                return HandlerResult.buttons(
                    body=body,
                    buttons=[
                        {'id': f'add_{p.id}_1', 'title': '🛒 Quero esse'},
                        {'id': 'view_menu', 'title': '📋 Cardápio'},
                    ],
                )
            product_list = "\n".join([f"{i+1}. {p.name} — {moeda(p.preco_vigente())}" for i, p in enumerate(matched_products[:10])])
            return HandlerResult.text(f"Temos estes 😋\n{product_list}\nQual você quer?")
        keyword_products = []
        for product in all_products:
            product_words = product.name.lower().split()
            if product_words:
                first_word = product_words[0]
                if search_term == first_word or first_word in search_term:
                    keyword_products.append(product)
        if keyword_products:
            product_list = "\n".join([f"{i+1}. {p.name} — {moeda(p.preco_vigente())}" for i, p in enumerate(keyword_products[:10])])
            return HandlerResult.text(f"Temos estes 😋\n{product_list}\nQual você quer?")
        intro = "Não achei esse no cardápio 😔 Olha o que temos:"
        return HandlerResult.text(_build_price_list_text(self.store, intro))


    # ── Combo ─────────────────────────────────────────────────────────────

    def _tentar_combo(self, message: str):
        """Responde quando a mensagem nomeia um combo. None = não é combo.

        Quando o combo exige escolha de sabores, começa a montagem e guarda o
        estado na sessão; a resposta do cliente é tratada em `unified_service`,
        antes da detecção de intenção.
        """
        try:
            from apps.stores.services.busca_de_produto import casar_combo
            from apps.automation.services.montagem_de_combo import (
                CHAVE, grupos_do_combo, iniciar,
            )

            combo = casar_combo(self.store, message)
            if combo is None:
                return None

            grupos = grupos_do_combo(combo)
            texto, estado = iniciar(combo, grupos)

            if estado is None:
                # Combo sem escolha: cai no fluxo normal de adicionar.
                return HandlerResult.buttons(
                    body=f"*{combo.name}* sai por *{moeda(combo.price)}* 😋\nQuer que eu coloque no seu pedido?",
                    buttons=[
                        {'id': f'add_combo_{combo.id}_1', 'title': '🛒 Quero esse'},
                        {'id': 'view_menu', 'title': '📋 Cardápio'},
                    ],
                )

            sessao = self._get_session_manager().get_or_create_session()
            sessao.update_context(CHAVE, estado)
            return HandlerResult.text(texto)
        except Exception as exc:
            # Combo quebrado não pode derrubar a busca de produto, que é o
            # caminho da maioria das vendas.
            logger.warning('[ProductMentionHandler] combo falhou: %s', exc)
            return None

class MenuRequestHandler(IntentHandler):
    """Handler para solicitação de cardápio."""

    def handle(self, intent_data: Dict[str, Any]) -> HandlerResult:
        logger.info(f"[MenuRequestHandler] Store: {self.store}")
        if not self.store:
            logger.error("[MenuRequestHandler] Sem store!")
            # Multi-tenant: NUNCA hardcode de loja. Usa o menu_url do profile.
            menu_url = self.company_profile.get_menu_url() if self.company_profile else ''
            if menu_url:
                return HandlerResult.text(
                    f"🌿 Veja nosso cardápio completo aqui:\n{menu_url}"
                )
            return HandlerResult.text(
                "Desculpe, não consegui carregar o cardápio agora. "
                "Um atendente já vai te ajudar. 🙏"
            )
        all_products = StoreProduct.disponiveis(self.store).exclude(tags__contains=['ingrediente']).select_related('category').order_by(
            'category__sort_order', 'category__name', 'name'
        )
        total_products = all_products.count()
        logger.info(f"[MenuRequestHandler] Total produtos ativos (excluindo ingredientes): {total_products}")
        if total_products == 0:
            logger.error("[MenuRequestHandler] Nenhum produto ativo encontrado!")
            return HandlerResult.text("Nenhum produto disponível no momento. 😔")
        # Separa saladas de bebidas — bebidas entram no upsell, não no menu principal
        products_by_category = {}
        has_drinks = False
        for product in all_products:
            cat_name = product.category.name if product.category else 'Outros'
            if ' - ' in cat_name:
                cat_name = cat_name.split(' - ')[-1]
            if _is_drink_category(cat_name):
                has_drinks = True
                continue  # bebidas ficam fora do menu principal
            if cat_name not in products_by_category:
                products_by_category[cat_name] = []
            products_by_category[cat_name].append(product)

        logger.info("[MenuRequestHandler] Categorias (sem bebidas): %s | has_drinks=%s",
                    list(products_by_category.keys()), has_drinks)

        drink_footer = "🥤 Bebidas disponíveis ao finalizar o pedido!" if has_drinks else None

        if not products_by_category:
            logger.error("[MenuRequestHandler] Nenhum produto (não-bebida) encontrado!")
            return HandlerResult.text("Nenhum produto disponível no momento. 😔")

        sections = []
        total_rows = 0
        max_rows = 10
        for cat_name, products in list(products_by_category.items())[:5]:
            if total_rows >= max_rows:
                break
            remaining_rows = max_rows - total_rows
            rows = [
                {'id': f'product_{p.id}', 'title': p.name[:24], 'description': f'R$ {p.preco_vigente()}'}
                for p in products[:remaining_rows]
            ]
            if total_rows + len(rows) > max_rows:
                rows = rows[:max_rows - total_rows]
            if rows:
                sections.append({'title': cat_name[:24], 'rows': rows})
                total_rows += len(rows)

        if not sections:
            logger.warning("[MenuRequestHandler] Sem seções, usando fallback de texto")
            fallback = list(products_by_category.values())[0] if products_by_category else []
            if fallback:
                product_list = "\n".join([f"• {p.name} - R$ {p.preco_vigente()}" for p in fallback[:10]])
                body = f"📋 *Cardápio - {self.store.name}*\n\n{product_list}\n\nPara pedir, é só dizer o nome e a quantidade!"
                if drink_footer:
                    body += f"\n\n{drink_footer}"
                return HandlerResult.text(body)
            return HandlerResult.text("Nenhum produto disponível no momento. 😔")

        # Encaminha pro catálogo OFICIAL do WhatsApp (carrinho nativo, cliente
        # adiciona/remove vários itens). product_list com retailer_id do nosso
        # banco não bate com os IDs do catálogo e vira mensagem não-selecionável.
        logger.info("[MenuRequestHandler] Enviando catalog_message oficial (fallback: %s seções)",
                    len(sections))
        # Dono, 14/12: catálogo aqui E o site — quem ainda está escolhendo vai
        # pelo site; quem está decidido pede aqui. Quem já está montando o
        # pedido aqui ("adicionar mais") recebe só o catálogo.
        montando_aqui = (intent_data or {}).get('reply_id') == 'add_more_items'
        if cardapio_no_site(self.store) and not montando_aqui:
            # Quem está montando o pedido aqui segue no catálogo (o carrinho é
            # do WhatsApp); o resto vai pro site, com foto e botão em português.
            return HandlerResult.cardapio_no_site(
                body=(
                    "Aqui está nosso cardápio 😋\n"
                    "Toque no botão pra escolher e pedir\n"
                    "Qualquer dúvida estou à disposição 🫶"
                ),
                url=link_da_vitrine(self.store),
                foto=foto_do_cardapio(self.store),
            )

        # O botão quem desenha é a Meta ("View catalog", texto fixo) — mandar
        # tocar em "Ver catálogo" apontava para um botão que não existe.
        if montando_aqui:
            corpo = "Aqui está nosso cardápio 😋\nToque no botão abaixo pra escolher e montar seu pedido"
        else:
            corpo = (
                "Aqui está nosso cardápio 😋\n"
                "Toque no botão abaixo pra pedir por aqui\n"
                f"Ou pelo site: {link_da_vitrine(self.store)}\n"
                "Qualquer dúvida estou à disposição 🫶"
            )
        return HandlerResult.catalog_message(
            body=corpo,
            footer=drink_footer or "Adicione quantos itens quiser!",
            thumbnail_product_retailer_id=capa_do_catalogo(self.store),
            fallback_sections=sections,
        )


class ProductNotFoundHandler(IntentHandler):
    """Handler quando produto não é encontrado — evita alucinações da IA."""

    def handle(self, intent_data: Dict[str, Any]) -> HandlerResult:
        if not self.store:
            return HandlerResult.text(
                "❌ Não encontrei esse produto.\n\n"
                "Digite *cardápio* para ver o que temos disponível! 📋"
            )
        products = StoreProduct.disponiveis(self.store).exclude(tags__contains=['ingrediente'])[:5]
        product_list = "\n".join([f"• {p.name} - R$ {p.preco_vigente()}" for p in products])
        return HandlerResult.text(
            f"❌ Não encontrei esse produto.\n\n"
            f"Temos disponíveis:\n{product_list}\n\n"
            f"Qual desses você quer? 😊"
        )
