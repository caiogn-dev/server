"""Catálogo vivo: qual modelo pode ser pedido à NVIDIA NIM hoje.

POR QUE ESTE MÓDULO EXISTE

QUATRO vezes em oito semanas o modelo default do sistema foi aposentado pelo
provedor e o sintoma chegou como degradação silenciosa:

    15/jul/2026  meta/llama-3.1-405b-instruct   saiu do catálogo
    26/ago/2026  meta/llama-3.1-70b-instruct    410 Gone
    01/set/2026  nvidia/nemotron-3-nano-30b-a3b 410 Gone (às 09:00 UTC)
    03/set/2026  openai/gpt-oss-120b            410 Gone (às 08:00 UTC)

Na segunda vez o painel ficou DOIS DIAS estampando "gerado sem IA" enquanto o
erro existia apenas como WARNING no log do container. Ninguém olha WARNING de
container; todo mundo olha a tela. Na terceira o dono percebeu no mesmo dia —
"a IA parece que não tá funcionando" — o que é melhor, mas ainda é o cliente
descobrindo antes do sistema.

POR QUE FILTRAR EM CÓDIGO E NÃO SÓ CORRIGIR O `.env`

O env de produção vive assado dentro da imagem (`docker commit`), e trocá-lo
exige recriar o container — o que, pela regra do deploy da casa, apaga os
`docker cp` anteriores. Enquanto isso `NVIDIA_MODEL_NAME` continua apontando
para a lápide e qualquer caminho que caia no default do env volta a falhar.
Filtrar aqui faz a correção valer mesmo com o env velho no lugar.

POR QUE PERGUNTAR AO PROVEDOR, E NÃO SÓ MANTER UMA LISTA

As três primeiras correções fizeram a mesma coisa: apontar o default para o
próximo nome, à mão. Em 03/set isso cobrou a conta — o substituto escolhido
dois dias antes morreu, e a escada de fallback passou a apontar para uma
lápide. O modelo pedido dava 410 e o substituto TAMBÉM: a IA caiu inteira, e
o padrão só quebrou porque o segundo andar da escada estava podre.

Uma lista fixa de nomes bons é, por construção, uma lista que envelhece. Quem
sabe o que está vivo é o provedor, e ele responde isso em `/v1/models`.

A divisão de trabalho: a ORDEM da preferência é humana e vem de MEDIÇÃO com o
prompt real do painel — velocidade e JSON válido não se adivinham pelo nome.
Quem está morto é o provedor quem diz. Assim a próxima morte vira uma resposta
um pouco pior, escolhida sozinha, em vez de uma tela vazia por dois dias.
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

#: Quanto tempo a listagem do provedor vale. Modelo não morre de hora em hora,
#: e uma chamada HTTP por pedido de modelo seria absurdo.
CATALOGO_TTL_SEGUNDOS = 6 * 60 * 60
_CHAVE_DE_CACHE = 'nim:catalogo-de-modelos'

#: Modelos que a NIM já enterrou. Pedir qualquer um devolve 410/404.
#: Quando o próximo morrer, some a linha aqui: os testes que fixam o default
#: quebram na hora e obrigam quem mexer a escolher o substituto.
MODELOS_APOSENTADOS = frozenset({
    'meta/llama-3.1-405b-instruct',
    'meta/llama-3.1-70b-instruct',
    'meta/llama-3.1-8b-instruct',
    'nvidia/nemotron-3-nano-30b-a3b',
    'openai/gpt-oss-120b',
    # LISTADOS em `/v1/models` mas 404 para a conta (medido 02/out/2026, 3/3
    # cada). A listagem do provedor não garante que o modelo é servido — por
    # isso a lápide vale mesmo quando o catálogo responde.
    'nvidia/llama-3.1-nemotron-70b-instruct',
    'nvidia/nemotron-nano-3-30b-a3b',
    # 410 Gone: "reached its end of life on 2026-10-03T09:00:00Z" (medido
    # 03/out/2026). Era o padrão; os dois agentes e o env apontavam para ele.
    'nvidia/nemotron-3-super-120b-a12b',
    # 410 Gone medido do container de produção em 18/dez/2026 (2/2). Era o
    # segundo degrau: com o ultra pendurado no mesmo dia, a escada ficou sem
    # chão e o robô da Cê respondeu "Como posso te ajudar? 👇" no meio do pedido.
    'openai/gpt-oss-20b',
})

#: Ordem de preferência, MEDIDA — não escolhida pelo nome. Medição de
#: 04/set/2026 contra o catálogo real com o prompt DE VERDADE do painel
#: (stats + forecast da Cê Saladas), 3 tentativas cada:
#:
#:   nvidia/nemotron-3-super-120b-a12b   3/3 JSON válido   12,7s  ← padrão
#:   openai/gpt-oss-20b                  3/3 JSON válido   69,5s  (23s por
#:                                                          chamada: só serve
#:                                                          como último recurso)
#:   nvidia/nemotron-3.5-lightning-30b   0/3               38,3s  (não devolve
#:                                                          JSON — fora)
#:   nvidia/nemotron-nano-3-30b-a3b      404 para a conta         (fora)
#:
#: `openai/gpt-oss-*` é modelo de PESO ABERTO servido pela própria NVIDIA NIM
#: — mesma chave, mesma base_url, mesmo endpoint. Não é a API da OpenAI, e
#: trocar para ela seria mudar de provedor, o que este sistema não faz.
#:
#: Remedição de 02/out/2026, mesmo método (resumo real da Cê Saladas, 6
#: chamadas por modelo):
#:
#:   nvidia/nemotron-3-super-120b-a12b   6/6 JSON válido   1,4–7,3 s
#:   nvidia/nemotron-3-ultra-550b-a55b   3/3 JSON válido   6,6–19,9 s
#:   openai/gpt-oss-20b                  5/6 (1 VAZIA)     7,9–29,9 s
#:   google/gemma-4-31b-it               2/3 (1 timeout)   16–22 s / >40 s
#:   moonshotai/kimi-k3                  2/3 (1 VAZIA)     26–30 s
#:   z-ai/glm-5.3, glm-5.3-flash, deepseek-v4.1-flash    timeout >30 s 3/3
#:   nvidia/nemotron-3.5-lightning-30b   0/2 JSON (prosa de 3,5 kB)
#:   nemotron-3-nano-omni-30b-reasoning  503 em 2/3
#:   mistral-large(-2), mistral-nemo-12b, gemma-3-*, kimi-k2.6,
#:   llama-3.1-nemotron-70b/ultra-253b, nemotron-4-340b   404 (listados!)
#:
#: O ultra sobe para segundo: o gpt-oss-20b não cabe no orçamento do painel
#: (20 s) e devolveu content vazio — como segundo degrau ele era decorativo.
#: Remedição de 18/dez/2026, do container de produção (pergunta curta, 2x
#: cada; e o pedido real da Kellen com ferramentas):
#:
#:   nvidia/nemotron-3-ultra-550b-a55b       timeout >60 s 2/2 (era o padrão)
#:   openai/gpt-oss-20b                      410 Gone 2/2
#:   nvidia/nemotron-3.5-super-vl-120b-a12b  0,8 s 2/2; com ferramentas 4,9–7,9 s
#:                                           e acerta salada + "2 molhos mostarda
#:                                           e mel" com o sabor (2/2)
#:   nvidia/nemotron-3.5-lightning-30b-a3b   0,6 s (classifica; JSON 0/3 em out)
#:   moonshotai/kimi-k3.1-pro                503 / vazio, 16–26 s
#:   z-ai/glm-5.3-flash                      timeout >60 s 2/2
#:   qwen/qwen4-35b-a3b                      vazio 2/2
#:   nemotron-3.5-decision-8b, gemma-3-12b   404 (listados!)
PREFERENCIA = (
    # 18/dez/2026: o ultra pendurou e o gpt-oss-20b morreu no mesmo dia. O
    # super-vl já lia as fotos do robô desde 14/12 (2,1 s) e foi o único
    # rápido que acertou o pedido com sabor.
    'nvidia/nemotron-3.5-super-vl-120b-a12b',
    'nvidia/nemotron-3-ultra-550b-a55b',
)

#: O primeiro da preferência. Existe como nome próprio porque muito código
#: antigo importa `MODELO_PADRAO`; a fonte da verdade é `PREFERENCIA`.
MODELO_PADRAO = PREFERENCIA[0]

#: Famílias que raciocinam antes de responder. Com `thinking` ligado o
#: raciocínio consome o orçamento de `max_tokens` ANTES da resposta e o JSON
#: chega truncado — medido: JSON quebrado a 10s ligado, 4/4 válidos a 3,7s
#: desligado.
#: A família 3.5 também raciocina: com raciocínio e poucos tokens a resposta
#: vem vazia (medido no robô que lê foto, 14/12). `thinking: False` desliga nas
#: duas famílias (18/12: 65 tokens e 2 s, contra 350–390 e 5–8 s ligado).
FAMILIAS_COM_RACIOCINIO = (
    'nemotron-3-nano', 'nemotron-3-super', 'nemotron-3-ultra', 'nemotron-3.5-',
)


def _buscar_catalogo() -> frozenset[str]:
    """Os modelos que o provedor diz servir agora. Só faz a chamada HTTP."""
    import json
    import urllib.request

    chave = os.environ.get('NVIDIA_API_KEY') or os.environ.get('NIM_API_KEY') or ''
    # O nome da variável é `NVIDIA_API_BASE_URL` (é assim no compose e no
    # .env). `NVIDIA_BASE_URL` fica como segunda chance para não quebrar em
    # ambiente que use o nome curto.
    base = (
        os.environ.get('NVIDIA_API_BASE_URL')
        or os.environ.get('NVIDIA_BASE_URL')
        or 'https://integrate.api.nvidia.com/v1'
    ).rstrip('/')
    req = urllib.request.Request(
        f'{base}/models', headers={'Authorization': f'Bearer {chave}'},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        dados = json.load(r)
    return frozenset(
        str(m['id']) for m in (dados.get('data') or []) if m.get('id')
    )


def catalogo_vivo() -> frozenset[str] | None:
    """O catálogo do provedor, cacheado. `None` = não deu para saber.

    `None` e conjunto vazio são coisas diferentes e viram a mesma resposta de
    propósito: uma listagem vazia é resposta estranha do provedor, não "tudo
    morreu". Tratá-la como verdade reprovaria TODO modelo e derrubaria a IA —
    exatamente o que este módulo existe para evitar.
    """
    from django.core.cache import cache

    try:
        guardado = cache.get(_CHAVE_DE_CACHE)
        if guardado is not None:
            return guardado or None

        catalogo = _buscar_catalogo()
        if not catalogo:
            return None
        cache.set(_CHAVE_DE_CACHE, catalogo, CATALOGO_TTL_SEGUNDOS)
        return catalogo
    except Exception as exc:
        # Falha aberta: listagem fora do ar não pode derrubar a IA que ainda
        # funcionaria. O chamador cai no comportamento estático.
        logger.warning('[modelos] não consegui listar o catálogo do provedor: %s', exc)
        return None


def esquecer_catalogo() -> None:
    """Descarta o cache do catálogo. Para testes e para forçar releitura."""
    try:
        from django.core.cache import cache
        cache.delete(_CHAVE_DE_CACHE)
    except Exception:
        pass


def modelo_vivo(nome: str | None, padrao: str = MODELO_PADRAO) -> str:
    """O melhor modelo que EXISTE HOJE, dado o que foi pedido.

    Nunca levanta: um modelo aposentado é problema de configuração, e derrubar
    a requisição por isso troca "resposta pior" por "tela quebrada".
    """
    escolhido = (nome or '').strip()
    try:
        catalogo = catalogo_vivo()
    except Exception:
        catalogo = None

    if catalogo:
        if escolhido and escolhido in catalogo and escolhido not in MODELOS_APOSENTADOS:
            return escolhido
        for candidato in PREFERENCIA:
            if candidato in catalogo and candidato not in MODELOS_APOSENTADOS:
                if escolhido:
                    logger.warning(
                        '[modelos] %s não está no catálogo do provedor; usando %s',
                        escolhido, candidato,
                    )
                return candidato
        # Nenhuma preferência viva: o provedor mudou de nomenclatura inteira.
        # Segue com o pedido e deixa o erro real aparecer, que é mais honesto
        # que escolher um nome inventado.
        logger.error(
            '[modelos] NENHUM modelo preferido está no catálogo (%d disponíveis). '
            'Alguém precisa medir e reescolher a PREFERENCIA.', len(catalogo),
        )
        return escolhido or padrao

    # Sem catálogo: a lista estática é a única defesa que resta.
    if not escolhido:
        return padrao
    if escolhido in MODELOS_APOSENTADOS:
        logger.warning(
            '[modelos] %s está aposentado no provedor; usando %s no lugar',
            escolhido, padrao,
        )
        return padrao
    return escolhido


def escada_de_modelos(nome: str | None, padrao: str = MODELO_PADRAO) -> list[str]:
    """Os modelos a tentar, em ordem: o pedido (já filtrado) e depois a
    PREFERENCIA medida — só quem está vivo, sem repetir, sem lápide.

    Uma tentativa só transformava o primeiro timeout da NIM em "gerado sem
    IA", com outro modelo bom servido pela mesma chave a um passo.
    """
    primeiro = modelo_vivo(nome, padrao=padrao)
    try:
        catalogo = catalogo_vivo()
    except Exception:
        catalogo = None

    escada = [primeiro]
    for candidato in PREFERENCIA:
        if candidato in escada or candidato in MODELOS_APOSENTADOS:
            continue
        if catalogo and candidato not in catalogo:
            continue
        escada.append(candidato)
    return escada


def corpo_extra_do_modelo(model_name: str | None) -> dict:
    """Parâmetros fora do padrão OpenAI que este modelo exige.

    Só a família que raciocina recebe a chave: mandar `chat_template_kwargs`
    para quem não a entende é convite a 400 — e um 400 aqui reproduz
    exatamente a falha que este módulo conserta.
    """
    if any(f in (model_name or '') for f in FAMILIAS_COM_RACIOCINIO):
        return {'chat_template_kwargs': {'thinking': False}}
    return {}
