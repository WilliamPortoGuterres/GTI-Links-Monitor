"""
Gera o icone.ico do GTI Links Monitor sem depender de bibliotecas externas.

Desenha um "G" estilizado com um ponto de status verde, escrevendo o .ico
diretamente em BMP/DIB — formato que o Windows aceita nativamente.
Rode uma vez; o build.py chama sozinho se o ícone não existir.
"""

import os
import struct

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ICON = os.path.join(BASE_DIR, "icone.ico")

FUNDO = (20, 26, 42)
AZUL = (61, 126, 255)
VERDE = (34, 197, 94)
BRANCO = (235, 240, 250)

# "GTI" desenhado como matriz 16x16: 0=fundo, 1=azul, 2=branco, 3=verde
ARTE = [
    "0000000000000000",
    "0111111111111110",
    "0111111111111110",
    "0112222222221110",
    "0112111111121110",
    "0112111111111110",
    "0112111112221110",
    "0112111111121110",
    "0112111111121110",
    "0112222222121110",
    "0111111111111110",
    "0111111111111110",
    "0111111111133110",
    "0111111111133110",
    "0111111111111110",
    "0000000000000000",
]
CORES = {"0": FUNDO, "1": AZUL, "2": BRANCO, "3": VERDE}


def escala(arte, fator):
    out = []
    for linha in arte:
        ampliada = "".join(c * fator for c in linha)
        out.extend([ampliada] * fator)
    return out


def dib(tamanho):
    """Monta um DIB de 32 bits (BGRA) do tamanho pedido, de baixo para cima."""
    px = escala(ARTE, tamanho // 16)
    linhas = []
    for y in range(tamanho - 1, -1, -1):      # BMP guarda invertido na vertical
        linha = bytearray()
        for x in range(tamanho):
            c = px[y][x]
            r, g, b = CORES[c]
            a = 0 if c == "0" else 255        # fundo transparente
            linha += bytes((b, g, r, a))
        linhas.append(bytes(linha))
    pixels = b"".join(linhas)

    cabecalho = struct.pack("<IiiHHIIiiII", 40, tamanho, tamanho * 2, 1, 32, 0,
                            len(pixels), 0, 0, 0, 0)
    mascara = b"\x00" * (tamanho * 4)         # máscara AND vazia: o alfa manda
    return cabecalho + pixels + mascara


def gerar(destino=ICON):
    tamanhos = [16, 32, 48, 64, 128, 256]
    imagens = [dib(t) for t in tamanhos]

    partes = [struct.pack("<HHH", 0, 1, len(tamanhos))]
    offset = 6 + 16 * len(tamanhos)
    for t, img in zip(tamanhos, imagens):
        partes.append(struct.pack("<BBBBHHII", t % 256, t % 256, 0, 0, 1, 32,
                                  len(img), offset))
        offset += len(img)
    partes.extend(imagens)

    with open(destino, "wb") as f:
        f.write(b"".join(partes))
    return destino


if __name__ == "__main__":
    p = gerar()
    print(f"Ícone gerado: {p} ({os.path.getsize(p)} bytes)")
