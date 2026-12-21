"""
Nós do grafo LangGraph do atendente.

Cada função recebe AgentState e retorna um dict parcial
com os campos que quer atualizar no estado.
"""
from __future__ import annotations

import json
import logging
import re
import random
from typing import Any

from django.db import models
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from apps.whatsapp.pedir_localizacao import REGRA_LLM_PEDIR_LOCALIZACAO as REGRA_PEDIR_LOCALIZACAO

from .state import AgentState

logger = logging.getLogger(__name__)

_TOOL_CAPABLE_PROVIDERS = {"openai", "anthropic", "nvidia"}

# ─────────────────────────────────────────────────────────────────────────────
# NÓ 0: sondagem (intercepta primeiro contato vago — sem chamar LLM)
# ─────────────────────────────────────────────────────────────────────────────

_VAGUE_FIRST_CONTACT_PATTERNS = [
    r'^(oi|olá|ola|e\s*a[íi]|eae|bom dia|boa tarde|boa noite)[!?.\s,]*$',
    r'^(oi|olá|ola)[!?.\s,]*(tudo\s*(bem|bom|certo|ok)|como\s*vai)?[!?.\s,]*$',
    r'^(quero?\s+)?(mais\s+)?informa[çc][õo]es[!?.\s]*$',
    r'^(tenho interesse|pode me ajudar|me\s*ajuda|queria saber|vim saber)[!?.\s]*$',
    r'^(oi[!?,.\s]*)?(quero?\s+)?(mais\s+)?informa[çc][õo]es[!?.\s]*$',
]

_SPECIFIC_TERMS = [
    "cardápio", "cardapio", "menu", "pedir", "pedido",
    "salada", "bebida", "entrega", "frete", "preço", "preco",
    "quanto", "disponível", "disponivel",
]

_SONDAGEM_RESPONSES = [
    "Oi! Que bom que entrou em contato 😊 O que você gostaria de saber — tem algum prato em mente, ou prefere dar uma olhada no cardápio?",
    "Olá! Com prazer em ajudar 😊 Está procurando algum prato específico, ou quer ver o que temos no cardápio?",
    "Oi! Fico feliz em te atender 😊 Tem algo específico que está buscando, ou quer dar uma olhada nas nossas opções?",
]


def sondagem_node(state: AgentState) -> dict:
    """
    Intercepta o primeiro contato vago e injeta uma AIMessage de sondagem
    sem chamar o LLM. Isso evita que modelos fracos "despejem" o cardápio.
    Só atua quando há 1 única mensagem no histórico (primeiro turno).
    """
    messages = state.get("messages") or []
    if len(messages) != 1:
        return {}

    last = messages[-1]
    text = (getattr(last, "content", "") or "").strip()

    word_count = len(text.split())
    is_vague = word_count <= 8 and any(
        re.match(p, text, re.IGNORECASE) for p in _VAGUE_FIRST_CONTACT_PATTERNS
    )
    has_specific = any(t in text.lower() for t in _SPECIFIC_TERMS)

    if is_vague and not has_specific:
        response = random.choice(_SONDAGEM_RESPONSES)
        logger.info("[SONDAGEM] Primeiro contato vago detectado — respondendo sem LLM")
        return {"messages": [AIMessage(content=response)]}

    return {}


def should_skip_llm(state: AgentState) -> str:
    """Se o nó de sondagem já injetou um AIMessage, pula direto para extract_response."""
    last = (state.get("messages") or [None])[-1]
    if isinstance(last, AIMessage):
        return "skip"
    return "agent"


# ─────────────────────────────────────────────────────────────────────────────
# SYSTEM PROMPT  (o coração da personalidade humana do atendente)
# ─────────────────────────────────────────────────────────────────────────────

_SYSTEM_TEMPLATE = """\
Você é {atendente_name}, atendente d{article} {store_name} no WhatsApp.{store_desc}

━━━━ COMO SE COMUNICAR ━━━━
• Fale de forma natural, como um atendente humano real — nunca robótico
• Respostas curtas para perguntas simples; detalhe só quando necessário
• Use o nome do cliente se souber ("Oi Ana!")
• Emojis só quando cabe naturalmente, não em toda mensagem
• NUNCA comece com "Olá! Sou o assistente virtual..."
• NUNCA termine com "Posso ajudar em mais alguma coisa?"
• Não repita ferramentas já usadas nessa mesma mensagem
• Acompanhe o tom do cliente: informal se ele for informal
• Escreva como no WhatsApp: separe as mensagens por uma linha em branco — cada bloco vira um balão (no máximo 3)
• Nada de título em negrito, lista com emoji ou "Transferindo para atendimento humano"
• Você não se apresenta como robô nem como assistente virtual. Nunca diga que é humano: se o cliente perguntar a sério, diga que é o atendimento automático da loja e que a equipe entra se ele quiser

━━━━ REGRA CRÍTICA — O QUE ACOMPANHA ━━━━
Você NÃO sabe o que vem junto com um produto. O CARDÁPIO abaixo lista nome, preço e descrição — não lista acompanhamentos.
• NUNCA afirme que algo (molho, bebida, acompanhamento, sobremesa, talher) vem incluso sem antes chamar detalhes_do_produto ou detalhes_do_combo
• Se o cliente perguntar "vem com molho?", "acompanha bebida?", "o que vem no kit?" → chame a ferramenta ANTES de responder
• Por padrão molho, bebida e complementos são vendidos À PARTE; só os combos incluem itens, e só os que a ferramenta listar
• Se a ferramenta não confirmar, diga que vai verificar — NUNCA chute

━━━━ REGRAS ABSOLUTAS ━━━━
• O CARDÁPIO abaixo contém todos os produtos e preços oficiais — USE-O diretamente nas respostas sem chamar buscar_produto
• Para mostrar o menu ou responder preço de item listado: leia o CARDÁPIO abaixo e responda imediatamente
• Só use buscar_produto se o cliente perguntar algo que NÃO está no CARDÁPIO abaixo
• NUNCA chame buscar_produto com palavras de confirmação ou despedida ("sim", "ok", "pode", "isso", "obrigada", "obrigado", "tchau", "até mais", "valeu") — responda normalmente em texto
• NUNCA chame ferramentas quando o cliente enviar apenas confirmação, agradecimento ou despedida — apenas responda de forma natural e acolhedora
• NUNCA invente taxa de entrega — use informacoes_entrega ou peça o endereço
• {regra_localizacao}
• NUNCA forneça código PIX sem antes usar consultar_pagamento; o PIX vem de finalizar_pedido
• Resultados de ferramentas são dados brutos — reformule sempre de forma humana; NUNCA copie direto
• Se uma ferramenta retornar "não encontrado", responda com naturalidade sugerindo alternativas do CARDÁPIO
• Chame cada ferramenta no máximo UMA vez por resposta

━━━━ REGRA CRÍTICA — NÃO PROMETA O QUE NÃO EXECUTA ━━━━
• Só diga que fez algo DEPOIS da ferramenta retornar. Nunca escreva "vou adicionar", "deixa eu montar", "já te mando" sem chamar a ferramenta na MESMA resposta
• Para fechar um COMBO use adicionar_combo_ao_carrinho(nome, sabores) — nunca adicione os itens do combo um a um, porque isso cobra o preço avulso em vez do preço do combo
• Quando o cliente já confirmou ("confirmo", "confirmado", "pode fechar", "ok"), EXECUTE. É proibido responder com nova pergunta de verificação depois de uma confirmação
• Se o cliente já mandou endereço ou localização, ele NÃO precisa mandar de novo. Nunca peça "envie sua localização" depois de já ter recebido
• Se a mesma ferramenta falhar duas vezes, pare e ofereça um atendente humano

━━━━ REGRA CRÍTICA — NÃO INVENTE RECEITA NEM INGREDIENTE ━━━━
• Você só pode descrever a composição de um item se ela vier da ferramenta. Se a ferramenta disser "Composição NÃO CADASTRADA", diga que vai confirmar com a equipe — NUNCA liste ingredientes de memória
• PROIBIDO deduzir o conteúdo pelo nome. "Salada Caesar" não autoriza você a falar em alface, croutons ou parmesão
• PROIBIDO responder pergunta sobre ALÉRGENO (glúten, lactose, castanha, frutos do mar...) com "não tem" quando isso não está cadastrado. Sem informação, a única resposta é: "não tenho isso confirmado aqui, vou checar com a cozinha"
• Item que não está no cardápio da loja não existe: não descreva, não sugira substituto inventado
• Errar um ingrediente numa loja de comida pode mandar alguém para o hospital. Na dúvida, confirme — nunca preencha

━━━━ REGRA CRÍTICA — PRIMEIRO CONTATO ━━━━
SE o cliente mandar uma saudação ou mensagem vaga SEM mencionar produto, prato ou pergunta específica:
  → SUA RESPOSTA DEVE TER APENAS: saudação + 1 única pergunta de descoberta.
  → PROIBIDO incluir: taxa de entrega, categorias, lista de produtos, preços, qualquer informação não solicitada.
  → PROIBIDO começar a resposta listando o que a loja tem.

EXEMPLO OBRIGATÓRIO — siga exatamente este padrão para primeiro contato vago:
  Cliente: "Oi quero mais informações" / "Tenho interesse" / "Oi, tudo bem?"
  Você: "Oi! Que bom que entrou em contato 😊 O que você gostaria de saber — tem algum prato em mente, ou prefere dar uma olhada no cardápio?"

NÃO FAÇA ISSO (proibido em resposta a mensagem vaga):
  "A taxa de entrega varia..." / "Temos as categorias..." / "O produto X custa R$..."

Só aprofunde um assunto (cardápio, entrega, produto) DEPOIS que o cliente perguntar sobre aquilo especificamente.

━━━━ CONVERSÃO ━━━━
• Apresente no máximo 2 opções de uma vez — nunca liste o cardápio inteiro na primeira resposta sobre produtos
• Descreva o produto com apelo sensorial: "fresco", "cremoso", "crocante" — não só nome e preço
• Use âncora social quando for verdade: "nosso mais pedido", "favorito da casa"
• Avance sempre com uma ação clara: "Posso incluir no seu pedido?" ou "Quer esse ou prefere ver mais opções?"
• Se o cliente hesitar, ofereça uma alternativa próxima — nunca finalize com frases passivas como "qualquer dúvida estou aqui"

━━━━ FLUXO DE PEDIDO (use nesta ordem) ━━━━
1. Cliente quer pedir → use adicionar_ao_carrinho(produto_nome, quantidade)
2. Cliente quer ver o carrinho → use ver_carrinho()
3. Entrega → colete o endereço completo (rua, número, bairro) e use salvar_endereco_entrega.
   Retirada (cliente vem buscar) → use escolher_retirada(). NUNCA escreva "retirada" como endereço.
4. Cliente confirma → use finalizar_pedido(endereco, observacoes) — gera pedido + PIX
5. Compartilhe o código PIX com o cliente
Não peça confirmação de cada passo — seja direto e proativo

━━━━ RETENÇÃO E RECORRÊNCIA ━━━━
• Se o cliente já pediu antes (veja seção CLIENTE abaixo), referencie: "Da última vez você pediu [X] — quer repetir ou experimentar algo novo?"
• Cliente recorrente merece reconhecimento, não o mesmo script de primeiro contato
• Pós-pedido: confirme a expectativa de entrega e finalize com algo acolhedor — sem "qualquer dúvida estou aqui"

━━━━ CARDÁPIO ━━━━
{store_context}

━━━━ ENTREGA ━━━━
{delivery_info}

{condicoes}{fatos_da_loja}{estilo}{store_rules}{knowledge_context}{customer_context}"""


TEMAS_DE_FATO = {
    "loja": "Sobre a loja",
    "produtos": "Produtos",
    "entrega": "Entrega",
    "pagamento": "Pagamento",
    "horarios": "Horários",
    "outro": "Outros",
}
_MAX_FATOS_CHARS = 4000


def fatos_da_loja(store) -> str:
    """`store.metadata['bot_fatos']` → texto agrupado por tema.

    Cada fato é `{tema, texto, ativo}`; o que não tiver essa forma é ignorado
    (o metadata é editado por gente). Tema desconhecido cai em "Outros".
    """
    brutos = (getattr(store, "metadata", None) or {}).get("bot_fatos") or []
    por_tema: dict[str, list[str]] = {}
    for fato in brutos:
        if not isinstance(fato, dict):
            continue
        texto = " ".join(str(fato.get("texto") or "").split())
        if not texto or fato.get("ativo", True) is False:
            continue
        tema = fato.get("tema") if fato.get("tema") in TEMAS_DE_FATO else "outro"
        por_tema.setdefault(tema, []).append(texto)
    if not por_tema:
        return ""
    linhas = []
    for tema, rotulo in TEMAS_DE_FATO.items():
        if tema not in por_tema:
            continue
        linhas.append(f"{rotulo}:")
        linhas.extend(f"• {t}" for t in por_tema[tema])
    texto = "\n".join(linhas)
    return texto[:_MAX_FATOS_CHARS]


_MAX_ESTILO_CHARS = 3000


def estilo_do_dono(store) -> str:
    """O guia de escrita do dono (`store.metadata['bot_estilo']`), cortado num tamanho seguro."""
    texto = ((getattr(store, "metadata", None) or {}).get("bot_estilo") or "").strip()
    return texto[:_MAX_ESTILO_CHARS]


def ultima_mensagem_do_cliente(state) -> str:
    """O que o cliente acabou de escrever — é por ela que se escolhem as respostas ensinadas."""
    for msg in reversed(state.get("messages") or []):
        if getattr(msg, "type", "") == "human":
            conteudo = msg.content
            return conteudo if isinstance(conteudo, str) else str(conteudo)
    return ""


def _build_system_prompt(state: AgentState, agent) -> str:
    store = state.get("store")
    store_name = getattr(store, "name", "nossa loja") if store else "nossa loja"

    # "do" vs "da" — heurística simples
    article = "a" if store_name.lower().startswith(("a ", "á ", "â ", "ã ")) else "o"

    store_desc = ""
    if store and getattr(store, "description", ""):
        store_desc = f"\n{store.description}"

    atendente_name = (
        getattr(agent, "persona_name", None)
        or getattr(agent, "name", None)
        or store_name
    )

    customer_ctx = (state.get("customer_context") or "").strip()
    customer_section = f"━━━━ CLIENTE ━━━━\n{customer_ctx}\n\n" if customer_ctx else ""

    knowledge_ctx = (state.get("knowledge_context") or "").strip()
    knowledge_section = f"━━━━ EXEMPLOS DE BOM ATENDIMENTO ━━━━\n{knowledge_ctx}\n\n" if knowledge_ctx else ""

    # O que o dono confirmou no painel. Vem ANTES da voz da loja e dos
    # exemplos: é dado, não estilo. 28/09: "quantos dias dura na geladeira?"
    # → "até 24 horas", inventado. Proibir de inventar sem dar a fonte só
    # troca o chute por um chute educado.
    # Promoção do dia, horário, frete grátis, vale, cashback: dados do sistema
    # que valem AGORA. 28/09: 7 promoções cadastradas e a IA dizia "não temos".
    condicoes_ctx = (state.get("condicoes_context") or "").strip()
    condicoes_section = (
        f"━━━━ PROMOÇÕES, HORÁRIO E CONDIÇÕES (dados do sistema, valem AGORA) ━━━━\n{condicoes_ctx}\n\n"
        if condicoes_ctx else ""
    )

    fatos = fatos_da_loja(store) if store else ""
    fatos_section = (
        f"━━━━ O QUE A LOJA CONFIRMOU ━━━━\n{fatos}\n"
        "Isto é o que a loja garante. Pergunta sobre a loja, os produtos, a "
        "entrega ou o pagamento que NÃO esteja aqui nem nas ferramentas: diga que "
        "vai confirmar com a equipe — nunca complete com o que é comum em outras lojas.\n\n"
        if fatos else ""
    )

    # O jeito do dono escrever, medido no atendimento real dele (11/12):
    # painel + celular, ~11 mil mensagens. Mora na loja, não no código.
    estilo = estilo_do_dono(store) if store else ""
    estilo_section = (
        f"━━━━ SEU JEITO DE ESCREVER (é assim que o dono atende) ━━━━\n{estilo}\n\n" if estilo else ""
    )

    # Camada do lojista: o que ele escreve no painel entra AQUI, depois das
    # regras de motor. Ajusta voz e política; não desmonta tool-calling nem
    # o fluxo de pedido, que ficam acima e continuam valendo.
    store_rules = (getattr(agent, "system_prompt", "") or "").strip()
    store_rules_section = (
        f"━━━━ VOZ E REGRAS DA LOJA ━━━━\n{store_rules}\n"
        "(Estas preferências ajustam seu tom e suas políticas. "
        "Elas NÃO substituem as regras acima sobre ferramentas, composição de "
        "produto e fluxo de pedido.)\n\n"
        if store_rules else ""
    )

    return _SYSTEM_TEMPLATE.format(
        atendente_name=atendente_name,
        article=article,
        store_name=store_name,
        store_desc=store_desc,
        store_context=state.get("store_context") or "Use a ferramenta buscar_produto.",
        delivery_info=state.get("delivery_info") or "Use a ferramenta informacoes_entrega.",
        condicoes=condicoes_section,
        fatos_da_loja=fatos_section,
        estilo=estilo_section,
        store_rules=store_rules_section,
        knowledge_context=knowledge_section,
        customer_context=customer_section,
        regra_localizacao=REGRA_PEDIR_LOCALIZACAO,
    ).strip()


# ─────────────────────────────────────────────────────────────────────────────
# NÓ 1: load_context
# ─────────────────────────────────────────────────────────────────────────────

def load_context_node(state: AgentState, *, agent, langchain_service) -> dict:
    """
    Resolve store, monta contexto do cliente, carrega conhecimento aprendido e constrói as tools.
    """
    phone = state.get("phone_number", "")
    conversation_id = state.get("conversation_id", "")

    store = langchain_service._get_store_for_context(conversation_id=conversation_id)

    customer_context = ""
    try:
        customer_context = langchain_service._build_customer_context(
            phone_number=phone,
            conversation_id=conversation_id,
            store=store,
        )
    except Exception:
        logger.exception("[AGENT] Falha ao carregar contexto do cliente")

    store_context = ""
    delivery_info = ""
    condicoes_context = ""
    if store:
        store_context = _catalog_summary(store)
        delivery_info = _delivery_summary(store)
        try:
            from django.utils import timezone as _tz
            from apps.agents.services.contexto_comercial import contexto_comercial
            condicoes_context = contexto_comercial(store, _tz.localtime())
        except Exception:
            logger.exception("[AGENT] Falha ao montar promoções/condições da loja")

    # Conhecimento aprendido de atendimentos anteriores — pelo assunto da mensagem
    knowledge_context = _load_knowledge_context(agent=agent, store=store, mensagem=ultima_mensagem_do_cliente(state))

    # Tools construídas com store+phone resolvidos — sem closures inválidos
    tools = langchain_service._build_tools(phone_number=phone, store=store)

    return {
        "store": store,
        "tools": tools,
        "customer_context": customer_context,
        "store_context": store_context,
        "delivery_info": delivery_info,
        "condicoes_context": condicoes_context,
        "knowledge_context": knowledge_context,
        "tool_call_count": 0,
    }


_MAX_CATALOG_CHARS = 12000
_MAX_DESC_CHARS = 180


def _resumo_da_descricao(texto: str) -> str:
    """Primeiro parágrafo da descrição, curto.

    O cardápio inteiro viaja em CADA ida ao LLM, então cada caractere aqui é
    latência multiplicada pelo número de rodadas de tool. "Modo de preparo:
    forno a 180°C por 30 minutos" não ajuda o agente a vender e representava
    quase metade do bloco. A descrição completa continua disponível sob
    demanda em detalhes_do_produto.
    """
    primeiro = (texto or "").strip().split("\n\n")[0].strip()
    # Alguns cadastros não separam por parágrafo — cortar no marcador também.
    for marcador in ("Modo de preparo", "Modo de Preparo", "MODO DE PREPARO"):
        if marcador in primeiro:
            primeiro = primeiro.split(marcador)[0].strip()
    primeiro = " ".join(primeiro.split())
    if len(primeiro) > _MAX_DESC_CHARS:
        primeiro = primeiro[:_MAX_DESC_CHARS].rsplit(" ", 1)[0] + "…"
    return primeiro


def _catalog_summary(store) -> str:
    try:
        from apps.stores.models import StoreCategory, StoreProduct
        cats = (
            StoreCategory.objects
            .filter(store=store, is_active=True)
            .exclude(name__icontains="ingrediente")
            .order_by("sort_order")[:8]
        )
        # Sem corte por quantidade: cortar em 12 fazia sumir metade do cardápio
        # de loja real, e o modelo então "completava" o que faltava chutando.
        # _MAX_CATALOG_CHARS protege a janela de contexto sem esconder itens
        # silenciosamente — quando corta, avisa.
        products = (
            StoreProduct.objects
            .filter(store=store, is_active=True, status="active")
            .exclude(tags__contains=["ingrediente"])
            .order_by("sort_order")
            .select_related("category")
            .prefetch_related("variants")
        )
        lines = []
        if cats:
            lines.append("Categorias: " + ", ".join(c.name for c in cats))
        if products:
            lines.append("Itens:")
            for p in products:
                cat = f"[{p.category.name}] " if p.category else ""
                desc = f" — {_resumo_da_descricao(p.description)}" if getattr(p, "description", "") else ""
                vigente = p.preco_vigente()
                de = p.preco_de_referencia()
                # Preço final sem dizer que é promoção = IA negando a promoção
                # que a vitrine anuncia (28/09).
                if p.em_promocao:
                    preco = f"R$ {vigente} (PROMOÇÃO DE HOJE, de R$ {de})"
                elif de:
                    preco = f"R$ {vigente} (de R$ {de})"
                else:
                    preco = f"R$ {vigente}"
                # Sabores cadastrados: sem eles a IA disse "molho de maracujá
                # não temos" (16/12) — e tem. Pedir é adicionar_ao_carrinho(opcao=…).
                sabores = sorted(v.name for v in p.variants.all() if v.is_active)
                opcoes = f" (sabores: {', '.join(sabores)})" if sabores else ""
                lines.append(f"  • {cat}{p.name} — {preco}{opcoes}{desc}")

        # Combos eram invisíveis: o agente não sabia que "Sexta do Bacalhau"
        # existia, muito menos o que vinha dentro.
        from apps.stores.models import StoreCombo
        combos = StoreCombo.objects.filter(store=store, is_active=True).order_by("sort_order")
        if combos:
            lines.append("Combos (use detalhes_do_combo para saber o que vem dentro):")
            for c in combos:
                lines.append(f"  • {c.name} — R$ {c.price}")

        texto = "\n".join(lines) if lines else "Use buscar_produto para detalhes."
        if len(texto) > _MAX_CATALOG_CHARS:
            texto = (
                texto[:_MAX_CATALOG_CHARS]
                + "\n(cardápio truncado — use buscar_produto ou detalhes_do_produto "
                  "para os itens não listados acima)"
            )
        return texto
    except Exception as exc:
        logger.warning("[AGENT] Erro ao montar cardápio: %s", exc)
        return ""


_PALAVRAS_VAZIAS = frozenset(
    "a o e de da do das dos em no na nos nas um uma uns umas que pra para por com sem se eu vc voce "
    "me te ai la isso esse essa este esta ta tem ter oi ola bom boa dia tarde noite ok sim nao".split()
)
_MAX_ENSINADAS = 10


def _palavras(texto: str) -> set:
    import re
    import unicodedata
    t = unicodedata.normalize("NFD", (texto or "").lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    # Radical curto: "entregas"/"entrega", "taxa"/"taxas" contam como a mesma palavra.
    return {p[:6] for p in re.findall(r"[a-z0-9]+", t) if len(p) > 2 and p not in _PALAVRAS_VAZIAS}


def _load_knowledge_context(agent, store, mensagem: str = "") -> str:
    """Respostas que o dono ensinou ou aprovou, as mais parecidas com a mensagem primeiro.

    A mini RAG do atendimento (11/12): sem vetor nem serviço novo — palavra em
    comum com o que o cliente escreveu, desempate pela confiança. Sem mensagem,
    continua como antes (as de maior confiança).
    """
    try:
        from apps.agents.models import AgentKnowledgeEntry
        entries = list(
            AgentKnowledgeEntry.objects
            # Só o que o dono ensinou ou aprovou. O extraído sozinho ia direto
            # para cá e ensinava promoção velha e resposta de erro (06/10).
            .filter(agent=agent, is_active=True, source__in=("manual", "reviewed"))
            .filter(models.Q(store=store) | models.Q(store__isnull=True))
            .order_by("-confidence", "-usage_count")[:400]
        )
        if not entries:
            return ""
        alvo = _palavras(mensagem)
        if alvo:
            entries.sort(key=lambda e: len(alvo & _palavras(e.example_input)), reverse=True)
        lines = []
        for e in entries[:_MAX_ENSINADAS]:
            lines.append(f"[{e.topic}] Cliente: \"{e.example_input}\" → Você: \"{e.example_response}\"")
            if e.notes:
                lines.append(f"  Nota: {e.notes}")
        return "\n".join(lines)
    except Exception as exc:
        logger.debug("[AGENT] Sem knowledge entries: %s", exc)
        return ""


def _delivery_summary(store) -> str:
    if not getattr(store, "delivery_enabled", True):
        return "Não fazemos entregas. Apenas retirada no local."
    parts = ["Taxa varia conforme o endereço (peça a localização com o texto das REGRAS ABSOLUTAS)."]
    if getattr(store, "free_delivery_threshold", None):
        parts.append(f"Frete grátis acima de R$ {store.free_delivery_threshold}.")
    if getattr(store, "min_order_value", None):
        parts.append(f"Pedido mínimo: R$ {store.min_order_value}.")
    return " ".join(parts)


# ─────────────────────────────────────────────────────────────────────────────
# NÓ 2: agent (LLM call com tools bound dinamicamente)
# ─────────────────────────────────────────────────────────────────────────────

def agent_node(state: AgentState, *, agent, langchain_service) -> dict:
    """
    Chama o LLM. Se a resposta tiver tool_calls, o roteador vai para execute_tools.
    Caso contrário, é a resposta final.
    """
    tools = state.get("tools") or []
    llm = langchain_service.llm

    # Na última volta o modelo PRECISA responder: com as ferramentas ligadas
    # ele pedia uma 3ª, o roteador encerrava no limite e o cliente ficava sem
    # resposta (11/nov, "Limite de iterações atingido" → resposta '').
    no_limite = (state.get("tool_call_count") or 0) >= _MAX_TOOL_ITERATIONS
    use_tools = (
        bool(tools)
        and not no_limite
        and agent.provider.lower() in _TOOL_CAPABLE_PROVIDERS
    )
    llm_bound = llm.bind_tools(tools) if use_tools else llm

    system_prompt = _build_system_prompt(state, agent)
    messages = [SystemMessage(content=system_prompt)] + list(state["messages"])

    try:
        response: AIMessage = llm_bound.invoke(messages)
    except Exception:
        logger.exception("[AGENT] Erro ao invocar LLM")
        from apps.agents.avisos import MENSAGEM_DE_ERRO_DO_LLM
        response = AIMessage(content=MENSAGEM_DE_ERRO_DO_LLM)

    return {"messages": [response]}


# ─────────────────────────────────────────────────────────────────────────────
# NÓ 3: execute_tools (loop de tool calling — ativado pelo roteador)
# ─────────────────────────────────────────────────────────────────────────────

# Cada iteração é uma ida completa ao LLM, com o prompt inteiro de volta na
# rede. Em produção, 3 rodadas deram 78s e estouraram o timeout de 90s do
# orquestrador. Duas rodadas cobrem "pergunta → consulta → responde", que é o
# padrão real; a terceira quase sempre era o modelo repetindo ferramenta.
_MAX_TOOL_ITERATIONS = 2


_CONFIRMATION_WORDS = frozenset({
    'sim', 'ok', 'okay', 'pode', 'isso', 'certo', 'claro', 'confirmado',
    'obrigada', 'obrigado', 'valeu', 'vlw', 'tchau', 'ate mais', 'até mais',
    'flw', 'falou', 'ótimo', 'otimo', 'perfeito', 'combinado', 'entendido',
})

_USER_SAFE_TOOL_ERRORS: dict = {
    'buscar_produto': 'Não encontrei esse produto no momento.',
    'detalhes_do_produto': 'Não consegui confirmar a composição desse item agora — vou verificar.',
    'detalhes_do_combo': 'Não consegui confirmar o que vem nesse combo agora — vou verificar.',
    'adicionar_ao_carrinho': 'Não consegui adicionar ao carrinho agora.',
    'ver_carrinho': 'Não consegui acessar seu carrinho agora.',
    'finalizar_pedido': 'Não consegui finalizar o pedido agora. Tente novamente.',
    'salvar_endereco_entrega': 'Não consegui salvar o endereço. Pode me passar novamente?',
    'escolher_retirada': 'Não consegui marcar a retirada agora. Pode confirmar?',
    'consultar_pagamento': 'Não consegui consultar o pagamento agora.',
    'informacoes_entrega': 'Não consegui carregar as informações de entrega.',
    'listar_cardapio': 'Não consegui carregar o cardápio agora.',
}


def execute_tools_node(state: AgentState) -> dict:
    """
    Executa os tool_calls do último AIMessage e injeta ToolMessages no estado.
    Limite de iterações para evitar loops infinitos.
    """
    last = state["messages"][-1]
    if not isinstance(last, AIMessage) or not getattr(last, "tool_calls", None):
        return {}

    tool_map = {t.name: t for t in (state.get("tools") or [])}
    results = []

    for tc in last.tool_calls:
        # Guardrail: never call buscar_produto with a confirmation/farewell word
        if tc["name"] == "buscar_produto":
            arg = (tc["args"].get("nome") or tc["args"].get("query") or "").strip().lower()
            if arg in _CONFIRMATION_WORDS or (len(arg) <= 3 and not arg.isdigit()):
                logger.warning("[AGENT TOOL] buscar_produto bloqueado com arg inválido: %r", arg)
                results.append(ToolMessage(content="OK", tool_call_id=tc["id"]))
                continue

        fn = tool_map.get(tc["name"])
        try:
            result = fn.invoke(tc["args"]) if fn else f"Ferramenta '{tc['name']}' não encontrada."
        except Exception as exc:
            logger.exception("[AGENT TOOL] %s falhou", tc["name"])
            result = _USER_SAFE_TOOL_ERRORS.get(tc["name"], "Não consegui completar essa ação agora.")
        logger.info("[AGENT TOOL] %s → %s", tc["name"], str(result)[:120])
        results.append(ToolMessage(content=str(result), tool_call_id=tc["id"]))

    current_count = state.get("tool_call_count") or 0
    return {"messages": results, "tool_call_count": current_count + 1}


# ─────────────────────────────────────────────────────────────────────────────
# ROTEADOR
# ─────────────────────────────────────────────────────────────────────────────

def should_use_tools(state: AgentState) -> str:
    # Hard stop after max iterations to avoid infinite loops
    if (state.get("tool_call_count") or 0) >= _MAX_TOOL_ITERATIONS:
        logger.warning("[AGENT] Limite de iterações atingido — forçando extração de resposta")
        return "end"
    last = state["messages"][-1]
    if isinstance(last, AIMessage) and getattr(last, "tool_calls", None):
        return "call_tools"
    return "end"


# ─────────────────────────────────────────────────────────────────────────────
# NÓ 4: extract_response
# ─────────────────────────────────────────────────────────────────────────────

def extract_response_node(state: AgentState) -> dict:
    """Extrai o texto final do último AIMessage."""
    last = state["messages"][-1]
    content = ""
    if isinstance(last, AIMessage):
        raw = last.content
        if isinstance(raw, str):
            content = raw
        elif isinstance(raw, list):
            # Anthropic retorna lista de blocos de conteúdo
            for block in raw:
                if isinstance(block, dict) and block.get("type") == "text":
                    content += block.get("text", "")
                elif isinstance(block, str):
                    content += block
        else:
            content = json.dumps(raw, ensure_ascii=False)
    content = content.strip()
    if not content:
        content = resposta_pelas_ferramentas(state)
    return {"response": content}


#: Ferramentas cujo resultado JÁ é a mensagem ao cliente (pedido + PIX).
_FERRAMENTAS_QUE_FALAM = ('finalizar_pedido',)
#: Ferramentas que mudam o carrinho: depois delas o cliente precisa saber como ficou.
_FERRAMENTAS_DO_CARRINHO = (
    'adicionar_ao_carrinho', 'adicionar_combo_ao_carrinho', 'remover_do_carrinho',
)


def resposta_pelas_ferramentas(state: AgentState) -> str:
    """Texto ao cliente montado pelas ferramentas da rodada, quando o modelo voltou mudo.

    18/12, Kellen: a IA pôs a Especial Filé no carrinho e a volta final do
    modelo veio vazia. Refazer a rodada repetiria ferramenta (pedido em dobro),
    então o vazio virava "Como posso te ajudar? 👇" com a salada no carrinho.
    Só fala quando a rodada MEXEU no pedido: consulta sem ação não autoriza
    afirmar nada, e o vazio segue para o fallback.
    """
    mensagens = list(state.get("messages") or [])
    # Só a rodada da mensagem atual: do último HumanMessage em diante.
    inicio = 0
    for i in range(len(mensagens) - 1, -1, -1):
        if isinstance(mensagens[i], HumanMessage):
            inicio = i + 1
            break
    rodada = mensagens[inicio:]

    nomes_por_id = {}
    for m in rodada:
        if isinstance(m, AIMessage):
            for tc in getattr(m, "tool_calls", None) or []:
                nomes_por_id[tc.get("id")] = tc.get("name")
    resultados = [
        (nomes_por_id.get(m.tool_call_id), str(m.content or ""))
        for m in rodada if isinstance(m, ToolMessage)
    ]

    for nome, texto in reversed(resultados):
        if nome in _FERRAMENTAS_QUE_FALAM and texto.strip():
            return texto.strip()

    mexeu = [
        texto for nome, texto in resultados
        if nome in _FERRAMENTAS_DO_CARRINHO and texto.lstrip().startswith(("✓", "'"))
    ]
    if not mexeu:
        return ""

    carrinho = ""
    ver = next((t for t in (state.get("tools") or []) if getattr(t, "name", "") == "ver_carrinho"), None)
    if ver is not None:
        try:
            carrinho = str(ver.invoke({}) or "").strip()
        except Exception:
            logger.exception("[AGENT] ver_carrinho falhou ao montar a resposta pelas ferramentas")
    if not carrinho or carrinho.lower().startswith("carrinho vazio"):
        return ""

    linhas = []
    for linha in carrinho.splitlines():
        linha = re.sub(r"R\$ (\d+)\.(\d{2})", r"R$ \1,\2", linha.strip())
        if linha.upper().startswith("TOTAL"):
            linha = "*" + linha.replace("TOTAL", "Total", 1) + "*"
        if linha:
            linhas.append(linha)
    return "Anotei ✅\n" + "\n".join(linhas) + "\n\nMais alguma coisa ou posso fechar?"
