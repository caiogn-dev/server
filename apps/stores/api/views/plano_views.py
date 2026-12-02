"""Vitrine e compra do plano de saladas (storefront, AllowAny com throttle)."""
import logging

from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .storefront_views import CheckoutThrottle, PublicWriteThrottle, get_active_store

logger = logging.getLogger(__name__)


def _previa(request) -> bool:
    valor = request.query_params.get('previa') or (getattr(request, 'data', None) or {}).get('previa')
    return str(valor or '') in ('1', 'true')


def _vitrine(store, previa: bool = False) -> dict:
    """Tamanhos e faixas com os produtos de cada uma (nome, foto, preço avulso)."""
    from apps.stores.models import StoreProduct
    from apps.stores.services.plano_de_saladas import PlanoDeSaladas

    cfg = PlanoDeSaladas.config(store, previa=previa)
    ids = {str(p) for f in cfg['faixas'] for p in (f.get('produtos') or [])}
    produtos = {
        str(p.id): p for p in StoreProduct.objects.filter(store=store, id__in=ids, status='active')
    }
    # Foto recortada (sem fundo) por sabor, para a vitrine da assinatura —
    # cadastro da loja em `planos_de_saladas.recortes = {produto_id: url}`.
    recortes = ((store.metadata or {}).get('planos_de_saladas') or {}).get('recortes') or {}
    faixas = []
    for f in cfg['faixas']:
        precos = f.get('precos') or {}
        acrescimos = {str(k): str(v) for k, v in (f.get('acrescimos') or {}).items()}
        itens = [
            {
                'id': pid, 'nome': produtos[pid].name,
                'preco': str(produtos[pid].price),
                'foto': produtos[pid].get_main_image_url() or '',
                'recorte': str(recortes.get(pid) or ''),
                'premium': pid in {str(x) for x in (f.get('premium') or [])},
                # Quanto este sabor soma ao preço da salada do plano (escada, 02/12).
                'acrescimo': acrescimos.get(pid, '0'),
            }
            for pid in (str(x) for x in (f.get('produtos') or [])) if pid in produtos
        ]
        if not itens:
            continue
        faixas.append({
            'id': f['id'], 'nome': f.get('nome') or f['id'],
            'descricao': f.get('descricao') or '',
            # 'todos' = sem escolha (vale a faixa inteira); senão, nº de sabores → preço.
            'precos': {str(k): str(v) for k, v in precos.items()},
            'premium_a_cada': int(f.get('premium_a_cada') or 0),
            # Escada (02/12): preço da salada por tamanho + acréscimo do sabor
            # mais caro; `todos` = sem escolha. Vazio = tabela antiga (`precos`).
            'precos_por_tamanho': {str(k): str(v) for k, v in (f.get('precos_por_tamanho') or {}).items()},
            'todos': bool(f.get('todos')),
            # 02/12: mistura paga a MÉDIA dos acréscimos; o sabor acima dela tem cota.
            'preco_pela_media': bool(f.get('preco_pela_media')),
            'max_sabores': int(f.get('max_sabores') or 3),
            'produtos': itens,
        })
    return {
        'ativo': cfg['ativo'] and bool(faixas) and bool(cfg['tamanhos']),
        'tamanhos': [
            {'id': t['id'], 'nome': t.get('nome') or t['id'],
             'saladas': int(t.get('saladas') or 0), 'entregas': int(t.get('entregas') or 0),
             'dias': int(t.get('dias') or 30),
             'bonus': max(0, int(t.get('bonus') or 0)), 'destaque': bool(t.get('destaque')),
             # Plano de valor fechado (teste do dono): a tela tem que cobrar o
             # mesmo que o Pix, senão mostra 34,90 e cobra 1,00.
             **({'preco_fixo': str(t['preco_fixo'])} if t.get('preco_fixo') is not None else {})}
            for t in cfg['tamanhos']
        ],
        'faixas': faixas,
        'chamada': str((store.metadata or {}).get('planos_chamada') or ''),
        'maquininha': cfg['maquininha'],
    }


class PlanosView(APIView):
    """GET — vitrine dos planos + os planos de quem está olhando (se comprovou o número)."""
    permission_classes = [AllowAny]
    throttle_classes = [PublicWriteThrottle]

    def get(self, request, store_slug):
        from apps.stores.services.carteira_service import telefone_comprovado
        from apps.stores.services.plano_de_saladas import PlanoDeSaladas

        store = get_active_store(store_slug)
        dados = _vitrine(store, previa=_previa(request))
        phone = (request.query_params.get('phone') or '').strip()
        verificado = bool(phone) and telefone_comprovado(request, phone)
        if not verificado:
            # Entrou pelo WhatsApp mas o navegador não tem telefone guardado
            # (ou tem outro, antigo): vale o número do login (dono, 02/12:
            # "entrei e não mudou nada").
            from apps.stores.services.carteira_service import telefone_provado
            provado = telefone_provado(request)
            if provado:
                phone, verificado = provado, True
        # Sem prova do número não se responde nada sobre ele: senão a vitrine
        # vira oráculo de "este telefone é assinante".
        dados['telefone_verificado'] = verificado
        dados['meus'] = PlanoDeSaladas.creditos(store, phone) if verificado else []
        # Entregas grátis que ainda restam (dos planos e dos pacotes): o
        # checkout precisa delas para mostrar o frete que o servidor vai zerar.
        from apps.stores.services.carteira_service import CarteiraService
        dados['entregas_restantes'] = (
            CarteiraService.cupons_de_entrega_disponiveis(store, phone) if verificado else 0
        )
        return Response(dados)


class PlanoCompraView(APIView):
    """POST — gera o Pix do plano. As saladas entram quando o Pix é pago."""
    permission_classes = [AllowAny]
    throttle_classes = [CheckoutThrottle]

    def post(self, request, store_slug):
        from apps.stores.services.plano_de_saladas import PlanoDeSaladas

        store = get_active_store(store_slug)
        sabores = request.data.get('sabores') or []
        if not isinstance(sabores, list):
            return Response({'error': 'Sabores inválidos.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            resultado = PlanoDeSaladas.comprar(
                store,
                phone=(request.data.get('phone') or '').strip(),
                tamanho_id=(request.data.get('tamanho') or '').strip(),
                faixa_id=(request.data.get('faixa') or '').strip(),
                sabores=[str(s) for s in sabores][:20],
                payer_name=(request.data.get('name') or '').strip(),
                payer_email=(request.data.get('email') or '').strip(),
                previa=_previa(request),
                pagamento=(request.data.get('pagamento') or 'pix').strip(),
                bandeira=(request.data.get('bandeira') or '').strip(),
                payment=request.data.get('payment') if isinstance(request.data.get('payment'), dict) else {},
                utm=request.data.get('utm'),
            )
        except ValueError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception:
            logger.exception('plano: falha ao gerar cobrança em %s', store.slug)
            return Response(
                {'error': 'Não foi possível concluir o pagamento agora. Tente de novo em instantes.'},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        if resultado.get('pagamento') in ('cartao', 'vale') and resultado.get('erro'):
            return Response({**resultado, 'error': resultado['erro']}, status=status.HTTP_402_PAYMENT_REQUIRED)
        return Response(resultado, status=status.HTTP_201_CREATED)


class PlanoAssinantesView(APIView):
    """GET — assinantes do plano de saladas da loja (dono/equipe) · POST — lança plano vendido fora do site."""
    permission_classes = [IsAuthenticated]

    def get(self, request, store_slug):
        from apps.core.permissions import user_can_access_store
        from apps.stores.services.assinantes_do_plano import listar

        store = get_active_store(store_slug)
        if not user_can_access_store(request.user, store):
            return Response({'error': 'Sem permissão para esta loja.'}, status=403)
        return Response(listar(store, request.query_params.get('filtro') or 'ativos',
                               busca=(request.query_params.get('busca') or '')[:60]))

    def post(self, request, store_slug):
        """Lança plano vendido no balcão/WhatsApp, já pago."""
        from apps.core.permissions import user_can_access_store
        from apps.stores.services.assinantes_do_plano import AjusteInvalido, lancar

        store = get_active_store(store_slug)
        if not user_can_access_store(request.user, store):
            return Response({'error': 'Sem permissão para esta loja.'}, status=403)
        try:
            plano = lancar(store, request.data, request.user)
        except AjusteInvalido as e:
            return Response({'error': str(e)}, status=400)
        return Response(plano, status=status.HTTP_201_CREATED)


class PlanoAssinanteAjusteView(APIView):
    """POST {acao: estender|creditar|cancelar, dias|saladas, motivo} · DELETE = excluir plano nunca pago."""
    permission_classes = [IsAuthenticated]

    def post(self, request, store_slug, plano_id):
        from apps.core.permissions import user_can_access_store
        from apps.stores.services.assinantes_do_plano import AjusteInvalido, ajustar

        store = get_active_store(store_slug)
        if not user_can_access_store(request.user, store):
            return Response({'error': 'Sem permissão para esta loja.'}, status=403)
        try:
            plano = ajustar(plano_id, store, str(request.data.get('acao') or ''), request.data, request.user)
        except LookupError:
            return Response({'error': 'Plano não encontrado.'}, status=404)
        except AjusteInvalido as e:
            return Response({'error': str(e)}, status=400)
        return Response(plano)

    def delete(self, request, store_slug, plano_id):
        from apps.core.permissions import user_can_access_store
        from apps.stores.services.assinantes_do_plano import AjusteInvalido, excluir

        store = get_active_store(store_slug)
        if not user_can_access_store(request.user, store):
            return Response({'error': 'Sem permissão para esta loja.'}, status=403)
        try:
            excluir(plano_id, store)
        except LookupError:
            return Response({'error': 'Plano não encontrado.'}, status=404)
        except AjusteInvalido as e:
            return Response({'error': str(e)}, status=400)
        return Response(status=status.HTTP_204_NO_CONTENT)
