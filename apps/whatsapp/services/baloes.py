"""Uma resposta, vários balões — como o dono escreve no WhatsApp (11/12).

O estudo de ~11 mil mensagens dele: uma ideia por mensagem, "Oii" / "Bom dia"
/ "Qual seria o pedido?" em balões separados. A linha em branco é a fronteira;
quebra simples (lista de molhos) fica no mesmo balão.
"""
import re

MAX_BALOES = 3


def baloes(texto: str) -> list[str]:
    partes = [p.strip() for p in re.split(r'\n\s*\n', texto or '') if p.strip()]
    if len(partes) <= MAX_BALOES:
        return partes
    return partes[:MAX_BALOES - 1] + ['\n\n'.join(partes[MAX_BALOES - 1:])]
