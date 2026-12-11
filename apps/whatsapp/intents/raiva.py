"""Quando a conversa passa para o dono (11/12).

O dono: "apenas se o cliente ficar muito puto mesmo". Pergunta de atraso,
reclamação leve e palavrão de elogio ("que porra boa") ficam com o bot;
xingamento, ameaça e grito vão para ele.

Também mora aqui a pergunta "é robô?": o bot não se anuncia, mas se o cliente
perguntar a sério ele não mente — responde e chama o dono.
"""
import re
import unicodedata


def _normalizar(texto: str) -> str:
    sem_acento = unicodedata.normalize('NFD', texto or '')
    sem_acento = ''.join(c for c in sem_acento if unicodedata.category(c) != 'Mn')
    return re.sub(r'\s+', ' ', sem_acento.lower()).strip()


# Palavrão/insulto: só pesa junto de contexto negativo — "que porra boa" é elogio.
_PALAVRAO = re.compile(r'\b(porra|merda|caralho|bosta|porcaria|droga|lixo|vsf|pqp|puta que)\b')
_ELOGIO = re.compile(r'\b(boa|bom|otim|delicios|gostos|perfeit|amei|top|incrivel|maravilh|kk+)')
# Sozinhos já dizem "muito bravo".
_FORTE = [
    re.compile(r'\b(absurdo|palhacada|ridiculo|vergonha|descaso|desrespeito|falta de respeito|inaceitavel)\b'),
    re.compile(r'\b(procon|reclame ?aqui|advogado|processar|denunciar)\b'),
    re.compile(r'\bnunca mais\b.{0,25}\b(peco|pedir|compro|comprar|volto)'),
    re.compile(r'\b(meu|o) dinheiro de volta\b|\bquero (o )?reembolso\b|\bestorn(o|a|ar)\b'),
    re.compile(r'\b(voces|vcs|vc) (sao|e) (um|uns)?\s*(lixo|horriveis?|pessimos?|incompetentes?)'),
    re.compile(r'\bninguem (responde|me responde|atende)\b'),
]
# Juntos com outro sinal.
_FRACO = [
    re.compile(r'\b(de novo|outra vez|pela (segunda|terceira) vez)\b'),
    re.compile(r'\b\d+\s*(horas?|h)\b.{0,20}\b(esperando|e nada|nada)\b'),
    re.compile(r'!{3,}|\?{3,}'),
    re.compile(r'\b(pessimo|horrivel|decepcionad|indignad|revoltad)'),
]


def _gritando(texto: str) -> bool:
    letras = [c for c in texto if c.isalpha()]
    return len(letras) >= 15 and sum(c.isupper() for c in letras) / len(letras) > 0.8


def cliente_muito_bravo(texto: str) -> bool:
    t = _normalizar(texto)
    if not t:
        return False
    if any(p.search(t) for p in _FORTE):
        return True
    palavrao = bool(_PALAVRAO.search(t)) and not _ELOGIO.search(t)
    sinais = sum(1 for p in _FRACO if p.search(t)) + palavrao + _gritando(texto or '')
    return sinais >= 2 or (palavrao and bool(re.search(r'\b(errad|cancela|demor|frio|falt)', t)))


_ROBO = re.compile(
    r'^(e|eh|vc e|voce e|isso e|aqui e|quem (ta|esta) falando e) (um |uma )?'
    r'(robo|bot|chat ?gpt|inteligencia artificial|maquina|humano|gente de verdade|pessoa de verdade|atendente de verdade)\b'
)


def pergunta_se_e_robo(texto: str) -> bool:
    t = _normalizar(texto)
    if not t or ('?' not in (texto or '') and not re.match(r'^(vc|voce|e|eh|isso)\b', t)):
        return False
    return bool(
        _ROBO.search(t)
        or re.search(r'falando com (uma |um |alguma )?(pessoa|humano|robo|bot|maquina|gente)\b', t)
        or re.search(r'^(e|eh|isso e|vc e|voce e) (uma )?ia\??$', t)
        or re.search(r'\b(humano ou robo|robo ou humano)\b', t)
    )
