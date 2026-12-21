"""O convite de avaliação tem que CHEGAR — e, quando não chega, dizer por quê.

Cê Saladas, 30 dias até 21/12/2026: 144 pedidos entregues com telefone, 44
convites tentados, 21 chegaram. 23 falharam fora da janela de 24 h (131047) e
100 nem foram tentados — 82 deles em conversa no modo humano, que calava o
convite sem deixar rastro.

Decisões do dono (21/12):
1. O convite sai MESMO com a conversa no modo humano. Só o convite.
2. Sem WhatsApp possível (sem celular, loja sem conta, janela fechada), vai por
   e-mail se o cliente tiver e-mail.

Contrato:
- Ordem de canal: WhatsApp (conta + telefone + janela aberta) → e-mail → motivo.
- Fora da janela, nenhuma mensagem livre é tentada (seria 131047 certo).
- Pedido já avaliado ou já convidado não recebe outro.
- Cancelado, teste e iFood/99 não recebem nada (a avaliação desses é do app).
- Todo convite que não sai grava o motivo no pedido e loga uma linha.
"""
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.automation.models import AutoMessage, CompanyProfile
from apps.conversations.models import Conversation
from apps.stores.models import Store, StoreOrder, StoreReview
from apps.whatsapp.models import Message, WhatsAppAccount
from apps.whatsapp.tasks.automation_tasks import request_feedback

BOTOES = 'apps.whatsapp.services.message_service.MessageService.send_interactive_buttons'
TEXTO = 'apps.whatsapp.services.message_service.MessageService.send_text_message'
RESEND = 'resend.Emails.send'

TEL = '5563988887701'
EMAIL = 'ana.cliente@gmail.com'


@pytest.fixture
def resend_ligado():
    """O envio do Resend é sempre mockado aqui; só o interruptor do serviço
    (que depende da chave no ambiente) fica ligado para o caminho correr."""
    from apps.marketing.services.email_marketing_service import email_marketing_service

    with patch.object(email_marketing_service, 'enabled', True), \
            patch(RESEND, return_value={'id': 'email-teste'}) as envio:
        yield envio


@pytest.fixture
def loja(db):
    dono = get_user_model().objects.create_user(username='dono-convite', password='x')
    return Store.objects.create(
        billing_exempt=True, name='Cê Teste', slug='ce-teste-convite', owner=dono,
    )


@pytest.fixture
def conta(loja):
    conta = WhatsAppAccount.objects.create(
        name='Conta Convite', phone_number_id='PH-CONVITE', waba_id='WABA-CONVITE',
    )
    loja.whatsapp_account = conta
    loja.save(update_fields=['whatsapp_account'])
    perfil = CompanyProfile.objects.get(store=loja)
    CompanyProfile.objects.filter(account=conta).exclude(pk=perfil.pk).delete()
    perfil.account = conta
    perfil.save()
    return conta


@pytest.fixture
def convite_ligado(loja):
    perfil = CompanyProfile.objects.get(store=loja)
    AutoMessage.objects.update_or_create(
        company=perfil, event_type='feedback_request',
        defaults={'name': 'Avaliação', 'message_text': 'Oi {customer_name}, como foi?', 'is_active': True},
    )


def _pedido(loja, **extra):
    dados = {
        'store': loja, 'customer_name': 'Ana Souza', 'customer_phone': TEL,
        'customer_email': EMAIL, 'status': 'delivered', 'payment_status': 'paid',
        'subtotal': 40, 'total': 40, 'source': 'web',
    }
    dados.update(extra)
    return StoreOrder.objects.create(**dados)


def _conversa(conta, modo='auto', janela_aberta=True):
    return Conversation.objects.create(
        account=conta, phone_number=TEL, mode=modo,
        last_customer_message_at=timezone.now() if janela_aberta else None,
    )


def _registro(pedido):
    pedido.refresh_from_db()
    return (pedido.metadata or {}).get('convite_avaliacao') or {}


def _enviada():
    return MagicMock(status=Message.MessageStatus.SENT)


# ── Modo humano (decisão 1) ────────────────────────────────────────────────

@pytest.mark.django_db
class TestModoHumano:
    def test_convite_sai_com_a_conversa_no_modo_humano(self, loja, conta, convite_ligado, resend_ligado):
        _conversa(conta, modo=Conversation.ConversationMode.HUMAN)
        pedido = _pedido(loja)

        with patch(BOTOES, return_value=_enviada()) as botoes:
            request_feedback(str(pedido.id))

        botoes.assert_called_once()
        assert botoes.call_args.kwargs['metadata']['evento'] == 'feedback_request'
        assert _registro(pedido)['canal'] == 'whatsapp'
        resend_ligado.assert_not_called()

    def test_outra_automatica_continua_calada_no_modo_humano(self, conta):
        from apps.automation.mensageiro import enviar_botoes, enviar_texto

        _conversa(conta, modo=Conversation.ConversationMode.HUMAN)

        with patch(BOTOES) as botoes, patch(TEXTO) as texto:
            assert enviar_botoes(conta, TEL, 'Esqueceu algo?', [{'id': 'b', 'title': 'Ver'}],
                                 evento='cart_reminder') is None
            assert enviar_texto(conta, TEL, 'Seu PIX', evento='pix_reminder') is None

        botoes.assert_not_called()
        texto.assert_not_called()


# ── Janela de 24 h (T2) ────────────────────────────────────────────────────

@pytest.mark.django_db
class TestJanela:
    def test_janela_fechada_sem_email_nao_tenta_mensagem_livre(self, loja, conta, convite_ligado,
                                                               resend_ligado, caplog):
        _conversa(conta, janela_aberta=False)
        pedido = _pedido(loja, customer_email='')

        with patch(BOTOES) as botoes, patch(TEXTO) as texto, caplog.at_level('INFO'):
            request_feedback(str(pedido.id))

        botoes.assert_not_called()
        texto.assert_not_called()
        resend_ligado.assert_not_called()
        assert not Message.objects.filter(status=Message.MessageStatus.FAILED).exists()
        assert _registro(pedido)['motivo'] == 'sem_janela'
        assert 'motivo=sem_janela' in caplog.text

    def test_janela_fechada_com_email_vai_por_email(self, loja, conta, convite_ligado, resend_ligado):
        _conversa(conta, janela_aberta=False)
        pedido = _pedido(loja)

        with patch(BOTOES) as botoes:
            request_feedback(str(pedido.id))

        botoes.assert_not_called()
        resend_ligado.assert_called_once()
        registro = _registro(pedido)
        assert registro['canal'] == 'email'
        assert registro['whatsapp'] == 'sem_janela'

    def test_canal_tambem_segura_o_convite_fora_da_janela(self, conta):
        """Defesa no próprio canal: quem chamar `enviar_botoes` com o convite
        fora da janela não gera um 131047."""
        from apps.automation.mensageiro import enviar_botoes

        _conversa(conta, janela_aberta=False)
        with patch(BOTOES) as botoes:
            assert enviar_botoes(conta, TEL, 'Como foi?', [{'id': 'r', 'title': '⭐'}],
                                 evento='feedback_request') is None
        botoes.assert_not_called()

    def test_whatsapp_recusado_cai_no_email(self, loja, conta, convite_ligado, resend_ligado):
        _conversa(conta)
        pedido = _pedido(loja)

        with patch(BOTOES, side_effect=Exception('(#131047) Re-engagement message')):
            request_feedback(str(pedido.id))

        resend_ligado.assert_called_once()
        assert _registro(pedido)['canal'] == 'email'


# ── E-mail (decisão 2) ─────────────────────────────────────────────────────

@pytest.mark.django_db
class TestEmail:
    def test_loja_sem_whatsapp_manda_email_com_o_link_do_pedido(self, loja, convite_ligado, resend_ligado):
        pedido = _pedido(loja)

        request_feedback(str(pedido.id))

        resend_ligado.assert_called_once()
        payload = resend_ligado.call_args.args[0]
        assert payload['to'] == [EMAIL]
        assert 'Cê Teste' in payload['subject']
        assert 'Cê Teste' in payload['from']
        link = f'https://cardapidex.com.br/ce-teste-convite/orders/{pedido.access_token}'
        assert f'href="{link}"' in payload['html']
        assert 'Avaliar meu pedido' in payload['html']
        registro = _registro(pedido)
        assert registro['canal'] == 'email'
        assert registro['whatsapp'] == 'sem_canal'

    def test_cliente_sem_celular_com_email_recebe_email(self, loja, conta, convite_ligado, resend_ligado):
        pedido = _pedido(loja, customer_phone='')

        with patch(BOTOES) as botoes:
            request_feedback(str(pedido.id))

        botoes.assert_not_called()
        resend_ligado.assert_called_once()
        assert _registro(pedido)['whatsapp'] == 'sem_telefone'

    def test_loja_sem_whatsapp_e_cliente_sem_email(self, loja, convite_ligado, resend_ligado):
        pedido = _pedido(loja, customer_email='')

        request_feedback(str(pedido.id))

        resend_ligado.assert_not_called()
        assert _registro(pedido)['motivo'] == 'sem_canal'

    def test_sem_celular_e_sem_email(self, loja, conta, convite_ligado, resend_ligado):
        pedido = _pedido(loja, customer_phone='', customer_email='')

        request_feedback(str(pedido.id))

        resend_ligado.assert_not_called()
        assert _registro(pedido)['motivo'] == 'sem_contato'

    def test_email_inventado_pelo_sistema_nao_conta(self, loja, convite_ligado, resend_ligado):
        pedido = _pedido(loja, customer_email='5563988887701@whatsapp.bot')

        request_feedback(str(pedido.id))

        resend_ligado.assert_not_called()
        assert _registro(pedido)['motivo'] == 'sem_canal'

    def test_cliente_que_saiu_da_lista_de_email_nao_recebe(self, loja, convite_ligado, resend_ligado):
        from apps.marketing.models import Subscriber

        Subscriber.objects.create(store=loja, email=EMAIL.upper(), status='unsubscribed')
        pedido = _pedido(loja)

        request_feedback(str(pedido.id))

        resend_ligado.assert_not_called()
        assert _registro(pedido)['motivo'] == 'recusou_email'

    def test_falha_do_resend_fica_registrada(self, loja, convite_ligado, resend_ligado):
        resend_ligado.side_effect = Exception('resend fora do ar')
        pedido = _pedido(loja)

        request_feedback(str(pedido.id))

        assert _registro(pedido)['motivo'] == 'email_falhou'


# ── Quem não recebe nada ───────────────────────────────────────────────────

@pytest.mark.django_db
class TestNaoConvida:
    @pytest.mark.parametrize('extra, motivo', [
        ({'status': 'cancelled'}, 'cancelado'),
        ({'status': 'preparing'}, 'nao_entregue'),
        ({'metadata': {'is_test': True}}, 'pedido_de_teste'),
        ({'source': 'ifood'}, 'pedido_de_marketplace'),
        ({'source': '99food'}, 'pedido_de_marketplace'),
    ])
    def test_pedido_fora_do_convite(self, loja, conta, convite_ligado, resend_ligado, caplog, extra, motivo):
        _conversa(conta)
        pedido = _pedido(loja, **extra)

        with patch(BOTOES) as botoes, caplog.at_level('INFO'):
            request_feedback(str(pedido.id))

        botoes.assert_not_called()
        resend_ligado.assert_not_called()
        assert _registro(pedido)['motivo'] == motivo
        assert f'motivo={motivo}' in caplog.text

    def test_loja_que_desligou_o_convite(self, loja, conta, convite_ligado, resend_ligado):
        AutoMessage.objects.filter(event_type='feedback_request').update(is_active=False)
        _conversa(conta)
        pedido = _pedido(loja)

        with patch(BOTOES) as botoes:
            request_feedback(str(pedido.id))

        botoes.assert_not_called()
        resend_ligado.assert_not_called()
        assert _registro(pedido)['motivo'] == 'desligado'


# ── Sem duplicar (T4) ──────────────────────────────────────────────────────

@pytest.mark.django_db
class TestSemDuplicar:
    def test_pedido_ja_avaliado(self, loja, conta, convite_ligado, resend_ligado):
        _conversa(conta)
        pedido = _pedido(loja)
        StoreReview.objects.create(store=loja, order=pedido, rating=5)

        with patch(BOTOES) as botoes:
            request_feedback(str(pedido.id))

        botoes.assert_not_called()
        resend_ligado.assert_not_called()
        assert _registro(pedido)['motivo'] == 'ja_avaliado'

    def test_segunda_rodada_nao_manda_de_novo(self, loja, conta, convite_ligado, resend_ligado):
        """Status que volta e vai a 'entregue' agenda outro convite."""
        _conversa(conta)
        pedido = _pedido(loja)

        with patch(BOTOES, return_value=_enviada()) as botoes:
            request_feedback(str(pedido.id))
            request_feedback(str(pedido.id))

        assert botoes.call_count == 1
        resend_ligado.assert_not_called()
        assert _registro(pedido)['canal'] == 'whatsapp'

    def test_convidado_por_email_nao_recebe_de_novo(self, loja, convite_ligado, resend_ligado):
        pedido = _pedido(loja)

        request_feedback(str(pedido.id))
        request_feedback(str(pedido.id))

        resend_ligado.assert_called_once()
        assert _registro(pedido)['canal'] == 'email'

    def test_convite_antigo_no_inbox_conta_como_convidado(self, loja, conta, convite_ligado, resend_ligado):
        """Convites enviados antes do registro no pedido existir."""
        _conversa(conta)
        pedido = _pedido(loja)
        Message.objects.create(
            account=conta, whatsapp_message_id='wamid.convite-antigo', direction='outbound',
            message_type='interactive', status=Message.MessageStatus.READ,
            from_number='5563900000000', to_number=TEL,
            metadata={'evento': 'feedback_request', 'order_id': str(pedido.id)},
        )

        with patch(BOTOES) as botoes:
            request_feedback(str(pedido.id))

        botoes.assert_not_called()
        resend_ligado.assert_not_called()

    def test_convite_antigo_que_falhou_nao_conta(self, loja, conta, convite_ligado, resend_ligado):
        _conversa(conta, janela_aberta=False)
        pedido = _pedido(loja)
        Message.objects.create(
            account=conta, whatsapp_message_id='wamid.convite-falhou', direction='outbound',
            message_type='interactive', status=Message.MessageStatus.FAILED,
            from_number='5563900000000', to_number=TEL,
            metadata={'evento': 'feedback_request', 'order_id': str(pedido.id)},
        )

        request_feedback(str(pedido.id))

        resend_ligado.assert_called_once()


@pytest.mark.django_db
def test_registro_de_convite_no_pedido_segura_o_proximo(loja, conta, convite_ligado, resend_ligado):
    """Tarefa que roda horas depois (a trava do cache já expirou)."""
    _conversa(conta)
    pedido = _pedido(loja, metadata={'convite_avaliacao': {'canal': 'whatsapp'}})

    with patch(BOTOES) as botoes:
        request_feedback(str(pedido.id))

    botoes.assert_not_called()
    resend_ligado.assert_not_called()
    assert _registro(pedido)['canal'] == 'whatsapp'
