"""Canal único das mensagens automáticas.

Seis tarefas chamavam `WhatsAppAPIService` direto: a mensagem saía e não era
gravada — 79 lembretes/reengajamentos enviados em 30 dias, 1 visível nas
conversas do painel (19/09/2026). Aqui tudo passa pelo `MessageService`, que
grava na conversa.

`automatico=True` no metadata impede que o envio conte como "uma pessoa da
loja respondeu" (`last_agent_message_at`), que é o que a Fila humana lê.

Falha do WhatsApp: o `MessageService` grava `status=failed` e repassa a
exceção da Meta, que chega de tipos variados. O canal converte tudo em
`EnvioFalhou` — um tipo só para as tarefas decidirem o retry.
"""


import logging

logger = logging.getLogger(__name__)


class EnvioFalhou(Exception):
    """O WhatsApp recusou ou não respondeu — a tarefa deve tentar de novo."""


def _meta(evento: str, extra: dict | None = None) -> dict:
    """`extra` carrega o contexto do caminho (pedido, origem) sem repetir a
    marcação: `automatico` e `evento` são do canal e não se sobrescrevem."""
    return {**(extra or {}), 'automatico': True, 'evento': evento}


def _conferir(mensagem):
    from apps.whatsapp.models import Message

    if mensagem is None or getattr(mensagem, 'status', None) == Message.MessageStatus.FAILED:
        raise EnvioFalhou(getattr(mensagem, 'error_message', '') or 'envio falhou')
    return mensagem


def _enviar(chamada):
    try:
        mensagem = chamada()
    except EnvioFalhou:
        raise
    except Exception as exc:  # noqa: BLE001 — a Meta levanta de tudo um pouco
        raise EnvioFalhou(str(exc)) from exc
    return _conferir(mensagem)


def _calado(conta, telefone: str, evento: str) -> bool:
    """Modo humano cala a automática — ver `politica.py`."""
    from . import politica

    if politica.silenciado(conta, telefone):
        logger.info('Automática %s não saiu: conversa em modo humano.', evento)
        return True
    return False


def enviar_texto(conta, telefone: str, texto: str, evento: str, extra: dict | None = None):
    """Devolve a mensagem enviada, ou `None` quando a política calou o envio."""
    from apps.whatsapp.services.message_service import MessageService

    if not _passa_no_modo_humano(evento) and _calado(conta, telefone, evento):
        return None

    if _status_fora_da_janela(conta, telefone, evento):
        return None

    return _enviar(lambda: MessageService().send_text_message(
        account_id=str(conta.id), to=telefone, text=texto, metadata=_meta(evento, extra),
    ))


def _e_status_do_pedido(evento: str) -> bool:
    return evento.startswith('order_')


#: O convite de avaliação também passa pelo modo humano (dono, 21/12): 82 de
#: 100 pedidos sem convite em 30 dias estavam em conversa com atendente, e quem
#: está conversando é justamente quem tem a janela aberta e mais responde.
CONVITE_DE_AVALIACAO = 'feedback_request'


def _passa_no_modo_humano(evento: str) -> bool:
    """Status do pedido não é calado pelo modo humano: quem muda o status é o
    próprio atendente, e o cliente ficava sem "saiu para entrega" (Tassiana,
    05/10). O convite de avaliação também não (21/12). As demais automáticas
    seguem a regra de 21/09."""
    return _e_status_do_pedido(evento) or evento == CONVITE_DE_AVALIACAO


def _status_fora_da_janela(conta, telefone: str, evento: str) -> bool:
    """Aviso de status de pedido é mensagem normal e só sai com a janela de
    24 h aberta (dono, 05/10). Fora dela não vai template — custa e, com a
    WABA em 131042, nem sai — e texto livre seria 131047 certo: em 30 dias,
    87 de 87 tentativas fora da janela falharam."""
    from . import janela

    if not _e_status_do_pedido(evento):
        return False
    if janela.aberta(conta, telefone):
        return False
    logger.info('Automática %s não saiu: fora da janela de 24 h.', evento)
    return True


def _janela_aberta(conta, telefone: str, evento: str) -> bool:
    from . import janela

    if janela.aberta(conta, telefone):
        return True
    logger.info('Automática %s não saiu: fora da janela de 24 h.', evento)
    return False


def enviar_botoes(conta, telefone: str, texto: str, botoes: list, evento: str,
                  extra: dict | None = None):
    """Devolve a mensagem enviada, ou `None` quando a política calou o envio."""
    from apps.whatsapp.services.message_service import MessageService

    if not _passa_no_modo_humano(evento) and _calado(conta, telefone, evento):
        return None

    # Convite fora da janela é 131047 certo (23 de 44 em 30 dias até 21/12).
    if evento == CONVITE_DE_AVALIACAO and not _janela_aberta(conta, telefone, evento):
        return None

    return _enviar(lambda: MessageService().send_interactive_buttons(
        account_id=str(conta.id), to=telefone, body_text=texto, buttons=botoes,
        metadata=_meta(evento, extra),
    ))
