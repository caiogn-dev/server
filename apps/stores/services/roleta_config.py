"""Configuração da roleta de descontos de uma loja (11/12).

Fica em `store.metadata['roleta']`, no mesmo padrão de `frete_gratis` e
`entrega_programada`. Desenho: docs/superpowers/specs/2026-12-11-roleta-de-descontos-design.md.

A vitrine recebe só o texto das fatias: peso, valor e mínimo ficam no servidor,
porque é ele que sorteia (senão qualquer um força o 15% pelo devtools).
"""
import uuid

from rest_framework.exceptions import ValidationError

PADRAO = {
    'ativo': False,
    'abrir_depois_min': 2,
    'cupom_dias': 1,
    'girar_de_novo_dias': 7,
    'publico': 'todos',
    'titulo': 'Gire e ganhe um desconto',
    'texto': 'Todo giro pode valer um prêmio. Boa sorte!',
    'premios': [],
}

# As sugestões prontas do Prefiro Delivery (lidas em 11/12), na mesma ordem.
SUGESTOES = [
    {'tipo': 'percentual', 'valor': 5, 'texto_fatia': '5% OFF', 'pedido_minimo': None,
     'desconto_maximo': None, 'peso': 30},
    {'tipo': 'frete', 'valor': 0, 'texto_fatia': 'Frete grátis', 'pedido_minimo': 40,
     'desconto_maximo': None, 'peso': 15},
    {'tipo': 'valor', 'valor': 5, 'texto_fatia': 'R$ 5 OFF', 'pedido_minimo': 40,
     'desconto_maximo': None, 'peso': 20},
    {'tipo': 'percentual', 'valor': 10, 'texto_fatia': '10% OFF', 'pedido_minimo': 40,
     'desconto_maximo': None, 'peso': 15},
    {'tipo': 'nada', 'valor': 0, 'texto_fatia': 'Quase!', 'pedido_minimo': None,
     'desconto_maximo': None, 'peso': 15},
    {'tipo': 'percentual', 'valor': 15, 'texto_fatia': '15% OFF', 'pedido_minimo': 60,
     'desconto_maximo': 20, 'peso': 5},
]

TIPOS = ('percentual', 'valor', 'frete', 'nada')
PUBLICOS = ('todos', 'sem_conta', 'sem_pedido')
PERIODOS = (0, 1, 7, 15, 30, 60, 90)
TEXTO_FATIA_MAX = 16


def config_da_roleta(store) -> dict:
    """PADRAO mesclado com o que a loja salvou."""
    salvo = (getattr(store, 'metadata', None) or {}).get('roleta') or {}
    cfg = {**PADRAO, **{k: v for k, v in salvo.items() if k in PADRAO}}
    cfg['premios'] = [dict(p) for p in (cfg.get('premios') or [])]
    return cfg


def _numero(valor, campo, erros, *, inteiro=False):
    if valor is None or valor == '':
        return None
    try:
        n = float(str(valor).replace(',', '.'))
    except (TypeError, ValueError):
        erros[campo] = 'Número inválido'
        return None
    if inteiro:
        if n != int(n):
            erros[campo] = 'Use um número inteiro'
            return None
        return int(n)
    return int(n) if n == int(n) else n


def _premio_valido(bruto: dict) -> tuple[dict, dict]:
    erros = {}
    tipo = bruto.get('tipo')
    if tipo not in TIPOS:
        erros['tipo'] = 'Tipo inválido'
    texto = str(bruto.get('texto_fatia') or '').strip()
    if not texto:
        erros['texto_fatia'] = 'Escreva o texto da fatia'
    elif len(texto) > TEXTO_FATIA_MAX:
        erros['texto_fatia'] = f'Até {TEXTO_FATIA_MAX} letras'
    peso = _numero(bruto.get('peso'), 'peso', erros, inteiro=True)
    if 'peso' not in erros and (peso is None or peso <= 0):
        erros['peso'] = 'Peso maior que zero'
    valor = _numero(bruto.get('valor'), 'valor', erros) or 0
    if tipo in ('frete', 'nada'):
        valor = 0
    elif tipo == 'percentual' and not (0 < valor <= 100):
        erros['valor'] = 'Entre 1% e 100%'
    elif tipo == 'valor' and valor <= 0:
        erros['valor'] = 'Valor maior que zero'
    minimo = _numero(bruto.get('pedido_minimo'), 'pedido_minimo', erros)
    if minimo is not None and minimo < 0:
        erros['pedido_minimo'] = 'Não pode ser negativo'
    maximo = _numero(bruto.get('desconto_maximo'), 'desconto_maximo', erros)
    if maximo is not None and maximo <= 0:
        erros['desconto_maximo'] = 'Maior que zero ou vazio'
    premio = {
        'id': str(bruto.get('id') or uuid.uuid4()),
        'tipo': tipo,
        'valor': valor,
        'texto_fatia': texto,
        'pedido_minimo': minimo or None,
        'desconto_maximo': maximo if tipo == 'percentual' else None,
        'peso': peso,
        'ativo': bool(bruto.get('ativo', True)),
    }
    return premio, erros


def _validar(dados: dict, atual: dict) -> dict:
    cfg = dict(atual)
    erros = {}
    if 'ativo' in dados:
        cfg['ativo'] = bool(dados['ativo'])
    for campo, minimo, maximo in (('abrir_depois_min', 0, 60), ('cupom_dias', 1, 30)):
        if campo in dados:
            n = _numero(dados[campo], campo, erros, inteiro=True)
            if campo not in erros and (n is None or not (minimo <= n <= maximo)):
                erros[campo] = f'Entre {minimo} e {maximo}'
            else:
                cfg[campo] = n
    if 'girar_de_novo_dias' in dados:
        n = _numero(dados['girar_de_novo_dias'], 'girar_de_novo_dias', erros, inteiro=True)
        if n not in PERIODOS:
            erros['girar_de_novo_dias'] = 'Período inválido'
        else:
            cfg['girar_de_novo_dias'] = n
    if 'publico' in dados:
        if dados['publico'] not in PUBLICOS:
            erros['publico'] = 'Público inválido'
        else:
            cfg['publico'] = dados['publico']
    for campo, limite in (('titulo', 60), ('texto', 140)):
        if campo in dados:
            texto = str(dados[campo] or '').strip()
            if len(texto) > limite:
                erros[campo] = f'Até {limite} letras'
            else:
                cfg[campo] = texto or PADRAO[campo]
    if 'premios' in dados:
        premios, erros_premios = [], []
        for bruto in dados['premios'] or []:
            premio, erro = _premio_valido(bruto if isinstance(bruto, dict) else {})
            premios.append(premio)
            erros_premios.append(erro)
        if any(erros_premios):
            erros['premios'] = erros_premios
        cfg['premios'] = premios
    if erros:
        raise ValidationError(erros)
    return cfg


def _gravar(store, cfg: dict) -> dict:
    from apps.stores.models import Store
    # Relê a metadata: o painel salva outras chaves (frete, agenda) em paralelo.
    fresca = Store.objects.only('id', 'slug', 'metadata').get(pk=store.pk)
    metadata = dict(fresca.metadata or {})
    metadata['roleta'] = cfg
    Store.objects.filter(pk=store.pk).update(metadata=metadata)
    store.metadata = metadata
    # `.update()` não dispara o post_save que limpa o cache da vitrine
    # (get_active_store, 60 s): sem isto a roleta desligada seguia aparecendo.
    from django.core.cache import cache
    cache.delete(f'store:slug:{fresca.slug}')
    return config_da_roleta(store)


def salvar_config(store, dados: dict) -> dict:
    """Valida e grava a configuração. Campo fora da lista conhecida é ignorado."""
    return _gravar(store, _validar(dados or {}, config_da_roleta(store)))


def aplicar_sugestoes(store) -> dict:
    """Grava as 6 sugestões do Prefiro — só quando a loja ainda não tem prêmio."""
    cfg = config_da_roleta(store)
    if cfg['premios']:
        return cfg
    return salvar_config(store, {'premios': [dict(s) for s in SUGESTOES]})


def roleta_para_vitrine(store) -> dict | None:
    """O que o cardápio precisa para desenhar a roleta — sem peso, valor nem mínimo."""
    cfg = config_da_roleta(store)
    fatias = [{'id': p['id'], 'texto': p['texto_fatia']} for p in cfg['premios'] if p.get('ativo', True)]
    if not cfg['ativo'] or not fatias:
        return None
    return {
        'titulo': cfg['titulo'],
        'texto': cfg['texto'],
        'abrir_depois_min': cfg['abrir_depois_min'],
        'publico': cfg['publico'],
        'girar_de_novo_dias': cfg['girar_de_novo_dias'],
        'cupom_dias': cfg['cupom_dias'],
        'fatias': fatias,
    }
