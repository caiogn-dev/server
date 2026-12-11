"""Resgate do cupom da roleta pelo WhatsApp (11/12).

O botão "Guardar meu cupom no WhatsApp" do cardápio abre a conversa com
"Quero meu cupom RODA-XXXXX". É o cliente escrever que abre a janela de 24 h;
aqui o bot confirma o cupom e manda o link do cardápio. Só responde a cupom
da roleta da própria loja ou de loja do mesmo grupo de marcas.
"""
import logging
import re
from typing import Any, Dict

from django.utils import timezone

from .base import HandlerResult, IntentHandler

logger = logging.getLogger(__name__)

CODIGO = re.compile(r'\broda-[a-hj-np-z2-9]{5}\b', re.IGNORECASE)


class RoletaCupomHandler(IntentHandler):

    def handle(self, intent_data: Dict[str, Any]) -> HandlerResult:
        from apps.core.utils import phone_variants
        from apps.entregas.services.grupo import lojas_do_grupo
        from apps.stores.models import StoreCoupon
        from apps.stores.services.links_da_vitrine import link_da_vitrine
        from apps.stores.services.roleta_giro import resumo_do_cupom

        achado = CODIGO.search(intent_data.get('original_message') or '')
        if not achado or not self.store:
            return HandlerResult(requires_llm=True)
        cupom = (StoreCoupon.objects
                 .filter(store__in=lojas_do_grupo(self.store), code__iexact=achado.group(0),
                         metadata__origem='roleta')
                 .select_related('store').first())
        if cupom is None:
            return HandlerResult(requires_llm=True)

        quem_escreve = set(phone_variants(self.conversation.phone_number or ''))
        if not quem_escreve & set(phone_variants(cupom.telefone_do_cupom)):
            return HandlerResult(response_text='Esse cupom é de outro número.')
        if cupom.usage_limit and cupom.used_count >= cupom.usage_limit:
            return HandlerResult(response_text='Esse cupom já foi usado.')
        if not cupom.is_active or cupom.valid_until <= timezone.now():
            return HandlerResult(response_text='Esse cupom venceu.')

        ate = timezone.localtime(cupom.valid_until)
        logger.info('[RoletaCupomHandler] cupom %s confirmado para a conversa %s', cupom.code, self.conversation.pk)
        return HandlerResult(response_text=(
            f'Cupom {cupom.code} guardado ✅\n{resumo_do_cupom(cupom)}, vale até {ate:%d/%m}.\n'
            f'Peça aqui: {link_da_vitrine(cupom.store)}'
        ))
