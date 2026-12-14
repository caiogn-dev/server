"""Foto do cliente → produto do cardápio, por um modelo de visão na NVIDIA (14/12).

Nair mandou a foto da Basic Lombo e "Quero esse"; o robô não via imagem e se
perdeu. Medido em 14/12 com as fotos reais da conversa dela, na chave NVIDIA
da plataforma (Gemma 3 e Cosmos dão 404 nesta conta):
- nvidia/nemotron-3.5-super-vl-120b-a12b, raciocínio desligado: "Basic Lombo"
  em 2,1 s; comprovante Pix e duas fotos sem produto → "NENHUM" (~1,9 s).
- com raciocínio ligado e poucos tokens, a resposta vem vazia (tudo vai para
  o raciocínio) — por isso `enable_thinking: False`.

O modelo escolhe DA LISTA do cardápio da loja e a resposta é conferida contra
ela: nome que não está no cardápio não vale. Nunca levanta exceção: sem chave,
NVIDIA fora ou lenta, devolve '' e a foto segue como antes (inbox, comprovante,
equipe).
"""
import base64
import logging
import os
import re
import unicodedata

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

URL = 'https://integrate.api.nvidia.com/v1/chat/completions'
MODELO_PADRAO = 'nvidia/nemotron-3.5-super-vl-120b-a12b'
LIMITE_S = 12
#: Acima disto a NVIDIA recusa imagem embutida; foto de WhatsApp é bem menor,
#: mas um print grande reduz antes de mandar.
MAX_BYTES = 170_000

#: Até 3: o cartaz "Quinta do Frangô" (21/10) mostra Queridinha E Especial
#: Filé de Frango — com um nome só, o robô escolheria por ela.
MAX_PRODUTOS = 3

PERGUNTA = (
    'Esta foto foi enviada por um cliente no WhatsApp de um restaurante. '
    'Quais produtos do cardápio abaixo aparecem na foto? Responda SÓ com os nomes exatos da lista, '
    'um por linha, ou NENHUM se não der para saber.\n\nCardápio:\n{lista}'
)


def _normal(texto: str) -> str:
    texto = unicodedata.normalize('NFKD', (texto or '').casefold())
    texto = ''.join(c for c in texto if not unicodedata.combining(c))
    return ' '.join(re.sub(r'[^\w\s]', ' ', texto).split())


def nomes_do_cardapio(store) -> list:
    """Nomes do que a loja vende agora (sem ingrediente avulso)."""
    if store is None:
        return []
    from apps.stores.models import StoreProduct
    try:
        return list(
            StoreProduct.disponiveis(store)
            .exclude(tags__contains=['ingrediente'])
            .values_list('name', flat=True)[:200]
        )
    except Exception as exc:  # noqa: BLE001 — sem cardápio, só não lê a foto
        logger.warning('[foto] cardápio indisponível: %s', exc)
        return []


def _menor(conteudo: bytes) -> tuple:
    """(bytes, mime) dentro do limite — reduz para JPEG se a foto for grande."""
    if len(conteudo) <= MAX_BYTES:
        return conteudo, None
    try:
        from io import BytesIO

        from PIL import Image

        imagem = Image.open(BytesIO(conteudo)).convert('RGB')
        for lado in (1280, 1024, 800, 640):
            imagem.thumbnail((lado, lado))
            saida = BytesIO()
            imagem.save(saida, format='JPEG', quality=80)
            if saida.tell() <= MAX_BYTES:
                return saida.getvalue(), 'image/jpeg'
    except Exception as exc:  # noqa: BLE001
        logger.warning('[foto] não consegui reduzir a imagem: %s', exc)
    return b'', None


def produtos_na_foto(conteudo: bytes, mime: str, nomes: list) -> list:
    """Produtos do cardápio (com o nome como está lá) que aparecem na foto, ou []."""
    if not conteudo or not nomes:
        return []
    chave = getattr(settings, 'NVIDIA_API_KEY', '') or ''
    if not chave:
        return []

    conteudo, mime_reduzido = _menor(conteudo)
    if not conteudo:
        return []
    mime = mime_reduzido or (mime or 'image/jpeg').split(';')[0].strip() or 'image/jpeg'
    imagem = 'data:%s;base64,%s' % (mime, base64.b64encode(conteudo).decode())
    lista = '\n'.join(f'- {n}' for n in nomes)

    try:
        resposta = requests.post(
            URL,
            timeout=LIMITE_S,
            headers={'Authorization': f'Bearer {chave}'},
            json={
                'model': os.environ.get('NVIDIA_VISION_MODEL') or MODELO_PADRAO,
                'max_tokens': 60,
                'temperature': 0,
                'chat_template_kwargs': {'enable_thinking': False},
                'messages': [{'role': 'user', 'content': [
                    {'type': 'text', 'text': PERGUNTA.format(lista=lista)},
                    {'type': 'image_url', 'image_url': {'url': imagem}},
                ]}],
            },
        )
        if not resposta.ok:
            logger.warning('[foto] NVIDIA respondeu HTTP %s', resposta.status_code)
            return []
        texto = (resposta.json()['choices'][0]['message'].get('content') or '').strip()
    except Exception as exc:  # noqa: BLE001 — NVIDIA fora / timeout / formato
        logger.warning('[foto] leitura falhou: %s', exc)
        return []

    do_cardapio = {_normal(n): n for n in nomes}
    achados = []
    for pedaco in re.split(r'[\n,;]+', texto):
        nome = do_cardapio.get(_normal(pedaco))
        if nome and nome not in achados:
            achados.append(nome)
        elif _normal(pedaco) not in ('', 'nenhum'):
            logger.info('[foto] modelo respondeu fora do cardápio: %r', pedaco[:60])
    return achados[:MAX_PRODUTOS]
