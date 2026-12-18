"""Títulos cortos y legibles a partir del nombre de ficha de Amazon/AliExpress
("Dekuri Secador Pelo Profesional, 29 m/s, 130M Iones, AC-Motor 2.0, ...")
para que quepan en la historia sin cortarse a media frase."""
from __future__ import annotations

import re

MAX_LEN = 62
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


_GENERIC_FEATURES = {"unisex", "adulto", "adultos", "1 unidad", "unidad", "talla única"}


def _words_lower(text: str) -> set[str]:
    return {w.lower().strip(",.-") for w in text.split()}


def _feature_from(seg: str, already: set[str]) -> str:
    """Trozo de característica entero. Si empieza repitiendo palabras del
    título se quitan solo esas del principio; si repite casi todo, nada."""
    if len(_clean_segment(seg).split()) != len(seg.split()):
        return ""  # llevaba un código de modelo: no aporta
    words = seg.split()
    repeated = sum(1 for w in words if w.lower().strip(",.-") in already)
    if words and repeated * 2 > len(words):
        return ""
    while words and words[0].lower().strip(",.-") in already:
        words.pop(0)
    while words and words[-1].lower() in _TRAILING_FILLER:
        words.pop()
    while words and words[0].lower() in _TRAILING_FILLER:
        words.pop(0)
    feat = " ".join(words).strip(" ,.-–|:")
    if not feat or feat.lower() in _GENERIC_FEATURES or len(feat) < 2:
        return ""
    # Una unidad suelta ("cm", "ml") o restos sin palabras no son característica.
    if not re.search(r"[^\W\d_]{3,}", feat) and not _SPECS.search(feat):
        return ""
    return feat


def _trim_words(text: str, max_len: int) -> str:
    """Recorta por palabras enteras y sin dejar colgando conectores ni
    números sueltos ("Para mujer 30" -> "Para mujer")."""
    words = text.split()
    while words and len(" ".join(words)) > max_len:
        words.pop()
    while len(words) > 1 and (words[-1].lower() in _TRAILING_FILLER or re.fullmatch(r"[\d.,]+", words[-1])):
        words.pop()
    return " ".join(words).strip(" ,.-–|:")


def short_title(title: str, max_len: int = MAX_LEN) -> str:
    """Nombre del producto + 1-2 características enteras del título
    original, sin cortar nunca a mitad de palabra ni de dato."""
    if not title:
        return title
    base = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title)
    base = re.sub(r"\s+", " ", base).strip()
    raw_segments = [s.strip(" ,.-–|:") for s in _SEPARATORS.split(base)]
    raw_segments = [s for s in raw_segments if s]
    segments = [_clean_segment(s) for s in raw_segments if not _SPECS.fullmatch(s)]
    segments = [s for s in segments if s]
    if not segments:
        return _trim_words(base, max_len)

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
        result = _trim_words(result, max_len)

    # Características: los trozos siguientes del título original (también
    # datos como "42 mm" o "7L"), enteros y sin repetir palabras.
    cleaned_raw = [_clean_segment(s) for s in raw_segments]
    used = cleaned_raw.index(segments[i - 1]) + 1 if segments[i - 1] in cleaned_raw else 1
    features: list[str] = []
    for seg in raw_segments[used:used + 5]:
        if len(features) == 2:
            break
        feat = _feature_from(seg, _words_lower(result) | _words_lower(" ".join(features)))
        if not feat or len(feat.split()) > 6:
            continue
        candidate = ", ".join([result] + features + [feat])
        if len(candidate) <= max_len:
            features.append(feat)
    result = ", ".join([result] + features)

    words = result.split()
    while len(words) > 1 and words[-1].lower() in _TRAILING_FILLER:
        words.pop()
    result = " ".join(words).strip(" ,.-–|:")
    return result[:1].upper() + result[1:]
