"""Bot responde ao resgate do cupom da roleta (11/12).

O botão "Guardar meu cupom no WhatsApp" abre a conversa com a loja já com
"Quero meu cupom RODA-XXXXX". O cliente mandar essa mensagem é o que abre a
janela de 24 h; o bot confirma o cupom e manda o link do cardápio.
"""
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.automation.models import CompanyProfile
from apps.conversations.models import Conversation
from apps.stores.models import Store, StoreCoupon
from apps.stores.services.links_da_vitrine import link_da_vitrine
from apps.whatsapp.intents.detector import IntentDetector, IntentType
from apps.whatsapp.intents.handlers import HANDLER_MAP
from apps.whatsapp.intents.handlers.roleta import RoletaCupomHandler
from apps.whatsapp.models import WhatsAppAccount

User = get_user_model()
TEL = '5563999996719'


class DeteccaoTests(TestCase):
    def test_detecta_codigo_da_roleta(self):
        d = IntentDetector()
        assert d.detect_regex('Quero meu cupom RODA-7K2QX') == IntentType.ROLETA_CUPOM
        assert d.detect_regex('roda-7k2qx') == IntentType.ROLETA_CUPOM
        assert HANDLER_MAP[IntentType.ROLETA_CUPOM] is RoletaCupomHandler

    def test_nao_confunde_com_outra_coisa(self):
        d = IntentDetector()
        assert d.detect_regex('quero pedir uma salada') != IntentType.ROLETA_CUPOM
        assert d.detect_regex('RODA-0O1I0') != IntentType.ROLETA_CUPOM


class RespostaTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='dono_roleta_bot', email='dono_rb@loja.com', password='x')
        self.store = Store.objects.create(billing_exempt=True, name='Loja Roleta Bot', slug='loja-roleta-bot',
                                          owner=self.owner, status='active',
                                          metadata={'grupo_de_marcas': 'grupo-teste'})
        self.account = WhatsAppAccount.objects.create(name='LojaRoletaBot', phone_number_id='PHRB', waba_id='WRB')
        self.store.whatsapp_account = self.account
        self.store.save(update_fields=['whatsapp_account'])
        self.profile = CompanyProfile.objects.get(store=self.store)
        self.profile.account = self.account
        CompanyProfile.objects.filter(account=self.account).exclude(pk=self.profile.pk).delete()
        self.profile.save()
        self.conversation = Conversation.objects.create(account=self.account, phone_number='+' + TEL)
        self.ate = timezone.localdate() + timedelta(days=1)

    def _cupom(self, code='RODA-7K2QX', loja=None, **extra):
        dados = dict(
            store=loja or self.store, code=code, discount_type='percentage', discount_value=Decimal('10'),
            min_purchase=Decimal('40'), usage_limit=1, usage_limit_per_user=1, is_active=True,
            valid_from=timezone.now() - timedelta(minutes=5),
            valid_until=timezone.make_aware(datetime.combine(self.ate, time(23, 59, 59))),
            metadata={'origem': 'roleta', 'telefone': TEL},
        )
        dados.update(extra)
        return StoreCoupon.objects.create(**dados)

    def _responder(self, texto='Quero meu cupom RODA-7K2QX'):
        handler = RoletaCupomHandler(self.account, self.conversation, self.profile)
        handler.store = self.store
        return handler.handle({'intent': IntentType.ROLETA_CUPOM, 'original_message': texto})

    def test_responde_resumo_validade_e_link(self):
        self._cupom()
        t = self._responder().response_text
        assert t == (f'Cupom RODA-7K2QX guardado ✅\n10% OFF a partir de R$ 40,00, vale até '
                     f'{self.ate:%d/%m}.\nPeça aqui: {link_da_vitrine(self.store)}')

    def test_cupom_de_outro_numero(self):
        self._cupom(metadata={'origem': 'roleta', 'telefone': '5563988881234'})
        assert self._responder().response_text == 'Esse cupom é de outro número.'

    def test_cupom_usado(self):
        self._cupom(used_count=1)
        assert self._responder().response_text == 'Esse cupom já foi usado.'

    def test_cupom_vencido(self):
        self._cupom(valid_until=timezone.now() - timedelta(minutes=1))
        assert self._responder().response_text == 'Esse cupom venceu.'

    def test_cupom_de_loja_do_mesmo_grupo(self):
        irma = Store.objects.create(name='Irmã', slug='loja-irma-bot', owner=self.owner, status='active',
                                    metadata={'grupo_de_marcas': 'grupo-teste'})
        self._cupom(loja=irma)
        t = self._responder().response_text
        assert t.startswith('Cupom RODA-7K2QX guardado ✅')
        assert link_da_vitrine(irma) in t

    def test_cupom_de_loja_de_fora_do_grupo_cai_no_fluxo_normal(self):
        outro = User.objects.create_user(username='outro_dono_rb', password='x')
        alheia = Store.objects.create(name='Alheia', slug='loja-alheia-bot', owner=outro, status='active')
        self._cupom(loja=alheia)
        r = self._responder()
        assert r is None or r.requires_llm is True

    def test_codigo_inexistente_cai_no_fluxo_normal(self):
        r = self._responder('Quero meu cupom RODA-ZZZZZ')
        assert r is None or r.requires_llm is True

    def test_cupom_comum_nao_e_tratado(self):
        self._cupom(metadata={})
        r = self._responder()
        assert r is None or r.requires_llm is True
