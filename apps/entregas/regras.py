"""Números do módulo de entregas num lugar só (spec §10: ajustáveis no teste real)."""

SEM_SINAL_S = 90              # posição mais velha que isso = "sem sinal"
RAIO_MESMA_PORTA_M = 30       # pedidos do mesmo cliente até essa distância = uma parada
MINUTOS_NA_PORTA = 3          # tempo parado em cada entrega, para o ETA
MAX_PARADAS_GOOGLE = 25       # waypoints por chamada do Directions
FATOR_RUA = 1.3               # linha reta × fator ≈ caminho de rua (plano B)
VELOCIDADE_APROX_KMH = 25     # moto na cidade, para o tempo do plano B
RECALCULO_MINIMO_S = 20       # recomendação não recalcula mais rápido que isso
CODIGO_VALIDADE_MIN = 30      # código de 6 dígitos para entrar no app
PAGAMENTO_PADRAO = {'base': '8.00', 'por_km': '0.00', 'km_incluidos': '3'}  # dono, 22/12: R$ 8 fixo por entrega, qualquer km (antes, 08/12: +R$ 1/km acima de 3 km). Só o entregador; o preço do cliente segue por km.
COR_NEUTRA = '#71717A'
ERROS_DE_CODIGO_POR_MINUTO = 30  # todas as tentativas erradas de entrar no app, somadas

# Rota dinâmica (plano 21/12, 04-rota-dinamica.md). Fase sombra: só detecta e registra.
DESVIO_M = 100                # mais longe que isso do traçado = fora (o polyline corta curvas)
DESVIO_PINGS = 2              # pings confiáveis seguidos fora do traçado para contar desvio
DESVIO_PRECISAO_M = 50        # GPS pior que isso não conta nem a favor nem contra
ETA_FOLGA_S = 120             # ETA da próxima vencido há mais que isso…
ETA_LONGE_M = 300             # …com o entregador ainda mais longe que isso dela
