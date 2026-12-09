"""Busca de pedidos pelo jeito que o lojista escreve o cliente (Histórico, 09/12).

Casos reais que voltavam vazios: "marinete" (gravado "Marinette"), "marines"
("Marinês"), "maria silva" ("Maria das Graças Silva") e "raylane" (o nome só
existia no WhatsApp; o pedido estava como "Ray").

Comparação dos dois lados na mesma forma: sem acento, minúscula e sem letra
repetida em seguida. Cada palavra digitada precisa aparecer no nome (qualquer
ordem). Telefone por dígitos. Nome do contato do WhatsApp da loja leva aos
pedidos daquele telefone.
"""
import re
import unicodedata

from django.db.models import CharField, F, Func, Q, Value
from django.db.models.functions import Lower

_COM_ACENTO = 'ÁÀÂÃÄÉÈÊËÍÌÎÏÓÒÔÕÖÚÙÛÜÇÑáàâãäéèêëíìîïóòôõöúùûüçñ'
_SEM_ACENTO = 'AAAAAEEEEIIIIOOOOOUUUUCNaaaaaeeeeiiiiooooouuuucn'


def forma(texto: str) -> str:
    """Sem acento, minúscula, sem letra repetida em seguida ("Marinête" → "marinete")."""
    sem_acento = ''.join(c for c in unicodedata.normalize('NFKD', texto) if not unicodedata.combining(c))
    return re.sub(r'(.)\1+', r'\1', sem_acento.lower())


def _forma_sql(campo: str) -> Func:
    # translate antes do lower: lower() não mexe em letra acentuada em todo locale.
    sem_acento = Lower(Func(F(campo), Value(_COM_ACENTO), Value(_SEM_ACENTO), function='translate',
                            output_field=CharField()))
    return Func(sem_acento, Value(r'(.)\1+'), Value(r'\1'), Value('g'), function='regexp_replace',
                output_field=CharField())


def _digitos_sql(campo: str) -> Func:
    return Func(F(campo), Value(r'[^0-9]'), Value(''), Value('g'), function='regexp_replace',
                output_field=CharField())


def _sufixo(digitos: str) -> str:
    """DDD + número: o 55 do país vem ou não, conforme quem gravou."""
    return digitos[-11:] if len(digitos) >= 11 else digitos


def filtrar_busca(qs, termo: str):
    """Pedidos de `qs` que casam com o que o lojista digitou."""
    termo = (termo or '').strip()
    if not termo:
        return qs
    from apps.conversations.models import Conversation
    from apps.stores.models import Store

    palavras = [forma(p) for p in termo.split() if forma(p)]
    digitos = re.sub(r'\D', '', termo)

    casa = Q(order_number__icontains=termo) | Q(customer_email__icontains=termo)
    if palavras:
        nome = Q()
        for palavra in palavras:
            nome &= Q(_busca_nome__contains=palavra)
        casa |= nome
    if len(digitos) >= 4:
        casa |= Q(_busca_tel__contains=_sufixo(digitos))
    if palavras:
        # O nome que o lojista conhece pode estar só no WhatsApp da loja (contato).
        contas = Store.objects.filter(pk__in=qs.values('store_id')).exclude(
            whatsapp_account__isnull=True).values('whatsapp_account_id')
        contatos = Conversation.objects.filter(account_id__in=contas).annotate(_nome=_forma_sql('contact_name'))
        for palavra in palavras:
            contatos = contatos.filter(_nome__contains=palavra)
        telefones = {_sufixo(re.sub(r'\D', '', t)) for t in contatos.values_list('phone_number', flat=True)[:50]}
        telefones.discard('')
        if telefones:
            casa |= Q(_busca_tel_sufixo__in=telefones)

    return (qs.annotate(_busca_nome=_forma_sql('customer_name'), _busca_tel=_digitos_sql('customer_phone'))
            .annotate(_busca_tel_sufixo=Func(F('_busca_tel'), Value(11), function='right',
                                             output_field=CharField()))
            .filter(casa))
