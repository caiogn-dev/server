"""Entrega PROGRAMADA — pedido feito até o corte (17h) da véspera da entrega.

Dono, 08/12/2026 (parceria com a Aurora Entregas, teste na Cê Saladas): a
rota agrupada do dia seguinte custa menos que a entrega avulsa do mesmo dia,
e essa diferença vira o argumento para o cliente programar. A convencional não
muda — o que está em `frete_gratis` e na taxa por km/zona continua valendo.

    store.metadata['entrega_programada'] = {
        'ativo': True,
        'corte': '17:00',          # hora da véspera até a qual o pedido conta
        'faixas': [                # taxa da rota por km de ROTA (ate_km inclusivo)
            {'ate_km': 3, 'taxa': 7}, {'ate_km': 5, 'taxa': 8}, ...
        ],
        'regioes': [               # bairros distantes, casados pelo PINO
            {'name': 'Taquaralto', 'keywords': ['taquaralto'], 'taxa': 25, 'ate_km': 30},
        ],
        'progressivo': [           # % da taxa que o CLIENTE paga, pelo subtotal
            {'a_partir_de': 0, 'cliente_paga': 80},
            {'a_partir_de': 129.90, 'cliente_paga': 0},
        ],
        'alcance_km': 30,          # opcional: bairro da lista além do raio do dia
    }

Bairro além do raio do dia (dono, 08/12 noite: "libera esses bairros apenas
como programadas"): com `alcance_km`, um endereço que a entrega do dia recusa
por distância entra SÓ programado quando o pino casa com um bairro da lista e
a rota tem até `alcance_km`. Sem bairro da lista, para hoje ou depois do corte:
continua fora. Sem `alcance_km`, nada muda.

"Véspera" é o dia anterior à data de entrega, não o último dia aberto: pedido
de sábado ou domingo até 17h para segunda é programado — a loja não abre no
fim de semana, mas a rota de segunda se monta com ele.

Regras que não podem quebrar:
- a programada NUNCA cobra mais que a entrega do dia; se a conta der mais,
  fica a do dia (`aplicar` devolve a cotação intacta);
- quem não sabe a data (a vitrine) só OFERECE (`oferta`); quem cobra é o
  checkout, com a data que o cliente escolheu.
"""
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Optional

from django.utils import timezone

logger = logging.getLogger(__name__)

CORTE_PADRAO = time(17, 0)
CENTAVO = Decimal('0.01')


def _decimal(valor) -> Optional[Decimal]:
    if valor in (None, ''):
        return None
    try:
        return Decimal(str(valor).replace(',', '.'))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _hora(valor) -> time:
    try:
        h, m = str(valor).strip().split(':')
        return time(int(h), int(m))
    except (ValueError, TypeError, AttributeError):
        if valor not in (None, ''):
            logger.warning("entrega_programada: corte '%s' ilegível — usando 17:00", valor)
        return CORTE_PADRAO


@dataclass(frozen=True)
class Config:
    corte: time = CORTE_PADRAO
    faixas: tuple = ()          # ((ate_km, taxa), ...) em ordem crescente de km
    regioes: tuple = ()         # zonas no formato de fixed_price_zones + 'taxa'
    progressivo: tuple = field(default=())  # ((a_partir_de, pct), ...) crescente
    alcance_km: Optional[Decimal] = None    # bairro da lista além do raio do dia


def config(store) -> Optional[Config]:
    """A programada da loja, ou None quando não existe ou está desligada."""
    bruto = (getattr(store, 'metadata', None) or {}).get('entrega_programada') or {}
    if not isinstance(bruto, dict) or not bruto.get('ativo'):
        return None

    faixas = []
    for f in bruto.get('faixas') or []:
        if not isinstance(f, dict):
            continue
        ate, taxa = _decimal(f.get('ate_km')), _decimal(f.get('taxa'))
        if ate is not None and taxa is not None and ate > 0 and taxa >= 0:
            faixas.append((ate, taxa))

    regioes = []
    for r in bruto.get('regioes') or []:
        if isinstance(r, dict) and r.get('name') and _decimal(r.get('taxa')) is not None:
            regioes.append(r)

    degraus = []
    for d in bruto.get('progressivo') or []:
        if not isinstance(d, dict):
            continue
        a_partir, pct = _decimal(d.get('a_partir_de')), _decimal(d.get('cliente_paga'))
        if a_partir is not None and pct is not None and 0 <= pct <= 100:
            degraus.append((a_partir, pct))

    alcance = _decimal(bruto.get('alcance_km'))
    return Config(
        corte=_hora(bruto.get('corte')),
        faixas=tuple(sorted(faixas)),
        regioes=tuple(regioes),
        progressivo=tuple(sorted(degraus)),
        alcance_km=alcance if alcance is not None and alcance > 0 else None,
    )


# ── quando ──────────────────────────────────────────────────────────────────

def prazo(cfg: Config, data_entrega: date) -> datetime:
    """Até quando um pedido para `data_entrega` ainda é programado."""
    vespera = data_entrega - timedelta(days=1)
    return timezone.make_aware(datetime.combine(vespera, cfg.corte), timezone.get_current_timezone())


def _agora(agora) -> datetime:
    return timezone.localtime(agora or timezone.now())


def e_programada(store, data_entrega: Optional[date], agora: Optional[datetime] = None) -> bool:
    cfg = config(store)
    if cfg is None or not data_entrega:
        return False
    agora = _agora(agora)
    if data_entrega <= agora.date():
        return False
    return agora < prazo(cfg, data_entrega)


def primeira_data(store, agora: Optional[datetime] = None) -> Optional[date]:
    """O primeiro dia COM HORÁRIO na agenda da loja que ainda é programado."""
    cfg = config(store)
    if cfg is None:
        return None
    from apps.stores.services.agendamento import agenda

    agora = _agora(agora)
    for dia in agenda(store, agora):
        data = date.fromisoformat(dia['data'])
        if data > agora.date() and agora < prazo(cfg, data):
            return data
    return None


# ── quanto ──────────────────────────────────────────────────────────────────

def percentual(cfg: Config, subtotal) -> Decimal:
    """% da taxa da rota que o cliente paga. Sem subtotal, o primeiro degrau."""
    if not cfg.progressivo:
        return Decimal(100)
    valor = _decimal(subtotal)
    if valor is None:
        return cfg.progressivo[0][1]
    pct = cfg.progressivo[0][1]
    for a_partir, degrau in cfg.progressivo:
        if valor >= a_partir:
            pct = degrau
    return pct


def taxa_base(cfg: Config, distancia_km, regiao: Optional[dict]) -> Optional[Decimal]:
    """Taxa da rota agrupada: a da região, senão a da faixa de km."""
    if regiao:
        return _decimal(regiao.get('taxa'))
    km = _decimal(distancia_km)
    if km is None:
        return None
    for ate, taxa in cfg.faixas:
        if km <= ate:
            return taxa
    return None


def regiao_do_ponto(store, lat, lng) -> Optional[dict]:
    """Bairro distante da programada, pelo PINO (mesmo casamento das zonas fixas)."""
    cfg = config(store)
    if cfg is None or not cfg.regioes or lat is None or lng is None:
        return None
    from apps.stores.services.geo import geo_service
    try:
        return geo_service.casar_zona(store, float(lat), float(lng), list(cfg.regioes))
    except Exception as exc:  # mapa fora do ar não derruba a cotação
        logger.warning("entrega_programada: região não identificada (%s)", exc)
        return None


def regiao_do_payload(store, delivery_payload: dict) -> Optional[dict]:
    if (delivery_payload or {}).get('method') != 'delivery' or config(store) is None:
        return None
    from apps.stores.services.regioes_de_entrega import coordenadas_do_payload
    lat, lng, _ = coordenadas_do_payload(delivery_payload)
    return regiao_do_ponto(store, lat, lng)


def _valor_programado(cfg, cotacao, subtotal, regiao) -> Optional[tuple]:
    """(valor que o cliente paga, base, pct) ou None quando não há vantagem."""
    do_dia = _decimal(cotacao.get('fee'))
    if do_dia is None or do_dia <= 0 or cotacao.get('available') is False:
        return None
    base = taxa_base(cfg, cotacao.get('distance_km'), regiao)
    if base is None:
        return None
    pct = percentual(cfg, subtotal)
    valor = (base * pct / Decimal(100)).quantize(CENTAVO)
    if valor >= do_dia:
        return None
    return valor, base, pct


def _so_na_programada(cfg, cotacao, subtotal, regiao) -> Optional[tuple]:
    """(valor, base, pct) para o bairro da lista que a entrega do dia não alcança."""
    fora = cotacao.get('fee') is None or cotacao.get('available') is False
    if not fora or cfg.alcance_km is None or not regiao:
        return None
    km = _decimal(cotacao.get('distance_km'))
    if km is None or km > cfg.alcance_km:
        return None
    base = _decimal(regiao.get('taxa'))
    if base is None:
        return None
    pct = percentual(cfg, subtotal)
    return (base * pct / Decimal(100)).quantize(CENTAVO), base, pct


def liberar_fora_da_area(cotacao: dict, store, subtotal, data_entrega, regiao: Optional[dict] = None,
                         agora: Optional[datetime] = None) -> dict:
    """Fora do raio do dia, o bairro da lista vira entrega — só se o pedido é programado."""
    if not e_programada(store, data_entrega, agora):
        return cotacao
    calculo = _so_na_programada(config(store), cotacao, subtotal, regiao)
    if calculo is None:
        return cotacao
    valor, base, pct = calculo
    return {
        **cotacao,
        'fee': float(valor),
        'delivery_fee': float(valor),
        'available': True,
        'is_valid': True,
        'zone_name': regiao.get('name'),
        'programada': {
            'aplicado': True,
            'so_programada': True,
            'taxa_do_dia': None,
            'taxa_da_rota': float(base),
            'cliente_paga_pct': float(pct),
            'regiao': regiao.get('name'),
        },
    }


def aplicar(cotacao: dict, store, subtotal, data_entrega, regiao: Optional[dict] = None,
            agora: Optional[datetime] = None) -> dict:
    """Troca a taxa do dia pela da programada quando o pedido é programado E sai mais barato."""
    if not e_programada(store, data_entrega, agora):
        return cotacao
    if (cotacao.get('programada') or {}).get('so_programada'):
        return cotacao  # já é a taxa da rota (liberar_fora_da_area)
    cfg = config(store)
    calculo = _valor_programado(cfg, cotacao, subtotal, regiao)
    if calculo is None:
        return cotacao
    valor, base, pct = calculo
    cotacao['programada'] = {
        'aplicado': True,
        'taxa_do_dia': float(_decimal(cotacao.get('fee'))),
        'taxa_da_rota': float(base),
        'cliente_paga_pct': float(pct),
        'regiao': (regiao or {}).get('name'),
    }
    cotacao['fee'] = float(valor)
    cotacao['delivery_fee'] = float(valor)
    return cotacao


def oferta(cotacao: dict, store, subtotal, regiao: Optional[dict] = None,
           agora: Optional[datetime] = None) -> Optional[dict]:
    """Quanto sairia programando para o primeiro dia possível — None se não compensa.

    `cotacao` é a do DIA, já com o frete grátis da loja aplicado.
    """
    cfg = config(store)
    if cfg is None:
        return None
    data = primeira_data(store, agora)
    if data is None:
        return None
    so_programada = False
    calculo = _valor_programado(cfg, cotacao, subtotal, regiao)
    if calculo is None:
        calculo = _so_na_programada(cfg, cotacao, subtotal, regiao)
        so_programada = calculo is not None
    if calculo is None:
        return None
    valor, _base, pct = calculo

    from apps.stores.services.frete_promocional import aplicar_frete_gratis
    simulada = aplicar_frete_gratis(
        {**cotacao, 'fee': float(valor), 'delivery_fee': float(valor), 'frete_gratis': None},
        store, subtotal,
    )
    valor = _decimal(simulada.get('fee'))
    do_dia = _decimal(cotacao.get('fee'))
    return {
        'data': data.isoformat(),
        'prazo': prazo(cfg, data).isoformat(),
        'corte': cfg.corte.strftime('%H:%M'),
        'fee': float(valor),
        # Além do raio do dia não há "economia": no dia nem entrega.
        'economia': None if so_programada else float((do_dia - valor).quantize(CENTAVO)),
        'so_programada': so_programada,
        'cliente_paga_pct': float(pct),
        'regiao': (regiao or {}).get('name'),
    }


def para_vitrine(store) -> Optional[dict]:
    """O que o cardápio anuncia: corte, bairros distantes e o degrau grátis."""
    cfg = config(store)
    if cfg is None:
        return None
    gratis_a_partir = next((a for a, pct in cfg.progressivo if pct == 0), None)
    return {
        'corte': cfg.corte.strftime('%H:%M'),
        # Uma região pode ter mais de uma entrada (Luzimangues: pelo nome e por
        # "Porto Nacional" perto da loja) — o cliente lê o nome uma vez só.
        'regioes': list(dict.fromkeys(r['name'] for r in cfg.regioes)),
        'gratis_a_partir_de': float(gratis_a_partir) if gratis_a_partir is not None else None,
    }
