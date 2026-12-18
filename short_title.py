"""Títulos cortos y legibles a partir del nombre de ficha de Amazon/AliExpress
("Dekuri Secador Pelo Profesional, 29 m/s, 130M Iones, AC-Motor 2.0, ...")
para que quepan en la historia sin cortarse a media frase."""
from __future__ import annotations

import re

MAX_LEN = 46
_SEPARATORS = re.compile(r"\s+[|\-–—]\s+|:\s+|,\s*|\.\s+|\s+\|\s*|\s*\|\s+|\s+/\s+")
_MODEL_CODE = re.compile(r"^(?=(?:.*\d){2,})(?=.*[A-Za-z])[A-Z0-9][A-Za-z0-9/._-]{3,}$")
_TRAILING_FILLER = {
    "de", "del", "con", "para", "y", "e", "a", "en", "la", "el", "los", "las", "por", "sin", "o", "&", "+", "-", "|",
}
_SPECS = re.compile(
    r"\b\d+([.,]\d+)?\s*(w|mah|gb|tb|mm|cm|ml|l|m/s|kg|g|°c|pulgadas|\"|''|hz|v)\b", re.I
)


# Palabras que dicen QUÉ es el producto. Si el título corto no tiene
# ninguna ("Reebok Viva Speed"), se toma de un trozo posterior.
_PRODUCT_NOUNS = (
    "zapatillas zapatos botas botines sandalias chanclas mochila bolso maleta cartera camiseta camisa "
    "sudadera chaqueta cazadora abrigo pantalón pantalones vaqueros leggings vestido falda pijama bata "
    "calcetines bañador bikini sujetador braguitas calzoncillos gorro bufanda guantes reloj auriculares "
    "altavoz tablet portátil móvil cargador cable funda juego juguete muñeca puzzle peluche libro "
    "secador plancha rizador cepillo freidora cafetera batidora aspirador robot sartén olla set pack "
    "crema sérum perfume colonia champú gel máscara pintalabios paleta cochecito silla lámpara"
).split()


def _has_noun(text: str) -> bool:
    return any(w.lower().strip(",.") in _PRODUCT_NOUNS for w in text.split())


def _clean_segment(seg: str) -> str:
    words = [w for w in seg.split() if not _MODEL_CODE.match(w)]
    return " ".join(words).strip(" ,.-–|:")


def short_title(title: str, max_len: int = MAX_LEN) -> str:
    if not title:
        return title
    base = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title)
    base = re.sub(r"\s+", " ", base).strip()
    segments = [_clean_segment(s) for s in _SEPARATORS.split(base)]
    segments = [s for s in segments if s and not _SPECS.fullmatch(s)]
    if not segments:
        return title[:max_len]

    result = segments[0]
    # Un primer trozo de 1-2 palabras suele ser solo la marca ("Educa",
    # "Reebok Viva Speed"): se completa con el siguiente, que dice qué es.
    i = 1
    while len(result.split()) <= 2 and i < len(segments):
        result = f"{result} {segments[i]}"
        i += 1

    if not _has_noun(result):
        for seg in segments[1:]:
            first = seg.split()[0] if seg.split() else ""
            if first.lower() in _PRODUCT_NOUNS:
                result = f"{first.capitalize()} {result}"
                break

    if len(result) > max_len:
        cut = result[:max_len + 1].rsplit(" ", 1)[0]
        result = cut
    words = result.split()
    while len(words) > 1 and words[-1].lower() in _TRAILING_FILLER:
        words.pop()
    result = " ".join(words).strip(" ,.-–|:")
    return result[:1].upper() + result[1:]
