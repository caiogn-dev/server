"""Entrega programada: pedido até 17h da véspera paga o frete de rota agrupada.

Dono, 08/12/2026 (parceria Aurora Entregas, teste na Cê Saladas): a entrega
CONVENCIONAL (mesmo dia) continua como está — grátis até 10 km a partir de
R$ 32,99, e a taxa de hoje acima disso. A PROGRAMADA (pedido feito até o corte
do dia anterior; fim de semana conta como véspera de segunda) usa a tabela da
rota agrupada — por bairro distante ou por faixa de km — e o cliente paga só
uma parte dela, que cai conforme o valor do pedido.

Duas regras que não podem quebrar:
- a programada NUNCA fica mais cara que a entrega do dia (se a conta der
  mais, vale a do dia);
- quem não sabe a data (a vitrine) só OFERECE; quem cobra é o checkout.
"""
from datetime import date, datetime
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase

from apps.stores.services import entrega_programada as ep

TZ = ZoneInfo('America/Sao_Paulo')

SEMANA = {d: {'open': '08:00', 'close': '17:00', 'is_open': True}
          for d in ('monday', 'tuesday', 'wednesday', 'thursday', 'friday')}
SEMANA.update({'saturday': {'open': '08:00', 'close': '17:00', 'is_open': False},
               'sunday': {'open': '08:00', 'close': '17:00', 'is_open': False}})

# 2026-12-07 é segunda; 11 sexta; 12 sábado; 13 domingo; 14 segunda.
SEG, TER, QUA = date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9)
SEX, SAB, DOM, SEG2 = date(2026, 12, 11), date(2026, 12, 12), date(2026, 12, 13), date(2026, 12, 14)

CONFIG = {
    'ativo': True,
    'corte': '17:00',
    'faixas': [
        {'ate_km': 3, 'taxa': 7}, {'ate_km': 5, 'taxa': 8}, {'ate_km': 8.99, 'taxa': 10},
        {'ate_km': 10.99, 'taxa': 12}, {'ate_km': 12.99, 'taxa': 13}, {'ate_km': 14.99, 'taxa': 16},
        {'ate_km': 16.99, 'taxa': 17}, {'ate_km': 17.99, 'taxa': 18},
    ],
    'regioes': [
        {'name': 'Taquaralto', 'keywords': ['taquaralto', 'morada do sol'], 'taxa': 25},
        {'name': 'Aureny', 'keywords': ['aureny'], 'taxa': 20},
    ],
    'progressivo': [
        {'a_partir_de': 0, 'cliente_paga': 80},
        {'a_partir_de': 59.90, 'cliente_paga': 48},
        {'a_partir_de': 99.90, 'cliente_paga': 20},
        {'a_partir_de': 129.90, 'cliente_paga': 0},
    ],
}


class LojaFalsa:
    def __init__(self, programada=None, **extra_meta):
        meta = {'agendamento': {'dias': 7, 'intervalo': 60, 'antecedencia': 30}}
        if programada is not None:
            meta['entrega_programada'] = programada
        meta.update(extra_meta)
        self.metadata = meta
        self.operating_hours = SEMANA
        self.slug = 'loja-falsa'
        self.latitude = Decimal('-10.18')
        self.longitude = Decimal('-48.33')


def _as(dia, hora, minuto=0):
    return datetime(dia.year, dia.month, dia.day, hora, minuto, tzinfo=TZ)


def _cotacao(fee, distancia):
    return {'fee': fee, 'delivery_fee': fee, 'is_valid': True, 'available': True,
            'distance_km': distancia, 'zone_name': 'Distante'}


class TestQuandoEProgramada(SimpleTestCase):
    def setUp(self):
        self.loja = LojaFalsa(CONFIG)

    def test_ate_o_corte_da_vespera_e_programada(self):
        self.assertTrue(ep.e_programada(self.loja, TER, agora=_as(SEG, 16, 59)))

    def test_no_corte_ja_nao_e(self):
        self.assertFalse(ep.e_programada(self.loja, TER, agora=_as(SEG, 17, 0)))

    def test_pedido_para_o_mesmo_dia_nunca_e(self):
        self.assertFalse(ep.e_programada(self.loja, SEG, agora=_as(SEG, 8, 0)))

    def test_sexta_depois_do_corte_para_segunda_e_programada(self):
        # A véspera de segunda é domingo: até domingo 17h ainda dá.
        self.assertTrue(ep.e_programada(self.loja, SEG2, agora=_as(SEX, 18, 0)))
        self.assertTrue(ep.e_programada(self.loja, SEG2, agora=_as(SAB, 12, 0)))

    def test_domingo_depois_do_corte_para_segunda_nao_e(self):
        self.assertFalse(ep.e_programada(self.loja, SEG2, agora=_as(DOM, 17, 30)))

    def test_sem_data_nao_e(self):
        self.assertFalse(ep.e_programada(self.loja, None, agora=_as(SEG, 9, 0)))

    def test_loja_sem_programada_ou_desligada_nao_tem(self):
        self.assertFalse(ep.e_programada(LojaFalsa(), TER, agora=_as(SEG, 9, 0)))
        self.assertFalse(ep.e_programada(LojaFalsa({**CONFIG, 'ativo': False}), TER, agora=_as(SEG, 9, 0)))

    def test_corte_torto_volta_para_17h(self):
        loja = LojaFalsa({**CONFIG, 'corte': 'meia-noite'})
        self.assertTrue(ep.e_programada(loja, TER, agora=_as(SEG, 16, 59)))
        self.assertFalse(ep.e_programada(loja, TER, agora=_as(SEG, 17, 1)))


class TestPrimeiraData(SimpleTestCase):
    """O primeiro dia de entrega (com horário na agenda) que ainda é programada."""

    def setUp(self):
        self.loja = LojaFalsa(CONFIG)

    def test_segunda_de_manha_e_terca(self):
        self.assertEqual(ep.primeira_data(self.loja, agora=_as(SEG, 10, 0)), TER)

    def test_segunda_depois_das_17_e_quarta(self):
        self.assertEqual(ep.primeira_data(self.loja, agora=_as(SEG, 18, 0)), QUA)

    def test_sexta_e_fim_de_semana_caem_na_segunda(self):
        self.assertEqual(ep.primeira_data(self.loja, agora=_as(SEX, 10, 0)), SEG2)
        self.assertEqual(ep.primeira_data(self.loja, agora=_as(SEX, 18, 0)), SEG2)
        self.assertEqual(ep.primeira_data(self.loja, agora=_as(SAB, 9, 0)), SEG2)

    def test_domingo_depois_do_corte_pula_para_terca(self):
        self.assertEqual(ep.primeira_data(self.loja, agora=_as(DOM, 17, 30)), date(2026, 12, 15))

    def test_sem_config_nao_tem_data(self):
        self.assertIsNone(ep.primeira_data(LojaFalsa(), agora=_as(SEG, 10, 0)))


class TestQuantoOClientePaga(SimpleTestCase):
    def setUp(self):
        self.cfg = ep.config(LojaFalsa(CONFIG))

    def test_degraus_do_progressivo(self):
        casos = [('39.99', 80), ('59.89', 80), ('59.90', 48), ('99.90', 20), ('129.90', 0), ('300', 0)]
        for subtotal, pct in casos:
            with self.subTest(subtotal=subtotal):
                self.assertEqual(ep.percentual(self.cfg, Decimal(subtotal)), Decimal(pct))

    def test_sem_subtotal_vale_o_primeiro_degrau(self):
        self.assertEqual(ep.percentual(self.cfg, None), Decimal(80))

    def test_sem_progressivo_paga_a_taxa_inteira(self):
        cfg = ep.config(LojaFalsa({**CONFIG, 'progressivo': []}))
        self.assertEqual(ep.percentual(cfg, Decimal('500')), Decimal(100))

    def test_regiao_manda_na_faixa_de_km(self):
        regiao = {'name': 'Taquaralto', 'taxa': 25}
        self.assertEqual(ep.taxa_base(self.cfg, 9.5, regiao), Decimal('25'))

    def test_faixas_de_km(self):
        for km, taxa in [(2.0, 7), (3.0, 7), (4.0, 8), (9.5, 12), (17.5, 18)]:
            with self.subTest(km=km):
                self.assertEqual(ep.taxa_base(self.cfg, km, None), Decimal(taxa))

    def test_alem_da_ultima_faixa_sem_regiao_nao_tem_preco(self):
        self.assertIsNone(ep.taxa_base(self.cfg, 25.0, None))
        self.assertIsNone(ep.taxa_base(self.cfg, None, None))


class TestAplicarNoPedido(SimpleTestCase):
    def setUp(self):
        self.loja = LojaFalsa(CONFIG)
        self.agora = _as(SEG, 10, 0)

    def test_bairro_distante_programado_paga_parte_da_rota(self):
        c = ep.aplicar(_cotacao(40.0, 19.0), self.loja, Decimal('39.99'), TER,
                       regiao={'name': 'Taquaralto', 'taxa': 25}, agora=self.agora)
        self.assertEqual(c['fee'], 20.0)
        self.assertEqual(c['delivery_fee'], 20.0)
        self.assertTrue(c['programada']['aplicado'])
        self.assertEqual(c['programada']['taxa_do_dia'], 40.0)
        self.assertEqual(c['programada']['regiao'], 'Taquaralto')

    def test_pedido_grande_programado_nao_paga_frete(self):
        c = ep.aplicar(_cotacao(40.0, 19.0), self.loja, Decimal('129.90'), TER,
                       regiao={'name': 'Taquaralto', 'taxa': 25}, agora=self.agora)
        self.assertEqual(c['fee'], 0.0)

    def test_pedido_para_hoje_fica_como_esta(self):
        original = _cotacao(40.0, 19.0)
        c = ep.aplicar(dict(original), self.loja, Decimal('39.99'), SEG,
                       regiao={'name': 'Taquaralto', 'taxa': 25}, agora=self.agora)
        self.assertEqual(c, original)

    def test_nunca_fica_mais_cara_que_a_do_dia(self):
        # 1,5 km: a do dia é R$ 5; a programada daria 7 x 80% = 5,60.
        c = ep.aplicar(_cotacao(5.0, 1.5), self.loja, Decimal('20'), TER, agora=self.agora)
        self.assertEqual(c['fee'], 5.0)
        self.assertNotIn('programada', c)

    def test_fora_da_area_continua_fora(self):
        c = ep.aplicar(_cotacao(None, 60.0), self.loja, Decimal('50'), TER, agora=self.agora)
        self.assertIsNone(c['fee'])

    def test_sem_distancia_e_sem_regiao_fica_como_esta(self):
        c = ep.aplicar(_cotacao(9.0, None), self.loja, Decimal('50'), TER, agora=self.agora)
        self.assertEqual(c['fee'], 9.0)

    def test_loja_sem_programada_fica_como_esta(self):
        c = ep.aplicar(_cotacao(14.0, 9.5), LojaFalsa(), Decimal('20'), TER, agora=self.agora)
        self.assertEqual(c['fee'], 14.0)
        self.assertNotIn('programada', c)


class TestOferta(SimpleTestCase):
    """A cotação da vitrine mostra quanto sairia programando — e até quando dá."""

    def setUp(self):
        self.loja = LojaFalsa(CONFIG)

    def test_oferta_com_data_prazo_e_economia(self):
        o = ep.oferta(_cotacao(40.0, 19.0), self.loja, Decimal('59.90'),
                      regiao={'name': 'Taquaralto', 'taxa': 25}, agora=_as(SEG, 10, 0))
        self.assertEqual(o['data'], '2026-12-08')
        self.assertEqual(o['prazo'], _as(SEG, 17, 0).isoformat())
        self.assertEqual(o['fee'], 12.0)
        self.assertEqual(o['economia'], 28.0)
        self.assertEqual(o['regiao'], 'Taquaralto')

    def test_frete_do_dia_ja_gratis_nao_tem_oferta(self):
        self.assertIsNone(ep.oferta(_cotacao(0.0, 4.0), self.loja, Decimal('50'), agora=_as(SEG, 10, 0)))

    def test_sem_vantagem_nao_tem_oferta(self):
        self.assertIsNone(ep.oferta(_cotacao(5.0, 1.5), self.loja, Decimal('20'), agora=_as(SEG, 10, 0)))

    def test_oferta_respeita_o_frete_gratis_da_loja(self):
        loja = LojaFalsa(CONFIG, frete_gratis={'ativo': True, 'ate_km': 10, 'pedido_minimo': 32.99})
        # 9,5 km com R$ 20 no carrinho: hoje paga R$ 14; programada 12 x 80% = 9,60.
        o = ep.oferta(_cotacao(14.0, 9.5), loja, Decimal('20'), agora=_as(SEG, 10, 0))
        self.assertEqual(o['fee'], 9.6)
        self.assertEqual(o['economia'], 4.4)

    def test_sem_config_nao_tem_oferta(self):
        self.assertIsNone(ep.oferta(_cotacao(40.0, 19.0), LojaFalsa(), Decimal('50'), agora=_as(SEG, 10, 0)))


class TestRegiaoDoPonto(SimpleTestCase):
    """Bairro distante sai do PINO, pelo mesmo casamento das zonas fixas."""

    def _regiao(self, endereco):
        from apps.stores.services.geo import geo_service
        with mock.patch.object(geo_service, 'reverse_geocode',
                               return_value={'formatted_address': endereco}):
            return ep.regiao_do_ponto(LojaFalsa(CONFIG), -10.30, -48.30)

    def test_casa_pela_palavra_do_endereco_reverso(self):
        self.assertEqual(self._regiao('Rua 10, Aureny III, Palmas - TO')['name'], 'Aureny')
        self.assertEqual(self._regiao('Av. Tocantins, Taquaralto, Palmas - TO')['taxa'], 25)

    def test_fora_das_regioes_e_none(self):
        self.assertIsNone(self._regiao('Quadra 104 Sul, Plano Diretor Sul, Palmas - TO'))

    def test_sem_pino_e_none(self):
        self.assertIsNone(ep.regiao_do_ponto(LojaFalsa(CONFIG), None, None))

    def test_sem_config_nem_consulta_o_mapa(self):
        from apps.stores.services.geo import geo_service
        with mock.patch.object(geo_service, 'reverse_geocode') as reverso:
            self.assertIsNone(ep.regiao_do_ponto(LojaFalsa(), -10.3, -48.3))
        reverso.assert_not_called()


class TestVitrine(SimpleTestCase):
    def test_nome_repetido_aparece_uma_vez(self):
        regioes = CONFIG['regioes'] + [{'name': 'Aureny', 'keywords': ['aureny iv'], 'taxa': 20}]
        vitrine = ep.para_vitrine(LojaFalsa({**CONFIG, 'regioes': regioes}))
        self.assertEqual(vitrine['regioes'], ['Taquaralto', 'Aureny'])
        self.assertEqual(vitrine['gratis_a_partir_de'], 129.9)
        self.assertEqual(vitrine['corte'], '17:00')

    def test_sem_config_nao_anuncia(self):
        self.assertIsNone(ep.para_vitrine(LojaFalsa()))


# ── bairros além do raio do dia: só programados (dono, 08/12 noite) ─────────

CONFIG_ALCANCE = {
    **CONFIG,
    'alcance_km': 30,
    'regioes': CONFIG['regioes'] + [{'name': 'Taquari', 'keywords': ['taquari'], 'taxa': 28}],
}
TAQUARI = {'name': 'Taquari', 'taxa': 28}


def _fora_do_raio(distancia):
    return {'fee': None, 'delivery_fee': None, 'is_valid': False, 'available': False,
            'distance_km': distancia, 'zone_name': None,
            'message': f'Endereço muito longe ({distancia} km, máximo 16 km)'}


class TestSoProgramadaAlemDoRaio(SimpleTestCase):
    """Dono, 08/12: "libera esses bairros apenas como programadas". Onde a
    entrega do dia não chega (Taquari a 23 km; a Cê vai até 16), o bairro da
    lista entra SÓ programado, pela taxa da rota da Aurora. Sem bairro da
    lista, além do alcance ou para hoje: continua fora."""

    def setUp(self):
        self.loja = LojaFalsa(CONFIG_ALCANCE)
        self.agora = _as(SEG, 10, 0)

    def test_bairro_da_lista_alem_do_raio_entra_programado(self):
        c = ep.liberar_fora_da_area(_fora_do_raio(23.2), self.loja, Decimal('39.99'), TER,
                                    regiao=TAQUARI, agora=self.agora)
        self.assertEqual(c['fee'], 22.4)            # 28 x 80%
        self.assertEqual(c['delivery_fee'], 22.4)
        self.assertTrue(c['available'])
        self.assertTrue(c['is_valid'])
        self.assertEqual(c['zone_name'], 'Taquari')
        self.assertTrue(c['programada']['aplicado'])
        self.assertTrue(c['programada']['so_programada'])
        self.assertIsNone(c['programada']['taxa_do_dia'])
        self.assertEqual(c['programada']['regiao'], 'Taquari')

    def test_pedido_grande_nao_paga_frete(self):
        c = ep.liberar_fora_da_area(_fora_do_raio(23.2), self.loja, Decimal('129.90'), TER,
                                    regiao=TAQUARI, agora=self.agora)
        self.assertEqual(c['fee'], 0.0)

    def test_para_hoje_continua_fora(self):
        c = ep.liberar_fora_da_area(_fora_do_raio(23.2), self.loja, Decimal('39.99'), SEG,
                                    regiao=TAQUARI, agora=self.agora)
        self.assertIsNone(c['fee'])
        self.assertFalse(c['available'])

    def test_depois_do_corte_da_vespera_continua_fora(self):
        c = ep.liberar_fora_da_area(_fora_do_raio(23.2), self.loja, Decimal('39.99'), TER,
                                    regiao=TAQUARI, agora=_as(SEG, 17, 30))
        self.assertIsNone(c['fee'])

    def test_sem_bairro_da_lista_continua_fora(self):
        c = ep.liberar_fora_da_area(_fora_do_raio(23.2), self.loja, Decimal('39.99'), TER,
                                    regiao=None, agora=self.agora)
        self.assertIsNone(c['fee'])

    def test_alem_do_alcance_continua_fora(self):
        c = ep.liberar_fora_da_area(_fora_do_raio(31.0), self.loja, Decimal('39.99'), TER,
                                    regiao=TAQUARI, agora=self.agora)
        self.assertIsNone(c['fee'])

    def test_sem_distancia_continua_fora(self):
        c = ep.liberar_fora_da_area(_fora_do_raio(None), self.loja, Decimal('39.99'), TER,
                                    regiao=TAQUARI, agora=self.agora)
        self.assertIsNone(c['fee'])

    def test_loja_sem_alcance_configurado_nao_libera(self):
        c = ep.liberar_fora_da_area(_fora_do_raio(23.2), LojaFalsa(CONFIG), Decimal('39.99'), TER,
                                    regiao=TAQUARI, agora=self.agora)
        self.assertIsNone(c['fee'])

    def test_dentro_do_raio_nao_mexe(self):
        original = _cotacao(40.0, 19.0)
        c = ep.liberar_fora_da_area(dict(original), self.loja, Decimal('39.99'), TER,
                                    regiao=TAQUARI, agora=self.agora)
        self.assertEqual(c, original)

    def test_aplicar_depois_nao_cobra_de_novo(self):
        # O checkout chama `aplicar` em seguida: não pode recalcular em cima.
        c = ep.liberar_fora_da_area(_fora_do_raio(23.2), self.loja, Decimal('39.99'), TER,
                                    regiao=TAQUARI, agora=self.agora)
        c2 = ep.aplicar(dict(c), self.loja, Decimal('39.99'), TER, regiao=TAQUARI, agora=self.agora)
        self.assertEqual(c2['fee'], 22.4)
        self.assertTrue(c2['programada']['so_programada'])

    def test_oferta_alem_do_raio_vem_marcada(self):
        o = ep.oferta(_fora_do_raio(23.2), self.loja, None, regiao=TAQUARI, agora=self.agora)
        self.assertEqual(o['fee'], 22.4)
        self.assertTrue(o['so_programada'])
        self.assertIsNone(o['economia'])
        self.assertEqual(o['data'], '2026-12-08')
        self.assertEqual(o['regiao'], 'Taquari')

    def test_oferta_alem_do_raio_sem_bairro_nao_existe(self):
        self.assertIsNone(ep.oferta(_fora_do_raio(23.2), self.loja, None, regiao=None, agora=self.agora))

    def test_oferta_dentro_do_raio_nao_e_so_programada(self):
        o = ep.oferta(_cotacao(40.0, 19.0), self.loja, Decimal('59.90'),
                      regiao={'name': 'Taquaralto', 'taxa': 25}, agora=self.agora)
        self.assertFalse(o['so_programada'])
