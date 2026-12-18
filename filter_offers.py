"""Analiza los mensajes de Telegram y se queda solo con las ofertas reales
cuyo descuento sea >= al umbral configurado (por defecto 50%)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from bot import TelegramMessage
from short_title import short_title

# Símbolo de porcentaje: admite tanto "%" como la variante de ancho
# completo "％" que algunos canales de ofertas usan por estética.
_PCT = "[%％]"

# Fuente más fiable del descuento: la propia línea "DESCUENTO: NN%" que
# estos mensajes incluyen casi siempre al principio. Se prueba ANTES que
# cualquier otro patrón porque un "-NN%" suelto puede aparecer en medio de
# la descripción del producto sin ser un descuento (p.ej. "Dosis - 100%
# Creatina Monohidrato Micronizada" describe pureza, no una rebaja).
_DESCUENTO_LABEL_PATTERN = re.compile(rf"descuento\s*[:\-]*\s*(\d{{1,3}})\s*{_PCT}", re.IGNORECASE)
# Descuento con contexto explícito e inequívoco: "-50%", "50% dto",
# "50% OFF", "50% descuento". Se prioriza sobre cualquier "%" suelto en el
# mensaje, porque un mensaje puede incluir otros porcentajes sin relación
# con el descuento (valoraciones, batería, humedad, etc.). Solo se usa si
# no hay línea "DESCUENTO:" explícita (p.ej. las promos de "2ª unidad").
_CONTEXTUAL_DISCOUNT_PATTERN = re.compile(
    rf"-\s*(\d{{1,3}})\s*{_PCT}"
    rf"|(\d{{1,3}})\s*{_PCT}\s*(?:de\s*)?(?:off|dto\.?|descuento|dcto\.?)",
    re.IGNORECASE,
)
# Fallback: cualquier "NN%" suelto, usado solo si no hay ningún patrón con contexto.
_BARE_PERCENT_PATTERN = re.compile(rf"(\d{{1,3}})\s*{_PCT}")

# Promos de "compra 2, la 2ª unidad más barata" (p.ej. "2ª unidad al 70%",
# "2° unidad" con símbolo de grados por error tipográfico, "segunda unidad
# al -70%", o "2️⃣° unidad" con el emoji de teclado "2" — que en realidad
# son DOS caracteres invisibles entre el "2" y el símbolo ordinal: U+FE0F
# (variation selector) + U+20E3 (combinador de teclado)). El "2" delante
# del ordinal es OPCIONAL porque a veces el emoji de teclado se degrada
# del todo (no solo los invisibles) y solo sobrevive el símbolo suelto,
# p.ej. "° unidad al 50%" sin ningún "2" visible — sin este caso aparte,
# esa línea pasaba todos los filtros y se colaba como título literal en
# vez de descartarse, dejando el producto real (unas líneas más abajo)
# sin usar. Se excluyen siempre del pipeline, sin importar el descuento,
# porque no son ofertas de un único producto.
_SECOND_UNIT_PROMO_PATTERN = re.compile(
    r"(?:(?:2\s*)?[ªº°]|2da|segunda)\s*(?:unidad|ud\.?)", re.IGNORECASE
)
# Caracteres invisibles que forman los emojis de teclado ("2️⃣", "3️⃣"...)
# cuando siguen a un dígito normal: se eliminan antes de aplicar los
# patrones de arriba para que "2️⃣°" se reconozca igual que "2°".
_INVISIBLE_EMOJI_MARKS_PATTERN = re.compile(r"[️⃣]")

# Emojis y pictogramas: se eliminan del título porque las fuentes de
# reserva (Arial/DejaVu) no los renderizan y dejan un "tofu box" (□) visible.
_EMOJI_PATTERN = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000026FF"
    "\U00002700-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\U00002190-\U000021FF"
    "⬀-⯿"
    "️"
    "]+",
    flags=re.UNICODE,
)

# Detecta precios tipo "19,99€", "19.99 €", "$25", "25 USD"...
_PRICE_PATTERN = re.compile(r"(\d+[.,]?\d*)\s?(€|\$|EUR|USD)", re.IGNORECASE)
_PRICE_TOKEN = r"\d+[.,]?\d*\s?(?:€|\$|EUR|USD)"
# Separador flexible entre la palabra clave y el precio: admite ":", "::", "-"...
_SEP = r"\s*[:\-]*\s*"
# Precio original: "antes", "era", "precio original", "precio recomendado"
# (PVPR / precio de venta al público recomendado), "precio mediano"...
_ORIGINAL_PRICE_PATTERN = re.compile(
    rf"(?:antes|era|precio\s+original|precio\s+recomendado|precio\s+medi[ao]no?|pvpr?)"
    rf"{_SEP}({_PRICE_TOKEN})",
    re.IGNORECASE,
)
# Precio final: "ahora", "por", "precio final", o un "precio" suelto (pero no
# "precio original"/"precio recomendado"/"precio mediano", que son el precio
# ANTES del descuento).
_FINAL_PRICE_PATTERN = re.compile(
    rf"(?:ahora|por(?:\s+solo)?|precio\s+final|precio(?!\s+(?:original|recomendado|medi[ao]no?)))"
    rf"{_SEP}({_PRICE_TOKEN})",
    re.IGNORECASE,
)


# Código de cupón/descuento: "CÓDIGO: ABC123", "cupón: XYZ9", "code: R85BWRM2"...
_COUPON_PATTERN = re.compile(
    r"(?:c[oó]digo|cup[oó]n|code)\s*[:\-]*\s*([A-Z0-9]{4,15})\b", re.IGNORECASE
)

# Cuando la línea "DESCUENTO: NN%" va seguida de "+ CÓDIGO"/"+ CUPÓN"
# (frecuente en AliExpress), el "NN%" es solo el descuento BASE del
# vendedor, sin aplicar el código — el "Precio" que se muestra en el
# mensaje ya tiene el código aplicado, así que el ahorro real frente a
# "Antes" es mayor que el NN% de la etiqueta. Sin esto, una oferta que de
# verdad llega al 50%+ una vez aplicado el código se descartaría por
# quedarse corta solo con el descuento base (p.ej. "22% + CÓDIGO" cuando
# Precio/Antes ya reflejan un ahorro real del 27%).
_CODE_DISCOUNT_SUFFIX_PATTERN = re.compile(
    rf"descuento\D{{0,10}}\d{{1,3}}\s*{_PCT}\s*\+\s*(?:c[oó]digo|cup[oó]n)",
    re.IGNORECASE,
)

# URL del enlace de afiliado: "ENLACE --> https://...". Cuando el mensaje no
# trae foto/documento subido a Telegram, la imagen suele ser en realidad la
# vista previa automática de este enlace (ver bot.fetch_link_preview_photo).
_ENLACE_URL_PATTERN = re.compile(
    r"(?:enlace|ver\s+promo|ver\s+ofertas?|link)\s*(?:-{0,3}>|→|➡️?|:)?\s*(https?://\S+)", re.IGNORECASE
)
# Respaldo: cualquier enlace de tienda/afiliado que aparezca en el texto.
_AFFILIATE_URL_PATTERN = re.compile(
    r"(https?://(?:link\.bytelix\.com|link\.amazon|amzn\.(?:to|eu)|(?:www\.)?amazon\.[a-z.]+|"
    r"s\.click\.aliexpress\.com|[a-z]+\.aliexpress\.com)/\S+)",
    re.IGNORECASE,
)
_NON_SHOP_URL_PATTERN = re.compile(r"whatsapp\.com|t\.me/|telegram\.me|instagram\.com", re.IGNORECASE)


def detect_platform(url: Optional[str]) -> str:
    """Identifica la tienda de un enlace de afiliado a partir de su dominio.

    Todo el histórico del canal usa solo dos dominios de enlace: los de
    Amazon van siempre por "link.bytelix.com" (o directamente
    "amazon.es/..." en algún caso suelto) y los de AliExpress por
    "s.click.aliexpress.com" — es una señal 100% fiable, sin mezcla.
    """
    if not url:
        return "unknown"
    host = url.lower()
    if "aliexpress" in host:
        return "aliexpress"
    if "bytelix" in host or "amazon." in host:
        return "amazon"
    return "unknown"


@dataclass
class Offer:
    message_id: int
    title: str
    discount_percent: int
    text: str
    original_price: Optional[str] = None
    final_price: Optional[str] = None
    photo_file_id: Optional[str] = None
    coupon_code: Optional[str] = None
    source_url: Optional[str] = None
    size: Optional[str] = None
    affiliate_url: Optional[str] = None
    is_second_unit: bool = False
    # Comentario personal del canal antes del bloque de descuento (p.ej.
    # "Os aviso que van A VOLAR!", "Rápido, quedan pocas"): se muestra en
    # la imagen como una nota aparte, no como parte del título.
    personal_note: Optional[str] = None
    # Reseña de una clienta sobre un producto ya publicado antes (mismo
    # enlace de afiliado que una oferta anterior): se resalta en la imagen
    # en vez de generarse como si fuera un producto nuevo.
    is_customer_review: bool = False
    review_quote: Optional[str] = None
    # Imagen de vista previa que fija el canal (p.ej. img.bytelix.com): foto
    # del producto dentro de su plantilla con precio. Solo se usa de
    # respaldo, recortando la zona del producto, cuando Amazon/AliExpress
    # no dejan descargar la foto limpia (ver bot.crop_channel_preview_photo).
    preview_image_url: Optional[str] = None
    # Promos sin descuento sobre un producto concreto ("2x1", "3x2",
    # "PROMO"): el renderer muestra esta etiqueta en lugar de "-NN%".
    promo_label: Optional[str] = None
    # "personal" (la administradora enseña algo que se ha comprado, con
    # enlace) o "clienta" (reseña de una clienta, normalmente sin enlace).
    review_kind: Optional[str] = None


def extract_enlace_url(text: str) -> Optional[str]:
    """Devuelve la URL del enlace de afiliado ("ENLACE --> ...") del mensaje, si hay una."""
    for match in _ENLACE_URL_PATTERN.finditer(text):
        url = match.group(1).strip()
        if not _NON_SHOP_URL_PATTERN.search(url):
            return url
    match = _AFFILIATE_URL_PATTERN.search(text)
    return match.group(1).strip() if match else None


def extract_coupon_code(text: str) -> Optional[str]:
    """Devuelve el código de cupón/descuento mencionado en el mensaje, si hay alguno."""
    match = _COUPON_PATTERN.search(text)
    return match.group(1).upper() if match else None


def extract_discount_percent(text: str) -> Optional[int]:
    """Devuelve el porcentaje de descuento detectado en el texto, o None.

    Prioriza la línea "DESCUENTO: NN%" explícita, que es la fuente más
    fiable. Si no existe, prueba los "%" con contexto explícito de
    descuento (p.ej. "-50%", "50% dto", "50% OFF") — pero OJO, un "-NN%"
    suelto puede aparecer en la descripción del propio producto sin ser un
    descuento, así que esto es solo un respaldo. Si el mensaje no tiene
    ninguno, recurre como último recurso al primer "NN%" suelto que
    aparezca (para no descartar ofertas escritas de forma más libre, como
    las promos de "2ª unidad"), asumiendo que suele ser el dato más
    relevante mencionado primero.
    """
    label_match = _DESCUENTO_LABEL_PATTERN.search(text)
    if label_match:
        try:
            value = int(label_match.group(1))
        except (TypeError, ValueError):
            value = None
        if value is not None and 0 < value <= 100:
            return value

    contextual_values = []
    for match in _CONTEXTUAL_DISCOUNT_PATTERN.finditer(text):
        raw_value = match.group(1) or match.group(2)
        try:
            value = int(raw_value)
        except (TypeError, ValueError):
            continue
        if 0 < value <= 100:
            contextual_values.append(value)
    if contextual_values:
        return max(contextual_values)

    bare_match = _BARE_PERCENT_PATTERN.search(text)
    if bare_match:
        try:
            value = int(bare_match.group(1))
        except (TypeError, ValueError):
            return None
        if 0 < value <= 100:
            return value
    return None


def _price_to_float(price: str) -> Optional[float]:
    """Convierte un texto de precio (p.ej. '1.234,56€', '19,99 €', '$25') a float."""
    number = re.sub(r"[^\d.,]", "", price)
    if not number:
        return None
    if "," in number and "." in number:
        # Formato europeo: "." separador de miles, "," decimal.
        number = number.replace(".", "").replace(",", ".")
    elif "," in number:
        number = number.replace(",", ".")
    try:
        return float(number)
    except ValueError:
        return None


def extract_prices(text: str) -> tuple[Optional[str], Optional[str]]:
    """Intenta extraer (precio_original, precio_final) del texto del mensaje.

    Primero busca precios junto a palabras clave ("antes"/"ahora"), ya que
    en texto libre el orden de aparición no siempre coincide con el orden
    original/final. Si no encuentra palabras clave, recurre a la posición
    (primer precio = original, segundo = final).

    Si ambos precios se detectan pero el "final" no es menor que el
    "original" (señal de que el parser cogió números equivocados del
    mensaje), se descartan ambos en vez de mostrar datos contradictorios.
    """
    original_match = _ORIGINAL_PRICE_PATTERN.search(text)
    final_match = _FINAL_PRICE_PATTERN.search(text)
    original = original_match.group(1).strip() if original_match else None
    final = final_match.group(1).strip() if final_match else None

    if not original and not final:
        prices = [m.group(0).strip() for m in _PRICE_PATTERN.finditer(text)]
        if len(prices) >= 2:
            original, final = prices[0], prices[1]
        elif len(prices) == 1:
            original, final = None, prices[0]

    if original and final:
        original_value = _price_to_float(original)
        final_value = _price_to_float(final)
        if original_value is not None and final_value is not None and final_value >= original_value:
            return None, None

    return original, final


# Líneas de metadatos (descuento, precios, enlaces...) que no son el nombre
# del producto y por tanto deben ignorarse al elegir el título. Ancladas al
# inicio de línea porque suelen abrir la línea con una etiqueta clara.
_SKIP_TITLE_LINE_PATTERN = re.compile(
    r"^(?:descuento|precio\b|antes\b|ahora\b|enlace\b|link\b|pvpr?\b|"
    r"c[oó]digo\b|cup[oó]n\b|code\b|"
    r"los\s+m[aá]s\s+vendidos|"
    r"selecciona\b|os\s+dejo\s+un\s+enlace)",
    re.IGNORECASE,
)
# Frases de referencia de precio que pueden aparecer en cualquier punto de
# la línea (no solo al principio), típicas de trackers de precio tipo
# Keepa/CamelCamelCamel: "El precio más bajo...", "mínimo histórico"...
_SKIP_TITLE_CONTAINS_PATTERN = re.compile(
    r"precio\s+m[aá]s\s+(?:bajo|alto)|precio\s+m[ií]nimo|"
    r"m[ií]nimo\s+hist[oó]rico|seg[uú]n\s+keepa|camelcamelcamel",
    re.IGNORECASE,
)
# Líneas que son solo un valor suelto (un "-58%" o un "229,99€" sin más
# texto alrededor): tampoco son el nombre del producto.
_BARE_VALUE_LINE_PATTERN = re.compile(
    rf"^(?:-?\s*\d{{1,3}}\s*{_PCT}|{_PRICE_TOKEN})\s*$", re.IGNORECASE
)


# Talla de ropa/calzado: letra estándar (XS/S/M/L/XL/XXL/XXXL) como
# segmento suelto (normalmente al final, tras la última coma), o precedida
# de "talla"/"t." explícitamente (para tallas numéricas de calzado, ya que
# un número suelto sin ese prefijo podría ser cualquier otra cosa, p.ej.
# "1450g" o "48 rollos").
_LETTER_SIZE_PATTERN = re.compile(r"^(X{0,3}S|M|L|X{1,3}L)$", re.IGNORECASE)
_LABELED_SIZE_PATTERN = re.compile(r"^tallas?\s*:?\s*([A-Za-z0-9./-]+)$", re.IGNORECASE)
_EU_SIZE_PATTERN = re.compile(r"^(?:EU\s*(\d{2}(?:[.,]5)?(?:\s*(?:1/3|2/3))?)|(\d{2}(?:[.,]5)?(?:\s*(?:1/3|2/3))?)\s*EU)$", re.IGNORECASE)


def extract_size_from_title(title: str) -> tuple[str, Optional[str]]:
    """Si el título termina en un segmento que es una talla (p.ej. "..., S"
    o "..., Talla 42"), lo separa y devuelve (título_sin_talla, talla).
    Si no encuentra ninguna, devuelve el título tal cual y size=None.
    """
    segments = [s.strip() for s in title.split(",")]
    if len(segments) < 2:
        return title, None

    last = segments[-1]
    size = None
    if _LETTER_SIZE_PATTERN.match(last):
        size = last.upper()
    else:
        labeled = _LABELED_SIZE_PATTERN.match(last)
        eu = _EU_SIZE_PATTERN.match(last)
        if labeled:
            size = labeled.group(1).upper()
        elif eu:
            size = (eu.group(1) or eu.group(2)).replace(".", ",")

    if size is None:
        return title, None

    cleaned = ", ".join(segments[:-1]).strip()
    return (cleaned or title), size


# Línea que marca el inicio del bloque de oferta "estándar" (descuento,
# precio, foto, enlace...). Cualquier línea ANTES de esta, en mensajes que
# la tienen, es un comentario personal añadido a mano (p.ej. "Os aviso que
# van A VOLAR!", "Recién recibiditos!!"), no parte del nombre del producto.
# Ancla a "descuento" seguido de un número y "%" (la línea de plantilla real,
# "DESCUENTO: 71%..."), no a cualquier frase que solo mencione la palabra de
# pasada (p.ej. "Ojo que tiene un descuento directo del vendedor...").
_DESCUENTO_LINE_PATTERN = re.compile(rf"descuento\D{{0,15}}\d{{1,3}}\s*{_PCT}", re.IGNORECASE)


def extract_personal_note(text: str) -> tuple[str, Optional[str]]:
    """Si el mensaje tiene líneas propias antes del bloque estándar de
    oferta (antes de la línea "DESCUENTO: NN%"), las separa como nota
    personal y devuelve (texto_sin_esas_líneas, nota). Si no hay ninguna,
    devuelve el texto tal cual y nota=None.
    """
    lines = text.splitlines()
    descuento_idx = next((i for i, l in enumerate(lines) if _DESCUENTO_LINE_PATTERN.search(l)), None)
    if not descuento_idx:  # None (no encontrada) o 0 (sin preámbulo): nada que separar
        return text, None

    preamble = [_EMOJI_PATTERN.sub("", l).strip() for l in lines[:descuento_idx]]
    preamble = [l for l in preamble if l]
    if not preamble:
        return text, None

    note = " ".join(preamble)
    remaining = "\n".join(lines[descuento_idx:])
    return remaining, note


# "2x1", "3 x 2", "2❌1" (emoji de cruz), "2×1"...
_MULTIBUY_PATTERN = re.compile(r"(?<!\d)([2-9])\s*[xX×❌✖]\s*([1-9])(?!\d)")
_FREE_UNIT_PATTERN = re.compile(r"(?:uno|una|1)\s+gratis", re.IGNORECASE)
_GENERIC_PROMO_PATTERN = re.compile(
    r"ver\s+promo|cupones|c[oó]digos?\s+promo|promoci[oó]n|de\s+la\s+promo"
    r"|descuento\s+extra|\d{1,2}\s*%\s*extra|las\s+ofertas|todas\s+las\s+ofertas",
    re.IGNORECASE,
)
# Sorteos del canal ("SORTEO ESPECIAL NAVIDAD", "nuevo sorteo"). \b evita
# que cuente el nombre del canal (superchollazosysorteos, _y_sorteos).
_SORTEO_PATTERN = re.compile(r"\bsorteo\b", re.IGNORECASE)
_SORTEO_PRIZE_PATTERN = re.compile(r"\bganar\s+([^?!\n]{3,40})", re.IGNORECASE)


def _sorteo_title(text: str) -> str:
    """'Sorteo especial Navidad: tele de 65"' a partir del texto."""
    first = ""
    for line in text.splitlines():
        clean = re.sub(r"\s+", " ", _EMOJI_PATTERN.sub("", line)).strip(" !¡")
        if clean:
            first = clean
            break
    if not _SORTEO_PATTERN.search(first):
        first = "Sorteo"
    first = first[:1].upper() + first[1:].lower()
    first = re.sub(r"\bnavidad\b", "Navidad", first)
    m = _SORTEO_PRIZE_PATTERN.search(text)
    if m:
        prize = re.sub(r"^(?:un[ao]?|el|la)\s+", "", m.group(1).strip()).rstrip(" .")
        return f"{first}: {prize}"
    return first


_SELF_PROMO_PATTERN = re.compile(r"whatsapp\.com/channel|s[ií]guenos\s+(?:tambi[eé]n\s+)?en", re.IGNORECASE)


# Frases de la administradora enseñando su propia compra.
_PERSONAL_REVIEW_PATTERN = re.compile(
    r"\b(?:me\s+he\s+comprado|lo\s+he\s+pedido|me\s+ha\s+llegado|me\s+lo\s+he|he\s+cogido|he\s+pedido|"
    r"ya\s+lo\s+tengo|paquetitos?\s+de\s+hoy|mi\s+compra)",
    re.IGNORECASE,
)


def detect_promo_label(text: str) -> Optional[str]:
    """Etiqueta para promos que no son un descuento sobre un único producto:
    "2x1", "3x2", "2ª UNIDAD" o "PROMO" (cupones, "VER PROMO"...). None si
    el mensaje no parece una promo."""
    clean = _INVISIBLE_EMOJI_MARKS_PATTERN.sub("", text)
    m = _MULTIBUY_PATTERN.search(clean)
    if m:
        return f"{m.group(1)}x{m.group(2)}"
    if _FREE_UNIT_PATTERN.search(clean):
        return "2x1"
    if _SECOND_UNIT_PROMO_PATTERN.search(clean):
        return "2ª UNIDAD"
    if _GENERIC_PROMO_PATTERN.search(clean):
        return "PROMO"
    return None


def _promo_title(text: str, label: Optional[str] = None) -> str:
    """En las promos el producto suele ir en la línea que empieza por 🔥,
    después de las instrucciones ("SELECCIONA DOS PRODUCTOS..."). Si no
    hay, se usa el título normal."""
    for raw_line in (text.splitlines() if label != "PROMO" else []):
        if raw_line.strip().startswith("🔥"):
            line = re.sub(r"\s+", " ", _EMOJI_PATTERN.sub("", raw_line)).strip()
            if line:
                return line
    title = build_title(text)
    clean = _INVISIBLE_EMOJI_MARKS_PATTERN.sub("", title)
    # Una línea que es solo "2❌1!" no sirve de título.
    if _MULTIBUY_PATTERN.fullmatch(re.sub(r"[^\w❌×]", "", clean)):
        return "Promo especial"
    return title


def build_title(text: str) -> str:
    """Usa la primera línea que parezca el nombre del producto como título.

    Ignora líneas vacías, de emoji suelto, o que sean metadatos típicos de
    estos canales (descuento, precio, precio recomendado, enlaces, precio
    de referencia histórico...), ya que en muchos mensajes el nombre del
    producto no es la primera línea. No trunca por longitud: eso lo decide
    el renderer según lo que quepa realmente en 2 líneas de la imagen.
    """
    for raw_line in text.strip().splitlines():
        line = _EMOJI_PATTERN.sub("", raw_line)
        line = re.sub(r"\s+", " ", line).strip()
        if not line:
            continue
        if _SKIP_TITLE_LINE_PATTERN.match(line):
            continue
        if _SECOND_UNIT_PROMO_PATTERN.search(line):
            continue
        if _SKIP_TITLE_CONTAINS_PATTERN.search(line):
            continue
        if _BARE_VALUE_LINE_PATTERN.match(line):
            continue
        if line.lower().startswith(("http://", "https://", "www.")):
            continue
        return line
    return "Oferta especial"


def _extract_review_quote(text: str) -> str:
    """Construye la cita a mostrar en la caja "RESEÑA DE CLIENTA": todo el
    texto del mensaje antes de la línea "ENLACE -->" (si la hay), sin
    emojis, colapsado en una sola línea. Nunca se inventa texto — es
    literalmente lo que escribió la clienta/el canal."""
    lines = text.splitlines()
    enlace_idx = next(
        (i for i, l in enumerate(lines) if l.strip().lower().startswith("enlace")), None
    )
    relevant = lines[:enlace_idx] if enlace_idx is not None else lines
    cleaned = [_EMOJI_PATTERN.sub("", l).strip() for l in relevant]
    cleaned = [l for l in cleaned if l]
    return " ".join(cleaned) or "¡Recibido!"


def filter_offers(
    messages: list[TelegramMessage],
    min_discount_percent: int = 50,
    min_discount_percent_aliexpress: Optional[int] = None,
) -> list[Offer]:
    """Filtra los mensajes y devuelve solo las ofertas con descuento suficiente.

    El umbral mínimo depende de la tienda de origen (ver `detect_platform`):
    los enlaces de AliExpress usan `min_discount_percent_aliexpress` si se
    indica (umbral más bajo, a petición del usuario), y el resto
    (Amazon o desconocido) usa `min_discount_percent`.

    Las promos de "2ª unidad" (compra 2, la segunda más barata) se
    incluyen igual que el resto, pero marcadas con `is_second_unit=True`
    para que el renderer lo indique claramente (no son un descuento sobre
    un único producto, sino sobre la segunda unidad).

    Reseñas de clienta con foto "casera" (subida de verdad a Telegram,
    `msg.photo_file_id`, no la foto de catálogo que se saca de la página
    de Amazon/AliExpress) y SIN la estructura formal de oferta
    ("DESCUENTO: NN%" + precios) se incluyen SIEMPRE, sin importar el
    descuento ni la plataforma — a petición expresa del usuario: quiere
    subir esos posts igual, porque son reseñas reales de clientas. (Un
    intento anterior de detectarlas por enlace de afiliado repetido se
    descartó porque disparaba con cualquier producto que compartiera el
    mismo short-link, generando reseñas inventadas; esta señal — foto
    real + ausencia de estructura de precio — es distinta y no tiene ese
    problema.) Solo funciona si el mensaje llega por Bot API: el barrido
    web de respaldo nunca trae la foto adjunta, solo el texto.

    La foto de cada oferta normal viene siempre en el propio mensaje
    (`msg.photo_file_id`, ver `bot.py` para cómo se extrae, incluyendo el
    caso de imágenes enviadas como documento en vez de foto comprimida).
    """
    # Un mismo mensaje puede llegar dos veces con el mismo message_id si el
    # canal lo edita (Telegram entrega el original como "channel_post" y la
    # edición como "edited_channel_post" aparte) — nos quedamos solo con la
    # versión más reciente de cada id para no generar/enviar la oferta dos
    # veces.
    deduped: dict[int, TelegramMessage] = {}
    for msg in messages:
        deduped[msg.message_id] = msg
    ordered = sorted(deduped.values(), key=lambda m: m.message_id)
    offers: list[Offer] = []
    for msg in ordered:
        if not msg.text:
            continue

        # Normaliza cuanto antes los caracteres invisibles que forman los
        # emojis de teclado ("2️⃣"), para que todos los patrones de abajo
        # vean "2° unidad" tal cual, sin depender de tratarlo aparte.
        text = _INVISIBLE_EMOJI_MARKS_PATTERN.sub("", msg.text)
        is_second_unit = bool(_SECOND_UNIT_PROMO_PATTERN.search(text))

        discount = extract_discount_percent(text)
        original_price, final_price = extract_prices(text)
        if discount is not None and _CODE_DISCOUNT_SUFFIX_PATTERN.search(text):
            orig_val = _price_to_float(original_price) if original_price else None
            final_val = _price_to_float(final_price) if final_price else None
            if orig_val and final_val and orig_val > final_val:
                real_pct = round((orig_val - final_val) / orig_val * 100)
                discount = max(discount, real_pct)

        enlace_url = extract_enlace_url(text)
        platform = detect_platform(enlace_url or msg.preview_url)
        threshold = (
            min_discount_percent_aliexpress
            if platform == "aliexpress" and min_discount_percent_aliexpress is not None
            else min_discount_percent
        )

        has_descuento_line = bool(_DESCUENTO_LINE_PATTERN.search(text))
        # Mensajes con foto y sin línea "DESCUENTO: NN%": antes TODOS se
        # tomaban por reseñas de clienta, pero muchos son promos (2x1, 3x2,
        # 2ª unidad, "VER PROMO", cupones) o autopromoción del canal.
        is_sorteo = not has_descuento_line and bool(_SORTEO_PATTERN.search(text))
        if msg.photo_file_id and not has_descuento_line and not is_sorteo and _SELF_PROMO_PATTERN.search(text):
            continue  # "síguenos en WhatsApp/Telegram": no es una oferta
        promo_label = None
        review_kind = None
        if is_sorteo:
            promo_label = "SORTEO"
        elif not has_descuento_line:
            promo_label = detect_promo_label(text)
        is_customer_review = bool(msg.photo_file_id) and not has_descuento_line and promo_label is None
        if promo_label is None and not is_customer_review and (discount is None or discount < threshold):
            continue

        photo_file_id = msg.photo_file_id

        text_for_title, personal_note = extract_personal_note(text)
        if is_sorteo:
            title, size, review_quote, discount = _sorteo_title(text), None, None, 0
        elif promo_label is not None:
            title, size = extract_size_from_title(_promo_title(text_for_title, promo_label))
            title = short_title(title)
            review_quote = None
            if discount is None:
                discount = 0
            if promo_label == "2ª UNIDAD":
                # Badge "2ª UNIDAD -NN%" del renderer (is_second_unit).
                is_second_unit = True
                promo_label = None if discount else "2ª UNIDAD"
        elif is_customer_review:
            review_kind = "personal" if (enlace_url or _PERSONAL_REVIEW_PATTERN.search(text)) else "clienta"
            title = "Reseña personal" if review_kind == "personal" else "Reseña de clienta"
            size = None
            review_quote = _extract_review_quote(text_for_title)
            if discount is None:
                discount = 0
        else:
            title, size = extract_size_from_title(build_title(text_for_title))
            title = short_title(title)
            review_quote = None

        offers.append(
            Offer(
                message_id=msg.message_id,
                title=title,
                discount_percent=discount,
                text=text.strip(),
                original_price=original_price,
                final_price=final_price,
                photo_file_id=photo_file_id,
                coupon_code=extract_coupon_code(text),
                # El enlace "ENLACE -->" redirige a la página real del
                # producto (Amazon/AliExpress), cuya propia og:image es la
                # foto limpia del producto — más simple y fiable que
                # perseguir la vista previa personalizada del mensaje.
                source_url=enlace_url or msg.preview_url,
                size=size,
                is_second_unit=is_second_unit,
                is_customer_review=is_customer_review,
                review_quote=review_quote,
                # El enlace de afiliado real, tal cual aparece en el
                # mensaje — para compartir con los seguidores (distinto de
                # `source_url`, que puede caer a una URL de imagen si no
                # hay "ENLACE -->" en el texto).
                affiliate_url=enlace_url,
                personal_note=personal_note,
                preview_image_url=msg.preview_url,
                promo_label=promo_label,
                review_kind=review_kind,
            )
        )
    return offers
