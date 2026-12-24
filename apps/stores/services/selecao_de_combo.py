"""A escolha de um combo — fonte única para catálogo, texto, IA e ligação.

24/12/2026, dono: "almôndega + especial ou queridinha + especial (...) são
apenas 2 itens obrigatórios, tecnicamente não tem o que selecionar". Cada canal
tinha a sua leitura do combo e quase todas erravam a mesma coisa: parte com UMA
opção era tratada como escolha. O robô perguntava qual almôndega (só existe
uma), o botão quebrava e o catálogo nem reconhecia o item.

Duas regras, as mesmas de `montagem_de_combo`, que vêm do dinheiro:

- parte com uma opção só não é escolha: se preenche sozinha;
- nunca escolher pelo cliente: parte com escolha que veio incompleta volta com
  as opções, para o atendente (robô ou Dex) oferecer.

`group_selections` sai no formato que `create_order_from_whatsapp` aceita:
{grupo_id: [id do produto ou da variante, ...]} — repetição vira quantidade.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List

from apps.stores.services.busca_de_produto import normalizar


@dataclass
class Opcao:
    id: str
    nome: str
    #: Outros jeitos de dizer a mesma opção ("Molho Mostarda e mel").
    apelidos: List[str] = field(default_factory=list)

    def nomes(self) -> List[str]:
        return [normalizar(n) for n in [self.nome, *self.apelidos] if n]


@dataclass
class Parte:
    grupo_id: str
    rotulo: str
    minimo: int
    maximo: int
    obrigatoria: bool
    opcoes: List[Opcao]

    @property
    def automatica(self) -> bool:
        """Uma opção só e pelo menos uma exigida: não há o que perguntar."""
        return len(self.opcoes) == 1 and self.minimo >= 1


def partes_do_combo(combo) -> List[Parte]:
    """As partes do combo, na ordem do cadastro. Parte sem opção ativa fica de fora."""
    grupos = (
        combo.groups.all().order_by('position', 'created_at')
        .select_related('product')
        .prefetch_related('product_options__product', 'variant_limits__variant__product')
    )
    partes = []
    for g in grupos:
        opcoes, vistos = [], set()
        for o in g.product_options.all():
            produto = o.product
            if produto is None or not getattr(produto, 'is_active', True) or str(produto.id) in vistos:
                continue
            vistos.add(str(produto.id))
            opcoes.append(Opcao(id=str(produto.id), nome=produto.name))
        for lim in g.variant_limits.all():
            v = lim.variant
            if v is None or not getattr(v, 'is_active', True) or str(v.id) in vistos:
                continue
            vistos.add(str(v.id))
            opcoes.append(Opcao(id=str(v.id), nome=v.name, apelidos=[f'{v.product.name} {v.name}']))
        if not opcoes:
            continue
        minimo = int(g.min_selections or 0)
        partes.append(Parte(
            grupo_id=str(g.id),
            rotulo=g.title or (g.product.name if g.product_id else 'Escolha'),
            minimo=minimo,
            maximo=int(g.max_selections or minimo),
            obrigatoria=bool(g.is_required),
            opcoes=opcoes,
        ))
    return partes


def partes_com_escolha(partes: List[Parte]) -> List[Parte]:
    return [p for p in partes if not p.automatica]


def selecao_automatica(partes: List[Parte]) -> dict:
    return {p.grupo_id: [p.opcoes[0].id] * p.minimo for p in partes if p.automatica}


def item_do_combo(combo, quantidade: int = 1):
    """Linha pronta para o carrinho quando o combo não exige escolha; senão None."""
    partes = partes_do_combo(combo)
    if not partes or partes_com_escolha(partes):
        return None
    return {
        'combo_id': str(combo.id),
        'quantity': max(int(quantidade or 1), 1),
        'group_selections': selecao_automatica(partes),
    }


@dataclass
class Montagem:
    group_selections: dict
    nomes: List[str]
    #: [(parte, quantas faltam)]
    faltando: list
    nao_achei: List[str]
    #: [(parte, quantas vieram)]
    excesso: list

    @property
    def ok(self) -> bool:
        return not (self.faltando or self.nao_achei or self.excesso)

    def mensagem(self) -> str:
        linhas = []
        if self.nao_achei:
            linhas.append(f"Não tem no combo: {', '.join(self.nao_achei)}.")
        for parte, faltam in self.faltando:
            opcoes = ', '.join(o.nome for o in parte.opcoes)
            linhas.append(f'Falta escolher {faltam} em "{parte.rotulo}": {opcoes}.')
        for parte, vieram in self.excesso:
            linhas.append(f'"{parte.rotulo}" aceita no máximo {parte.maximo} e vieram {vieram}.')
        return ' '.join(linhas)


def _achar(termo: str, partes: List[Parte]):
    """(parte, opção) que o cliente disse. Exata primeiro; parcial só se única."""
    alvo = normalizar(termo)
    if not alvo:
        return None
    pares = [(p, o) for p in partes for o in p.opcoes]
    exatos = [par for par in pares if alvo in par[1].nomes()]
    if exatos:
        return exatos[0]
    parciais = [par for par in pares if any(alvo in n or n in alvo for n in par[1].nomes())]
    if len({par[1].id for par in parciais}) == 1:
        return parciais[0]
    return None


def montar(combo, escolhas, partes: List[Parte] | None = None) -> Montagem:
    """Casa o que o cliente escolheu com as partes do combo e confere as cotas."""
    partes = partes if partes is not None else partes_do_combo(combo)
    com_escolha = partes_com_escolha(partes)
    selecao, nomes, nao_achei = {}, [], []

    for termo in [str(e).strip() for e in (escolhas or []) if str(e).strip()]:
        achado = _achar(termo, partes)
        if achado is None:
            nao_achei.append(termo)
            continue
        parte, opcao = achado
        if parte.automatica:
            # "Almôndega" num combo em que ela é fixa: já vem, não soma.
            continue
        selecao.setdefault(parte.grupo_id, []).append(opcao.id)
        nomes.append(opcao.nome)

    selecao.update(selecao_automatica(partes))

    faltando, excesso = [], []
    for parte in com_escolha:
        vieram = len(selecao.get(parte.grupo_id, []))
        if (parte.obrigatoria or parte.minimo) and vieram < parte.minimo:
            faltando.append((parte, parte.minimo - vieram))
        elif parte.maximo and vieram > parte.maximo:
            excesso.append((parte, vieram))

    return Montagem(
        group_selections=selecao, nomes=nomes, faltando=faltando,
        nao_achei=nao_achei, excesso=excesso,
    )
