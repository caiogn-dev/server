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


# ── Decidir ──────────────────────────────────────────────────────────────

def _atendimento(loja) -> dict:
    return ((getattr(loja, 'metadata', None) or {}).get('atendimento') or {})


def loja_fala(loja) -> bool:
    return _atendimento(loja).get('voz') == 'ligado'


def voz_da_loja(loja) -> str:
    return _atendimento(loja).get('voz_id') or getattr(settings, 'ELEVENLABS_VOZ_DO_DEX', '') or ''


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

def _reais(m) -> str:
    inteiro = int(m.group(1).replace('.', ''))
    centavos = int(m.group(2) or 0)
    partes = []
    if inteiro:
        partes.append(f'{inteiro} {"real" if inteiro == 1 else "reais"}')
    if centavos:
        partes.append(f'{centavos} {"centavo" if centavos == 1 else "centavos"}')
    return ' e '.join(partes) or '0 reais'


def _sem_emoji(texto: str) -> str:
    # Emoji é So (símbolo); o "tom de pele" é Sk; o ZWJ e o seletor de
    # variação (U+FE0F) são Cf/Mn. A voz leria "rosto sorridente".
    return ''.join(
        c for c in texto
        if unicodedata.category(c) not in ('So', 'Sk', 'Cf', 'Cs') and c != '\ufe0f'
    )


def texto_falado(texto: str) -> str:
    t = (texto or '').replace('\u00a0', ' ')
    t = re.sub(r'R\$\s*(\d{1,3}(?:\.\d{3})+|\d+)(?:,(\d{2}))?', _reais, t)
    t = _sem_emoji(t)
    # Marcação do WhatsApp (*negrito*, _itálico_, ~riscado~, `mono`).
    t = re.sub(r'[*_~`]', '', t)
    t = re.sub(r'[ \t]+', ' ', t)
    t = re.sub(r' +([.,!?])', r'\1', t)
    return t.strip()


def falar(texto: str, voz: str = '', formato: str = 'ogg') -> bytes:
    """Nota de voz: OGG/Opus (WhatsApp) ou WAV (Instagram). Vazio se falhar."""
    chave = getattr(settings, 'ELEVENLABS_API_KEY', '') or ''
    voz = voz or getattr(settings, 'ELEVENLABS_VOZ_DO_DEX', '') or ''
    falado = texto_falado(texto)
    if not chave or not voz or not falado:
        return b''

    modelo = getattr(settings, 'ELEVENLABS_MODELO', '') or 'eleven_flash_v2_5'
    corpo = {'text': falado, 'model_id': modelo}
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

        audio = falar(texto, voz_da_loja(loja))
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
            text_body=texto,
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
        audio = falar(texto, voz_da_loja(loja), formato='wav')
        if not audio:
            return False
        direct_service.send_voice_message(conversation_id, _publicar(audio, 'instagram', 'wav'))
        return True
    except Exception:
        logger.warning('[voz_do_dex] Direct não falou; vai escrito (conversa=%s)', conversation_id, exc_info=True)
        return False
