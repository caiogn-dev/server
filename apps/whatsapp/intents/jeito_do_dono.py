"""Frases no jeito do dono, para o que o bot responde sem a IA (11/12).

Medido em ~11 mil mensagens dele: "Oii" + "bom dia!", o primeiro nome quando
sabe, "Qual seria o pedido?", "Peço perdão", emoji afetivo só no fim.
"""
from django.utils import timezone


def primeiro_nome(nome: str) -> str:
    nome = (nome or '').strip()
    if not nome or nome.lower() == 'cliente' or not any(c.isalpha() for c in nome):
        return ''
    return nome.split()[0].capitalize()


def periodo_do_dia(agora=None) -> str:
    hora = timezone.localtime(agora).hour if agora else timezone.localtime().hour
    return 'bom dia' if hora < 12 else ('boa tarde' if hora < 18 else 'boa noite')


def saudacao(nome: str = '', agora=None) -> str:
    """"Oii Ana, boa tarde!" — sem nome, "Oii, boa tarde!"."""
    quem = primeiro_nome(nome)
    return f"Oii {quem}, {periodo_do_dia(agora)}!" if quem else f"Oii, {periodo_do_dia(agora)}!"
