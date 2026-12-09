"""O formato que o painel e o app recebem (datas ISO, decimais em texto)."""
from django.db.models import Prefetch
from django.utils import timezone

from apps.entregas.models import Parada, Rota
from apps.entregas.services.adaptador import km_do_pedido
from apps.entregas.services.fila import janela_do_pedido
from apps.entregas.services.fluxo import texto_da_rota
from apps.entregas.services.marca import marca_do_pedido
from apps.stores.models import StoreOrder
from apps.stores.services.mensagem_do_entregador import _endereco, cobranca_da_entrega


def _iso(valor):
    return valor.isoformat() if valor else None


def _txt(valor):
    return str(valor) if valor is not None else None


def _num(valor):
    return float(valor) if valor is not None else None


def rotas_com_tudo():
    """Rotas com paradas, pedidos e lojas num punhado de consultas, qualquer que seja o número de rotas."""
    pedidos = StoreOrder.objects.select_related('store').order_by('created_at')
    paradas = Parada.objects.order_by('ordem').prefetch_related(Prefetch('pedidos', queryset=pedidos))
    return Rota.objects.select_related('entregador', 'loja').prefetch_related(Prefetch('paradas', queryset=paradas))


def pedido_resumo(p: StoreOrder, origem) -> dict:
    endereco = p.delivery_address if isinstance(p.delivery_address, dict) else {}
    janela = janela_do_pedido(p)
    casa = (p.metadata or {}).get('casa') if isinstance(p.metadata, dict) else None
    tem_pino = p.delivery_lat is not None and p.delivery_lng is not None
    return {
        'id': str(p.pk),
        'numero': p.order_number,
        'marca': marca_do_pedido(p),
        'cliente': p.customer_name,
        'telefone': p.customer_phone,
        'bairro': str(endereco.get('neighborhood') or endereco.get('bairro') or ''),
        'endereco': _endereco(p)[0],
        'lat': _num(p.delivery_lat), 'lng': _num(p.delivery_lng),
        'km': km_do_pedido(p, origem),
        'cobranca': cobranca_da_entrega(p),
        'status': p.status,
        'em_preparo': p.status in ('confirmed', 'preparing'),
        'janela': {'inicio': janela[0].isoformat(), 'fim': janela[1].isoformat()} if janela else None,
        'criado_em': _iso(p.created_at),
        'voltou': bool(getattr(p, 'voltou', False)),
        'sem_localizacao': not tem_pino,
        'casa': str(casa.get('id') or '') if isinstance(casa, dict) else '',
    }


def rota_dict(rota: Rota, origem, agora=None) -> dict:
    agora = agora or timezone.now()
    paradas = sorted(rota.paradas.all(), key=lambda p: p.ordem)
    estimativas = [p.estimativa for p in paradas if p.estimativa is not None]
    tem_posicao = rota.pos_lat is not None and rota.pos_lng is not None
    return {
        'id': str(rota.pk), 'numero': rota.numero, 'dia': rota.dia.isoformat(), 'status': rota.status,
        'entregador': {'id': str(rota.entregador_id), 'nome': rota.entregador.nome,
                       'telefone': rota.entregador.telefone},
        'polyline': rota.polyline, 'distancia_m': rota.distancia_m, 'duracao_s': rota.duracao_s,
        'aproximado': rota.aproximado, 'aviso_erro': rota.aviso_erro, 'texto': texto_da_rota(rota),
        'enviada_em': _iso(rota.enviada_em), 'iniciada_em': _iso(rota.iniciada_em),
        'concluida_em': _iso(rota.concluida_em),
        'posicao': {
            'lat': _num(rota.pos_lat), 'lng': _num(rota.pos_lng), 'precisao_m': rota.pos_precisao_m,
            'em': _iso(rota.pos_em), 'recebida_em': _iso(rota.pos_recebida_em),
        } if tem_posicao else None,
        'sem_sinal': rota.sem_sinal(agora),
        'estimativa_total': _txt(sum(estimativas)) if estimativas else None,
        'paradas': [{
            'id': str(p.pk), 'ordem': p.ordem, 'status': p.status, 'motivo': p.motivo,
            'lat': _num(p.lat), 'lng': _num(p.lng), 'endereco': p.endereco,
            'eta': _iso(p.eta), 'resolvida_em': _iso(p.resolvida_em),
            'km': _txt(p.km), 'estimativa': _txt(p.estimativa),
            'pedidos': [pedido_resumo(pedido, origem) for pedido in p.pedidos.all()],
        } for p in paradas],
    }


def rota_do_app(rota: Rota) -> dict:
    """O que o celular do entregador recebe: sem itens nem total do pedido (spec §6.6)."""
    from apps.entregas.services.adaptador import origem_da_base

    origem = origem_da_base(rota.loja)
    paradas = sorted(rota.paradas.all(), key=lambda p: p.ordem)

    def _parada(p):
        pedidos = list(p.pedidos.all())
        primeiro = pedidos[0] if pedidos else None
        endereco = primeiro.delivery_address if primeiro and isinstance(primeiro.delivery_address, dict) else {}
        notas = [x.delivery_notes.strip() for x in pedidos if (x.delivery_notes or '').strip()]
        return {
            'id': str(p.pk), 'ordem': p.ordem, 'status': p.status,
            'lat': _num(p.lat), 'lng': _num(p.lng), 'endereco': p.endereco,
            'complemento': str(endereco.get('complemento') or endereco.get('complement') or ''),
            'referencia': ' · '.join(dict.fromkeys(notas)),
            'eta': _iso(p.eta),
            'pedidos': [{
                'id': str(x.pk), 'marca': marca_do_pedido(x), 'cliente': x.customer_name,
                'telefone': x.customer_phone, 'cobranca': cobranca_da_entrega(x),
                'em_preparo': x.status in ('confirmed', 'preparing'),
            } for x in pedidos],
        }

    return {
        'id': str(rota.pk), 'numero': rota.numero, 'dia': rota.dia.isoformat(), 'status': rota.status,
        'polyline': rota.polyline, 'aproximado': rota.aproximado,
        'origem': {'lat': origem.lat if origem else None, 'lng': origem.lng if origem else None,
                   'nome': rota.loja.name},
        'paradas': [_parada(p) for p in paradas],
    }
