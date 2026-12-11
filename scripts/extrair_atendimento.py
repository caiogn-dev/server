"""Extrai o atendimento do dono (painel + celular) para estudo — SÓ LEITURA.

Roda dentro do pastita_web:
    docker exec -i pastita_web python manage.py shell < scripts/extrair_atendimento.py
Escreve /tmp/atendimento.json no container (copie para backups-dados e apague).

Quem é quem numa conversa:
- dono pelo painel: metadata.source in (whatsapp_inbox_page, whatsapp_inbox_comando)
- dono pelo celular: eco do app Business (COEX) — content tem from+timestamp
  e metadata vazia (webhook_service._handle_message_echo)
- o resto que sai é o bot/sistema

Nome do contato, telefone, e-mail, CPF e link de pedido saem trocados. Só entram
conversas em que o dono escreveu pelo menos uma vez.
"""
import json
import re
from collections import defaultdict

from django.db.models import Q

from apps.conversations.models import Conversation
from apps.stores.models import Entregador, StoreOrder
from apps.whatsapp.models import Message

PAINEL = ('whatsapp_inbox_page', 'whatsapp_inbox_comando')
TEL = re.compile(r'\+?\d[\d\s().-]{7,}\d')
EMAIL = re.compile(r'\S+@\S+\.\S+')
CPF = re.compile(r'\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b')
LINK_PEDIDO = re.compile(r'https?://\S*/orders/\S+')
MIDIA = {'image': '[foto]', 'audio': '[áudio]', 'video': '[vídeo]', 'document': '[arquivo]',
         'sticker': '[figurinha]', 'location': '[localização]', 'reaction': None, 'revoke': None,
         'unsupported': None}


def fim(numero: str) -> str:
    return re.sub(r'\D', '', numero or '')[-8:]


clientes = defaultdict(int)
for tel in StoreOrder.objects.values_list('customer_phone', flat=True).iterator():
    if fim(tel):
        clientes[fim(tel)] += 1
equipe = {fim(t) for t in Entregador.objects.values_list('telefone', flat=True) if fim(t)}


def eh_dono(m) -> str | None:
    md = m.metadata or {}
    if md.get('source') in PAINEL:
        return 'painel'
    c = m.content if isinstance(m.content, dict) else {}
    if not md and 'from' in c and 'timestamp' in c:
        return 'celular'
    return None


def limpar(texto: str, nomes: list[str]) -> str:
    texto = LINK_PEDIDO.sub('[link do pedido]', texto or '')
    texto = EMAIL.sub('[email]', texto)
    texto = CPF.sub('[cpf]', texto)
    texto = TEL.sub(lambda x: '[tel]' if len(re.sub(r'\D', '', x.group())) >= 10 else x.group(), texto)
    for nome in nomes:
        texto = re.sub(rf'\b{re.escape(nome)}\b', 'Cliente', texto, flags=re.IGNORECASE)
    return texto


com_dono = set(
    Message.objects.filter(direction='outbound')
    .filter(Q(metadata__source__in=PAINEL) | Q(metadata={}, content__has_keys=['from', 'timestamp']))
    .values_list('conversation_id', flat=True).distinct()
)
saida = []
for n, conversa in enumerate(Conversation.objects.filter(pk__in=com_dono).select_related('account').order_by('created_at'), 1):
    final = fim(conversa.phone_number)
    tipo = 'equipe' if final in equipe else ('cliente' if clientes.get(final) else 'outro')
    nomes = [p for p in re.split(r'\W+', conversa.contact_name or '') if len(p) >= 3]
    linhas = []
    for m in conversa.messages.order_by('created_at').only(
            'direction', 'message_type', 'text_body', 'metadata', 'content', 'created_at'):
        if m.message_type in MIDIA and MIDIA[m.message_type] is None:
            continue
        texto = m.text_body or MIDIA.get(m.message_type) or ''
        if not texto:
            continue
        if m.direction == 'inbound':
            quem = 'cliente'
        else:
            canal = eh_dono(m)
            quem = f'dono:{canal}' if canal else 'bot'
        linhas.append({'t': m.created_at.isoformat(timespec='minutes'), 'quem': quem, 'texto': limpar(texto, nomes)[:1500]})
    saida.append({
        'id': f'C{n:04d}', 'loja': conversa.account.name if conversa.account else '', 'tipo': tipo,
        'pedidos': clientes.get(final, 0), 'mensagens': linhas,
    })

with open('/tmp/atendimento.json', 'w') as f:
    json.dump(saida, f, ensure_ascii=False)
print('conversas', len(saida), 'por tipo', {t: sum(1 for c in saida if c['tipo'] == t) for t in ('cliente', 'equipe', 'outro')})
