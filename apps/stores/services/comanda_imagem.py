"""Linhas da comanda → imagem 1 bit (fonte própria, 04/12).

Dono: "deixar mais nítido, negrito, fonte maior e fonte melhor". A fonte
embutida da impressora térmica só muda de tamanho, nunca de desenho; para
trocar a letra o papel sai como bitmap (GS v 0, o mesmo comando do logo).

As linhas são as mesmas de `comanda_linhas` (fonte única do papel e da
prévia): aqui só se decide COMO cada uma é desenhada. Fonte proporcional não
alinha por espaços, então quem precisa de duas pontas manda `pares`.
"""
from __future__ import annotations

import base64
import io
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

_FONTES = Path(__file__).resolve().parent.parent / 'fonts'
_FONTE_TEXTO = _FONTES / 'Archivo-SemiCondensed-SemiBold.ttf'
_FONTE_FORTE = _FONTES / 'Archivo-SemiCondensed-ExtraBold.ttf'

# Pontos por linha da cabeça térmica: 80 mm = 576, 58 mm = 384.
PONTOS = {48: 576, 32: 384}
# Altura (px) de cada tamanho no 80 mm; o 58 mm usa 3/4.
_TAMANHOS = {'rotulo': 21, 'normal': 27, 'alto': 36, 'duplo': 50, 'triplo': 76}
_MARGEM = 8
_FAIXA_POR_VEZ = 240  # linhas de pontos por comando GS v 0: cabe no buffer de qualquer Elgin/Epson


@lru_cache(maxsize=32)
def _fonte(forte: bool, tamanho: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(_FONTE_FORTE if forte else _FONTE_TEXTO), tamanho)


def _tamanho(linha: dict) -> str:
    if linha.get('rotulo'):
        return 'rotulo'
    if (linha.get('escala') or 1) >= 3:
        return 'triplo'
    if linha.get('largura_dupla'):
        return 'duplo'
    if linha.get('altura_dupla'):
        return 'alto'
    return 'normal'


class _Folha:
    def __init__(self, colunas: int):
        self.largura = PONTOS.get(colunas, 576)
        self.fator = self.largura / 576 if self.largura >= 576 else 0.75
        self.img = Image.new('L', (self.largura, 4000), 255)
        self.pena = ImageDraw.Draw(self.img)
        self.y = 0

    def _garante(self, altura: int):
        if self.y + altura + 8 <= self.img.height:
            return
        nova = Image.new('L', (self.largura, max(self.img.height * 2, self.y + altura + 400)), 255)
        nova.paste(self.img, (0, 0))
        self.img, self.pena = nova, ImageDraw.Draw(nova)

    def fonte(self, linha: dict) -> ImageFont.FreeTypeFont:
        nome = _tamanho(linha)
        forte = bool(linha.get('negrito')) or nome in ('rotulo', 'duplo', 'triplo')
        return _fonte(forte, max(14, round(_TAMANHOS[nome] * self.fator)))

    def mede(self, texto: str, fonte, espaco: float = 0) -> int:
        return round(self.pena.textlength(texto, font=fonte) + espaco * max(0, len(texto) - 1))

    def quebra(self, texto: str, fonte, largura: int, espaco: float = 0) -> list[str]:
        """Quebra por palavra na largura em pontos; palavra maior que a linha
        é cortada letra a letra."""
        saida: list[str] = []
        atual = ''
        for palavra in texto.split():
            tentativa = f'{atual} {palavra}' if atual else palavra
            if self.mede(tentativa, fonte, espaco) <= largura:
                atual = tentativa
                continue
            if atual:
                saida.append(atual)
            atual = ''
            while self.mede(palavra, fonte, espaco) > largura and len(palavra) > 1:
                corte = len(palavra)
                while corte > 1 and self.mede(palavra[:corte], fonte, espaco) > largura:
                    corte -= 1
                saida.append(palavra[:corte])
                palavra = palavra[corte:]
            atual = palavra
        if atual:
            saida.append(atual)
        return saida or ['']

    def escreve(self, texto: str, fonte, alinhar: str, *, x0: int = None, x1: int = None,
                cor: int = 0, espaco: float = 0, topo: int = None):
        x0 = _MARGEM if x0 is None else x0
        x1 = self.largura - _MARGEM if x1 is None else x1
        largura = self.mede(texto, fonte, espaco)
        if alinhar == 'centro':
            x = x0 + (x1 - x0 - largura) / 2
        elif alinhar == 'direita':
            x = x1 - largura
        else:
            x = x0
        y = self.y if topo is None else topo
        if not espaco:
            self.pena.text((x, y), texto, font=fonte, fill=cor)
            return
        for letra in texto:
            self.pena.text((x, y), letra, font=fonte, fill=cor)
            x += self.pena.textlength(letra, font=fonte) + espaco

    def altura_da_linha(self, fonte) -> int:
        subida, descida = fonte.getmetrics()
        return round((subida + descida) * 1.08)

    # ── tipos de linha ─────────────────────────────────────────────────────
    def separador(self, linha: dict):
        if linha.get('caixa') == 'topo':
            self.y += 6
            self.caixa_topo = self.y
            self.y += 10
            return
        if linha.get('caixa') == 'base':
            self.y += 8
            espessura = max(3, round(4 * self.fator))
            self.pena.rectangle((_MARGEM, getattr(self, 'caixa_topo', self.y - 40), self.largura - _MARGEM - 1, self.y),
                                outline=0, width=espessura)
            self.y += 12
            return
        self._garante(30)
        meio = self.y + 13
        if (linha.get('texto') or '').startswith('─'):
            self.pena.rectangle((_MARGEM, meio - 1, self.largura - _MARGEM, meio + 1), fill=0)
        else:
            x = _MARGEM
            while x < self.largura - _MARGEM:
                self.pena.rectangle((x, meio - 1, min(x + 9, self.largura - _MARGEM), meio), fill=0)
                x += 16
        self.y += 26

    def espaco(self):
        self.y += round(18 * self.fator)

    def logo(self, logo: dict):
        try:
            largura, altura = int(logo['width']), int(logo['height'])
            dados = base64.b64decode(logo['data'])
        except (KeyError, TypeError, ValueError):
            return
        por_linha = (largura + 7) // 8
        if len(dados) != por_linha * altura:
            return
        # Bitmap ESC/POS: bit 1 = ponto preto. Em PIL '1', bit 1 = branco.
        bitmap = Image.frombytes('1', (por_linha * 8, altura), bytes(255 - b for b in dados))
        self._garante(altura + 10)
        self.img.paste(bitmap.convert('L'), ((self.largura - por_linha * 8) // 2, self.y))
        self.y += altura + 8

    def codigo_barras(self, texto: str):
        """Só na prévia: o papel imprime as barras pelo comando nativo (GS k)."""
        self._garante(90)
        semente = sum(ord(c) * (i + 7) for i, c in enumerate(texto)) or 1
        largura_total = min(self.largura - 2 * _MARGEM, 22 * 11 * 2 + 40)
        x = (self.largura - largura_total) // 2
        fim = x + largura_total
        while x < fim:
            semente = semente * 16807 % 2147483647
            barra = 2 + semente % 5
            self.pena.rectangle((x, self.y, min(x + barra - 1, fim), self.y + 72), fill=0)
            x += barra + 2 + (semente >> 3) % 4
        self.y += 82

    def texto(self, linha: dict):
        fonte = self.fonte(linha)
        rotulo = bool(linha.get('rotulo'))
        espaco = 2.4 * self.fator if rotulo else 0
        alinhar = linha.get('alinhar') or 'esquerda'
        altura = self.altura_da_linha(fonte)
        invertido = bool(linha.get('invertido'))
        bruto = linha.get('texto_puro') if linha.get('caixa') == 'miolo' else linha.get('texto')
        bruto = str(bruto or '')
        recuo = 0
        if not invertido and alinhar == 'esquerda':
            recuo = (len(bruto) - len(bruto.lstrip(' '))) * round(12 * self.fator)
        texto = bruto.strip()
        if rotulo:
            self.y += round(6 * self.fator)

        pares = linha.get('pares')
        if pares and len(pares) == 2 and not invertido:
            self._pares(pares, linha.get('pares_modo') or 'pontas', fonte, altura)
            return

        if invertido:
            alinhar = 'centro' if alinhar == 'centro' or bruto.startswith(' ') else alinhar
            partes = self.quebra(texto, fonte, self.largura - 2 * _MARGEM - 16)
            self._garante(len(partes) * altura + 12)
            topo = self.y
            self.pena.rectangle((0, topo, self.largura - 1, topo + len(partes) * altura + 8), fill=0)
            self.y += 4
            for parte in partes:
                self.escreve(parte, fonte, 'centro' if alinhar == 'centro' else 'esquerda',
                             x0=_MARGEM + 8, x1=self.largura - _MARGEM - 8, cor=255)
                self.y += altura
            self.y += 8
            return

        x0 = _MARGEM + recuo
        for parte in self.quebra(texto, fonte, self.largura - _MARGEM - x0, espaco):
            self._garante(altura)
            self.escreve(parte, fonte, alinhar, x0=x0, espaco=espaco)
            self.y += altura

    def _pares(self, pares: list, modo: str, fonte, altura: int):
        esquerda, direita = (str(x or '') for x in pares)
        self._garante(altura * 2)
        if modo == 'metades':
            meio = self.largura // 2
            for texto, (a, b) in ((esquerda, (_MARGEM, meio)), (direita, (meio, self.largura - _MARGEM))):
                cabe = self.quebra(texto, fonte, b - a)
                self.escreve(cabe[0] if len(cabe) == 1 else texto, fonte, 'centro', x0=a, x1=b)
            self.y += altura
            return
        if modo == 'centro':
            junto = f'{esquerda}   {direita}'
            if self.mede(junto, fonte) <= self.largura - 2 * _MARGEM:
                self.escreve(junto, fonte, 'centro')
                self.y += altura
                return
            for parte in self.quebra(esquerda, fonte, self.largura - 2 * _MARGEM) + [direita]:
                self._garante(altura)
                self.escreve(parte, fonte, 'centro')
                self.y += altura
            return
        # pontas: rótulo à esquerda, valor à direita (modelo clássico)
        largura_valor = self.mede(direita, fonte)
        cabe = self.quebra(esquerda, fonte, self.largura - 2 * _MARGEM - largura_valor - 16)
        self.escreve(direita, fonte, 'direita')
        for parte in cabe:
            self._garante(altura)
            self.escreve(parte, fonte, 'esquerda')
            self.y += altura

    def recorte(self) -> Image.Image:
        return self.img.crop((0, 0, self.largura, max(1, self.y)))


def _desenha(linhas: list[dict], colunas: int, *, previa: bool) -> list:
    """Pedaços em ordem: Image (texto desenhado) ou dict (linha nativa:
    logo, código de barras, corte). Na prévia tudo vira uma imagem só."""
    pedacos: list = []
    folha = _Folha(colunas)

    def fecha():
        nonlocal folha
        if folha.y > 0:
            pedacos.append(folha.recorte())
        folha = _Folha(colunas)

    for linha in linhas:
        tipo = linha.get('tipo') or 'texto'
        if tipo == 'espaco':
            folha.espaco()
        elif tipo == 'separador':
            folha.separador(linha)
        elif tipo == 'corte':
            if previa:
                folha.y += 24
            else:
                fecha()
                pedacos.append(linha)
        elif tipo == 'logo':
            if previa:
                folha.logo(linha.get('logo') or {})
            else:
                fecha()
                pedacos.append(linha)
        elif tipo == 'codigo_barras':
            if previa:
                folha.codigo_barras(str(linha.get('texto') or ''))
            else:
                fecha()
                pedacos.append(linha)
        else:
            folha.texto(linha)
    fecha()
    return pedacos


def bytes_raster(img: Image.Image) -> bytes:
    """Imagem → GS v 0 em faixas (impressora com buffer pequeno não engasga)."""
    largura = img.width
    por_linha = (largura + 7) // 8
    tinta = img.point(lambda v: 255 if v < 140 else 0).convert('1')
    if tinta.width != por_linha * 8:
        larga = Image.new('1', (por_linha * 8, tinta.height), 0)
        larga.paste(tinta, (0, 0))
        tinta = larga
    dados = tinta.tobytes()
    saida = bytearray(b'\x1b\x61\x01')  # centro
    for inicio in range(0, tinta.height, _FAIXA_POR_VEZ):
        altura = min(_FAIXA_POR_VEZ, tinta.height - inicio)
        saida += bytes([0x1D, 0x76, 0x30, 0x00, por_linha & 0xFF, (por_linha >> 8) & 0xFF,
                        altura & 0xFF, (altura >> 8) & 0xFF])
        saida += dados[inicio * por_linha:(inicio + altura) * por_linha]
    return bytes(saida)


def pedacos_para_impressao(linhas: list[dict], colunas: int) -> list:
    return _desenha(linhas, colunas, previa=False)


def png_da_comanda(linhas: list[dict], colunas: int) -> str:
    """Prévia do painel: o papel inteiro como PNG (data URL)."""
    pedacos = _desenha(linhas, colunas, previa=True)
    img = pedacos[0] if pedacos else Image.new('L', (PONTOS.get(colunas, 576), 1), 255)
    tinta = img.point(lambda v: 0 if v < 140 else 255).convert('1')
    buffer = io.BytesIO()
    tinta.save(buffer, format='PNG', optimize=True)
    return 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')
