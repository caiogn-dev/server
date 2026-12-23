"""A voz do Dex: a resposta do robô vira nota de voz (ElevenLabs) quando o
cliente falou por áudio — e o áudio do Instagram vira texto (Scribe).

22/12, dono: "vamos usar o atendimento de áudio do Dex, via Instagram e
WhatsApp… deixe pronto por enquanto". O robô já ouvia (Whisper na NVIDIA,
23/11); aqui ele passa a falar.

Nasce DESLIGADO, por loja: `Store.metadata['atendimento']['voz'] = 'ligado'`
(e opcionalmente `voz_id` para trocar a voz). Sem `ELEVENLABS_API_KEY` no .env
nada muda, mesmo ligado.

Nunca levanta exceção e nunca perde a resposta: qualquer falha devolve
vazio/False e quem chamou manda o texto como sempre.
"""
import io
import logging
import os
import re
import unicodedata
import uuid
import wave

import requests
from django.conf import settings

from .message_service import MessageService
from .whatsapp_api_service import WhatsAppAPIService

logger = logging.getLogger(__name__)

API = 'https://api.elevenlabs.io/v1'
LIMITE_S = 20
# ~40 s de fala. Mais que isso o cliente não ouve até o fim — vai escrito.
MAX_CARACTERES = 600
#: Fala maior que isso (~12 s) vai ESCRITA: áudio comprido e lido é o que o dono
#: chamou de robotizado (23/12). Acontece quando a IA falha e sobram as regras.
MAX_FALA = 180


# ── Decidir ──────────────────────────────────────────────────────────────

def _atendimento(loja) -> dict:
    return ((getattr(loja, 'metadata', None) or {}).get('atendimento') or {})


def loja_fala(loja) -> bool:
    return _atendimento(loja).get('voz') == 'ligado'


def voz_da_loja(loja) -> str:
    return _atendimento(loja).get('voz_id') or getattr(settings, 'ELEVENLABS_VOZ_DO_DEX', '') or ''


def modelo_da_loja(loja) -> str:
    """Modelo da ElevenLabs desta loja (troca sem recriar container) ou o padrão."""
    return _atendimento(loja).get('voz_modelo') or getattr(settings, 'ELEVENLABS_MODELO', '') or 'eleven_flash_v2_5'


_LINK = re.compile(r'https?://|www\.|\b[\w-]+\.(?:com|br|la|me|ly)\b/?', re.I)
_CODIGO = re.compile(r'\d{20,}|000201')
_ITEM_DE_LISTA = re.compile(r'^\s*(?:[-•*▪]|\d+[.)])\s')


def cabe_em_voz(texto: str) -> bool:
    """Conversa curta cabe; link, PIX, lista e textão vão escritos."""
    t = (texto or '').strip()
    if not t or len(t) > MAX_CARACTERES:
        return False
    if _LINK.search(t) or _CODIGO.search(t):
        return False
    itens = sum(1 for linha in t.splitlines() if _ITEM_DE_LISTA.match(linha))
    return itens < 3


# ── Texto → fala ─────────────────────────────────────────────────────────
# 23/12, dono, ouvindo a 1ª nota de voz: "ficou muito robotizado… não precisa
# falar desse jeito tão certinho… tipo ah hoje é nossa promoção é almôndega,
# ela tá saindo por 30 e 75… é o atendimento no geral". Duas camadas: as
# REGRAS abaixo valem sempre; o JEITO DE FALAR (IA) reescreve por cima, e só
# vale se mantiver os mesmos números.

def _reais(m) -> str:
    inteiro = int(m.group(1).replace('.', ''))
    centavos = int(m.group(2) or 0)
    real = lambda n: f'{n} {"real" if n == 1 else "reais"}'  # noqa: E731
    centavo = lambda n: f'{n} {"centavo" if n == 1 else "centavos"}'  # noqa: E731
    if inteiro and centavos >= 10:
        return f'{inteiro} e {centavos}'          # "30 e 75", como a gente fala
    if inteiro and centavos:
        return f'{real(inteiro)} e {centavo(centavos)}'
    if inteiro:
        return real(inteiro)
    return centavo(centavos) if centavos else '0 reais'


def _sem_emoji(texto: str) -> str:
    # Emoji é So (símbolo); o "tom de pele" é Sk; o ZWJ e o seletor de
    # variação (U+FE0F) são Cf/Mn. A voz leria "rosto sorridente".
    return ''.join(
        c for c in texto
        if unicodedata.category(c) not in ('So', 'Sk', 'Cf', 'Cs') and c != '\ufe0f'
    )


def _plural(n: str, um: str, varios: str) -> str:
    return f'{n} {um if n == "1" else varios}'


def _caixa_alta(m) -> str:
    palavra = m.group(0)
    if palavra == 'PIX':
        return 'pix'
    return palavra.capitalize() if len(palavra) >= 4 else palavra


_PRECO_ANTIGO = [
    # ~R$ 44,99~ (riscado no WhatsApp) e (de R$ 44,99): só o preço que vale.
    (re.compile(r'~[^~\n]*R\$[^~\n]*~'), ''),
    (re.compile(r'\s*\(\s*(?:de|era|antes)?\s*:?\s*R\$\s*[\d.,]+\s*\)', re.I), ''),
    (re.compile(r'\b[Dd]e\s+R\$\s*[\d.,]+\s+(?=por\s+R\$)'), ''),
]
_TROCAS = [
    (re.compile(r'R\$\s*(\d{1,3}(?:\.\d{3})+|\d+)(?:,(\d{2}))?'), _reais),
    (re.compile(r'#\s?(\d+)'), r'número \1'),
    (re.compile(r'(\d+)\s*(?:-|–|a|até)\s*(\d+)\s*min(?:utos?)?\b'), r'\1 a \2 minutos'),
    (re.compile(r'(\d+)\s*min(?:utos?)?\b'), lambda m: _plural(m.group(1), 'minuto', 'minutos')),
    (re.compile(r'\b(\d{1,2})h(\d{2})\b'), r'\1 e \2'),
    (re.compile(r'\b(\d{1,2}):00\b'), lambda m: _plural(m.group(1), 'hora', 'horas')),
    (re.compile(r'\b(\d{1,2}):(\d{2})\b'), r'\1 e \2'),
    (re.compile(r'\b(\d{1,2})\s?h\b'), lambda m: _plural(m.group(1), 'hora', 'horas')),
    (re.compile(r'(\d+)\s?%'), r'\1 por cento'),
    (re.compile(r'(\d+)\s?km\b', re.I), lambda m: _plural(m.group(1), 'quilômetro', 'quilômetros')),
    (re.compile(r'(\d+)\s?kg\b', re.I), lambda m: _plural(m.group(1), 'quilo', 'quilos')),
    (re.compile(r'(\d+)\s?g\b'), lambda m: _plural(m.group(1), 'grama', 'gramas')),
    (re.compile(r'(\d+)\s?ml\b', re.I), lambda m: _plural(m.group(1), 'mililitro', 'mililitros')),
    (re.compile(r'(\d+)(?:L|\s?litros?)\b'), lambda m: _plural(m.group(1), 'litro', 'litros')),
    (re.compile(r'\bc/\s*'), 'com '),
    (re.compile(r'\bs/\s*'), 'sem '),
    (re.compile(r'\bp/\s*'), 'pra '),
    (re.compile(r'\bvc\b'), 'você'),
    (re.compile(r'\bVc\b'), 'Você'),
]
# Tom de formulário → tom de conversa.
_CONVERSA = [
    (re.compile(r'\bDeseja\b'), 'Quer'),
    (re.compile(r'\bdeseja\b'), 'quer'),
    (re.compile(r'\b([Vv])ocê gostaria de\b'), r'\1ocê quer'),
    (re.compile(r'\bGostaria de\b'), 'Quer'),
    (re.compile(r'\bgostaria de\b'), 'quer'),
    (re.compile(r'\bincluir(?= n[oa] (?:seu |sua )?pedido)'), 'colocar'),
    (re.compile(r'\bEstá\b'), 'Tá'),
    (re.compile(r'\bestá\b'), 'tá'),
    (re.compile(r'\bPara\b'), 'Pra'),
    (re.compile(r'\bpara\b'), 'pra'),
    (re.compile(r'\b([Pp])ra os\b'), r'\1ros'),
    (re.compile(r'\b([Pp])ra o\b'), r'\1ro'),
    (re.compile(r'\b([Pp])ra as\b'), r'\1ras'),
    (re.compile(r'\b([Pp])ra a\b'), r'\1ra'),
]
_ITEM = re.compile(r'^\s*(?:[-•▪*]|\d+[.)])\s+')


def texto_falado(texto: str) -> str:
    """Regras fixas de fala: o que a voz lê tem que soar como gente falando."""
    t = (texto or '').replace('\u00a0', ' ')
    for padrao, troca in _PRECO_ANTIGO + _TROCAS:
        t = padrao.sub(troca, t)
    t = _sem_emoji(t)

    # Cada linha vira uma frase; marcador de item sai.
    linhas = [_ITEM.sub('', linha).strip() for linha in t.splitlines()]
    linhas = [linha for linha in linhas if linha]
    frases = [
        linha if (i == len(linhas) - 1 or linha[-1] in '.!?,;:…') else linha + '.'
        for i, linha in enumerate(linhas)
    ]
    t = ' '.join(frases)

    t = re.sub(r'[*_~`]', '', t)                      # *negrito* _itálico_ ~riscado~ `mono`
    t = re.sub(r'\s*\(([^()]*)\)', r', \1,', t)       # (detalhe) → pausa
    t = re.sub(r':\s+', ', ', t)                       # "Previsão: 40" → pausa
    t = re.sub(r'\b[A-ZÀ-Ý]{2,}\b', _caixa_alta, t)    # SALADA CAESAR não é soletrada
    for padrao, troca in _CONVERSA:
        t = padrao.sub(troca, t)

    t = re.sub(r'[ \t]+', ' ', t)
    t = re.sub(r'\s+([.,!?;])', r'\1', t)
    t = re.sub(r',\s*([.!?])', r'\1', t)
    t = re.sub(r',(?:\s*,)+', ',', t)
    t = re.sub(r'([.!?])\s*\.', r'\1', t)
    t = re.sub(r'^[\s,]+|[\s,]+$', '', t)
    return t


# ── Jeito de falar (IA) ──────────────────────────────────────────────────

URL_DA_IA = 'https://integrate.api.nvidia.com/v1/chat/completions'
MODELO_DA_FALA = 'nvidia/nemotron-3.5-super-vl-120b-a12b'   # o mesmo dos atendentes
LIMITE_DA_FALA_S = 8

REGRAS_DE_FALA = """Você é o Dex, atendente de uma loja de comida com delivery em Palmas (TO), mandando um
ÁUDIO no WhatsApp. Transforme a resposta escrita abaixo no que você FALARIA nesse áudio.
Não leia o texto: conte o essencial, curto, com simpatia e energia, como uma pessoa
carismática fala com o cliente. Vale pra qualquer assunto: pedido, entrega, endereço,
horário, pagamento, cardápio, promoção, dúvida, agradecimento.

Regras:
1. CURTO: áudio de no máximo uns 10 segundos (umas 25 palavras), bem menos que o escrito.
   Corte enrolação, formalidade, repetição e explicação que o cliente não pediu.
2. Lista de produtos vira resumo falado: agrupe pelo tipo e use o nome curto que a gente
   fala no balcão. Tire tamanho, volume, peso, embalagem e marca completa
   ("Coca-Cola Zero 350ml" vira "Coca Zero"; "Guaraná Antarctica Zero lata" vira "Guaraná Zero").
   Preço igual pra vários itens vira um preço só. Se cada item tem o seu preço, NÃO fale
   o preço de cada um: no máximo diga "a partir de" o menor. Lista grande (mais de 4
   itens): fale uns 3 e diga que tem mais no cardápio.
3. Números que importam ficam iguais, em algarismos: total, taxa de entrega, prazo,
   horário, número do pedido, quantidade, e o preço quando é de um item só. Dinheiro já vem como se fala ("30 e 75", "8 reais"):
   não troque. Nunca invente número.
4. Não invente nada: nem produto, nem promessa, nem oferta, nem pergunta que não estava lá.
   Se o escrito faz uma pergunta ao cliente, ela fica, curtinha, no fim.
5. Fale como gente: "a gente", "tá", "pra", "rapidinho", "beleza" quando couber. Comece
   direto, ou com "Oi!" ou "Ah," de vez em quando. Nada de "Tá,", "Então,", "Opa", "Bom,"
   nem duas muletas juntas. Se o escrito cumprimenta ("Bom dia", "Boa tarde", "Boa noite"),
   mantenha o mesmo cumprimento.
6. Nada de lista, tópicos, parênteses, dois-pontos, asteriscos, emoji ou link.
7. Responda só com a fala, sem aspas e sem explicar.

Exemplos:
Escrito: Temos Coca-Cola 350 mililitros, Coca-Cola Zero 350 mililitros, Schweppes 350 mililitros e Guaraná Antarctica Zero lata 350 mililitros, todas a 10 reais, menos o Guaraná, que sai 9 reais.
Falado: Tem refri lata, Coca, Coca Zero, Schweppes e Guaraná Zero. Tudo 10 reais, só o Guaraná que é 9.

Escrito: Temos a Caesar por 32 e 90, a Caprese por 35 reais e a Tropical por 29 e 90. Qual você prefere?
Falado: Tem Caesar, Caprese e Tropical, a partir de 29 e 90. Qual vai ser?

Escrito: Nossas saladas, Caesar 32 e 90, Caprese 35 reais, Tropical 29 e 90, Grega 38 reais, Oriental 41 e 90 e Mediterrânea 44 e 90.
Falado: Tem várias! Caesar, Caprese, Tropical e mais umas no cardápio, a partir de 29 e 90.

Escrito: O código pix é gerado quando você fecha o pedido aqui no WhatsApp. Se você já tem um pedido pendente, posso consultar o status do pagamento e te passar o código. Quer que eu verifique?
Falado: O pix sai quando você fecha o pedido aqui. Se já tem pedido aberto, eu vejo pra você. Quer que eu olhe?

Escrito: Bom dia! Hoje tem Almôndega Premium em promoção, 30 e 75. Quer colocar no seu pedido?
Falado: Bom dia! Hoje a promoção é a Almôndega Premium, tá saindo por 30 e 75! Quer que eu coloque pra você?

Escrito: Seu pedido número 1234 foi confirmado! Previsão de entrega, 40 a 50 minutos.
Falado: Pedido 1234 confirmado! Chega aí em uns 40 a 50 minutos.

Escrito: Pra calcular a taxa de entrega, por favor, envie sua localização ou o endereço completo.
Falado: Me manda sua localização ou o endereço que eu já calculo a entrega.

Escrito: A taxa de entrega pro seu endereço fica 8 reais e o total fica 47 e 90.
Falado: A entrega fica 8 reais, e o total dá 47 e 90.

Escrito: Oi! Que bom que entrou em contato. O que você quer saber, tem algum prato em mente, ou prefere dar uma olhada no cardápio?
Falado: Oi! Já sabe o que vai querer, ou quer dar uma olhada no cardápio?

Escrito: Obrigado pela preferência! Qualquer dúvida, estamos à disposição.
Falado: Brigadão! Precisando, é só chamar, tá?"""

_NUMERO = re.compile(r'\d+')
_TAMANHO = re.compile(r'(\d+)\s+(?:mililitros?|litros?|gramas?|quilos?)\b')
_DINHEIRO_FALADO = re.compile(r'\b\d+ e \d+\b|\b\d+ (?:reais|real|centavos)\b')
#: Numa lista de preços, estes não podem sumir da fala.
_OBRIGATORIOS_NA_LISTA = (
    re.compile(r'número (\d+)'),
    re.compile(r'total\D{0,15}?(\d+)(?: e (\d+))?', re.I),
    re.compile(r'(\d+)(?: a (\d+))? minutos?'),
    re.compile(r'(\d+)(?: e (\d+))? horas?'),
)


def _numeros_obrigatorios(base: str) -> set:
    """Números que a fala tem que manter.

    Dono, 23/12: "FICA LONGO DEMAIS, FALANDO OS PREÇOS DE TODAS AS SALADAS". Com
    3 preços ou mais é lista: os preços podem sumir ("a partir de 24 e 99"); total,
    número do pedido, prazo e horário, não. Tamanho ("350ml") sempre pode sumir.
    """
    numeros = set(_NUMERO.findall(base)) - set(_TAMANHO.findall(base))
    if len(_DINHEIRO_FALADO.findall(base)) < 3:
        return numeros
    obrigatorios = set()
    for regra in _OBRIGATORIOS_NA_LISTA:
        for m in regra.finditer(base):
            obrigatorios.update(g for g in m.groups() if g)
    return obrigatorios
# "tá?", "beleza?" no fim de frase é jeito de falar, não pergunta ao cliente.
_ROSCA = re.compile(r'\b(?:tá bom|tá|beleza|viu|ok|certo|né)\?', re.I)
_ULTIMA_PERGUNTA = re.compile(r'(?:(?<=[.!?])|^)\s*[^.!?]+\?\s*$')
_MULETA_NO_INICIO = re.compile(r'^(?:(?:Tá|Ta|Opa|Bom|Certo|Beleza)\s*[,.!…]+\s*)+')


def _perguntas(texto: str) -> int:
    return _ROSCA.sub('.', texto).count('?')


def _sem_muleta_no_inicio(fala: str) -> str:
    """"Tá, então, a gente tem…" (teste da Wanny, 23/12) → "Então, a gente tem…"."""
    resto = _MULETA_NO_INICIO.sub('', fala, count=1)
    if not resto or resto == fala:
        return fala
    return resto[0].upper() + resto[1:]


_ITEM_FALADO = r'(?:(?! e )[^,.!?]){2,40}?'
# 6 pedaços ou mais: a abertura ("Tem refri lata") costuma vir colada no 1º.
_LISTA_LONGA = re.compile(
    rf'(?P<tres>{_ITEM_FALADO}, {_ITEM_FALADO}, {_ITEM_FALADO})(?:, {_ITEM_FALADO}){{2,}} e {_ITEM_FALADO}(?=[,.!?]|$)'
)


def _lista_curta(fala: str) -> str:
    """Lista falada longa (6 pedaços ou mais) vira 3 + "e mais umas no cardápio".

    Dono, 23/12: "FICA LONGO DEMAIS". A IA não obedece "fale uns 3" e cita as 7
    saladas; com 4 ou menos ("Coca, Coca Zero, Schweppes e Guaraná Zero") fica.
    """
    return _LISTA_LONGA.sub(lambda m: f"{m.group('tres')} e mais umas no cardápio", fala)


def _sem_pergunta_inventada(base: str, fala: str) -> str:
    """Pergunta que a IA pôs no FIM e o original não fazia sai; o resto fica.

    Teste da Wanny, 23/12: a lista de bebidas virou áudio terminando em "Quer que
    eu coloque alguma no seu pedido?" — oferta que a resposta escrita não fez.
    Pergunta inventada no meio não dá para cortar: `_fala_nao_confere` recusa.
    """
    while _perguntas(fala) > _perguntas(base):
        m = _ULTIMA_PERGUNTA.search(fala)
        if not m or not _perguntas(m.group(0)):
            break
        fala = fala[:m.start()].rstrip()
    return fala


def _fala_nao_confere(base: str, fala: str) -> str:
    """Motivo para recusar a fala da IA ('' = confere)."""
    if not fala:
        return 'vazia'
    if _LINK.search(fala):
        return 'link'
    if len(fala) > max(len(base) * 1.15, len(base) + 30):
        return 'longa'
    na_fala = set(_NUMERO.findall(fala))
    if not na_fala <= set(_NUMERO.findall(base)):
        return 'número inventado'
    if not _numeros_obrigatorios(base) <= na_fala:
        return 'número sumido'
    if _perguntas(fala) > _perguntas(base):
        return 'pergunta'
    return ''


def jeito_de_falar(texto: str) -> str:
    """A fala do Dex: reescrita pela IA como áudio de WhatsApp, ou só as regras."""
    base = texto_falado(texto)
    chave = getattr(settings, 'NVIDIA_API_KEY', '') or ''
    if not chave or not base:
        return base
    try:
        r = requests.post(
            URL_DA_IA,
            timeout=LIMITE_DA_FALA_S,
            headers={'Authorization': f'Bearer {chave}'},
            json={
                'model': os.environ.get('NVIDIA_FALA_MODEL') or MODELO_DA_FALA,
                'max_tokens': 400,
                'temperature': 0.5,
                'chat_template_kwargs': {'enable_thinking': False},
                'messages': [
                    {'role': 'system', 'content': REGRAS_DE_FALA},
                    {'role': 'user', 'content': base},
                ],
            },
        )
        if not r.ok:
            logger.warning('[voz_do_dex] IA da fala respondeu HTTP %s; vai pelas regras', r.status_code)
            return base
        bruto = (r.json()['choices'][0]['message'].get('content') or '').strip()
    except Exception as exc:  # noqa: BLE001 — IA fora/lenta: as regras bastam
        logger.warning('[voz_do_dex] IA da fala falhou (%s); vai pelas regras', exc)
        return base

    fala = texto_falado(bruto.strip('"“”\'').strip())
    fala = _lista_curta(_sem_pergunta_inventada(base, _sem_muleta_no_inicio(fala)))
    motivo = _fala_nao_confere(base, fala)
    if motivo:
        logger.info('[voz_do_dex] fala da IA recusada (%s); vai pelas regras', motivo)
        return base
    return fala


# ── Voz ──────────────────────────────────────────────────────────────────

def _ajuste_da_voz(modelo: str) -> dict:
    """Menos engessada que o padrão (estabilidade 0,5, estilo 0)."""
    if modelo.startswith('eleven_v3'):
        # O v3 só aceita estabilidade 0 / 0,5 / 1 (criativa / natural / firme).
        return {'stability': 0.5, 'similarity_boost': 0.8, 'use_speaker_boost': True, 'speed': 1.08}
    # speed 1,08: o dono achou a fala "travada" (23/12).
    return {'stability': 0.4, 'similarity_boost': 0.8, 'style': 0.25, 'use_speaker_boost': True, 'speed': 1.08}


def falar(texto: str, voz: str = '', formato: str = 'ogg', modelo: str = '') -> bytes:
    """Nota de voz: OGG/Opus (WhatsApp) ou WAV (Instagram). Vazio se falhar."""
    chave = getattr(settings, 'ELEVENLABS_API_KEY', '') or ''
    voz = voz or getattr(settings, 'ELEVENLABS_VOZ_DO_DEX', '') or ''
    falado = texto_falado(texto)
    if not chave or not voz or not falado:
        return b''

    modelo = modelo or getattr(settings, 'ELEVENLABS_MODELO', '') or 'eleven_flash_v2_5'
    corpo = {'text': falado, 'model_id': modelo, 'voice_settings': _ajuste_da_voz(modelo)}
    # Só os modelos v2.5 aceitam forçar o idioma; os outros respondem erro.
    if 'v2_5' in modelo:
        corpo['language_code'] = 'pt'
    saida = 'opus_48000_64' if formato == 'ogg' else 'pcm_24000'
    try:
        r = requests.post(
            f'{API}/text-to-speech/{voz}',
            params={'output_format': saida},
            headers={'xi-api-key': chave, 'Content-Type': 'application/json'},
            json=corpo,
            timeout=LIMITE_S,
        )
        r.raise_for_status()
    except Exception as exc:
        logger.warning('[voz_do_dex] ElevenLabs falhou: %s', exc)
        return b''

    dados = r.content or b''
    if formato == 'ogg':
        # O WhatsApp só toca nota de voz em OGG/Opus; outra coisa é recusada.
        if not dados.startswith(b'OggS'):
            logger.warning('[voz_do_dex] resposta não é OGG (%r…)', dados[:8])
            return b''
        return dados
    if not dados:
        return b''
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(dados)
    return buf.getvalue()


# ── Fala → texto (Instagram; reserva do Whisper) ─────────────────────────

def ouvir(conteudo: bytes, nome: str = 'audio.mp4') -> str:
    chave = getattr(settings, 'ELEVENLABS_API_KEY', '') or ''
    if not chave or not conteudo:
        return ''
    try:
        r = requests.post(
            f'{API}/speech-to-text',
            headers={'xi-api-key': chave},
            files={'file': (nome, conteudo)},
            data={
                'model_id': getattr(settings, 'ELEVENLABS_MODELO_STT', '') or 'scribe_v1',
                'language_code': 'por',
            },
            timeout=LIMITE_S,
        )
        r.raise_for_status()
        return ((r.json() or {}).get('text') or '').strip()
    except Exception as exc:
        logger.warning('[voz_do_dex] Scribe falhou: %s', exc)
        return ''


# ── Arquivo ──────────────────────────────────────────────────────────────

def _publicar(audio: bytes, pasta: str, extensao: str) -> str:
    """Guarda o áudio na mídia pública e devolve a URL absoluta."""
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage
    from apps.core.utils import build_absolute_media_url

    caminho = default_storage.save(f'{pasta}/dex/{uuid.uuid4().hex}.{extensao}', ContentFile(audio))
    return build_absolute_media_url(default_storage.url(caminho))


def _baixar(url: str) -> bytes:
    r = requests.get(url, timeout=LIMITE_S)
    r.raise_for_status()
    return r.content or b''


# ── WhatsApp ─────────────────────────────────────────────────────────────

def _guardar_para_o_inbox(mensagem, audio: bytes) -> None:
    """O painel toca o que o Dex falou. Melhor esforço: a nota já saiu."""
    try:
        url = _publicar(audio, 'whatsapp', 'ogg')
        conteudo = dict(mensagem.content or {})
        conteudo.update({'media_url': url, 'mime_type': 'audio/ogg', 'voz_do_dex': True})
        mensagem.content = conteudo
        mensagem.media_url = url
        mensagem.media_mime_type = 'audio/ogg'
        mensagem.save(update_fields=['content', 'media_url', 'media_mime_type', 'updated_at'])
    except Exception:
        logger.warning('[voz_do_dex] áudio enviado, mas não guardado para o inbox', exc_info=True)


def _loja_da_conta(conta):
    """A conta do WhatsApp não tem `.store`: a loja fica no perfil da empresa.
    Sem perfil (o reverso do 1-para-1 levanta AttributeError), não há loja."""
    perfil = getattr(conta, 'company_profile', None)
    return getattr(perfil, 'store', None)


def responder_em_voz(account_id: str, to: str, texto: str, reply_to: str, metadata: dict) -> bool:
    """True se a resposta saiu em nota de voz; False = mande o texto."""
    try:
        from ..models import Message

        if not reply_to or not cabe_em_voz(texto):
            return False
        entrada = Message.objects.filter(
            account_id=account_id, whatsapp_message_id=reply_to,
        ).select_related('account').first()
        if entrada is None or entrada.message_type != 'audio':
            return False
        loja = _loja_da_conta(entrada.account)
        if not loja_fala(loja):
            return False

        fala = jeito_de_falar(texto)
        if len(fala) > MAX_FALA:
            return False
        audio = falar(fala, voz_da_loja(loja), modelo=modelo_da_loja(loja))
        if not audio:
            return False
        media_id = (WhatsAppAPIService(entrada.account).upload_media(audio, 'audio/ogg', 'dex.ogg') or {}).get('id')
        if not media_id:
            return False
        mensagem = MessageService().send_audio(
            account_id=account_id,
            to=to,
            audio_id=media_id,
            reply_to=reply_to,
            metadata={**(metadata or {}), 'voz_do_dex': True},
            voice=True,
            text_body=fala,
        )
    except Exception:
        logger.warning('[voz_do_dex] não deu para falar; vai escrito (reply_to=%s)', reply_to, exc_info=True)
        return False

    _guardar_para_o_inbox(mensagem, audio)
    return True


# ── Instagram ────────────────────────────────────────────────────────────
# A conta do Instagram só tem `user`; a loja é a dele — só quando é UMA. Dono
# de duas lojas com uma conta só: não dá para saber qual voz, vai escrito.

def loja_do_instagram(conta):
    try:
        from django.db.models import Q
        from apps.stores.models import Store

        usuario = getattr(conta, 'user', None)
        if usuario is None:
            return None
        lojas = list(Store.objects.filter(Q(owner=usuario) | Q(staff=usuario)).distinct()[:2])
        return lojas[0] if len(lojas) == 1 else None
    except Exception:
        logger.warning('[voz_do_dex] loja da conta do Instagram não encontrada', exc_info=True)
        return None


def transcrever_do_instagram(mensagem) -> str:
    """O que o cliente disse no áudio do Direct; vazio se não deu."""
    url = getattr(mensagem, 'media_url', '') or ''
    if not url:
        return ''
    try:
        conteudo = _baixar(url)
    except Exception as exc:
        logger.warning('[voz_do_dex] áudio do Instagram não baixou: %s', exc)
        return ''
    return ouvir(conteudo, 'audio.mp4')


def responder_em_voz_no_instagram(direct_service, conversation_id: str, conta, texto: str) -> bool:
    """True se a resposta saiu em áudio no Direct; False = mande o texto."""
    try:
        if not cabe_em_voz(texto):
            return False
        loja = loja_do_instagram(conta)
        if not loja_fala(loja):
            return False
        # O Direct aceita WAV como anexo de áudio; OGG não.
        fala = jeito_de_falar(texto)
        if len(fala) > MAX_FALA:
            return False
        audio = falar(fala, voz_da_loja(loja), formato='wav', modelo=modelo_da_loja(loja))
        if not audio:
            return False
        direct_service.send_voice_message(conversation_id, _publicar(audio, 'instagram', 'wav'))
        return True
    except Exception:
        logger.warning('[voz_do_dex] Direct não falou; vai escrito (conversa=%s)', conversation_id, exc_info=True)
        return False
