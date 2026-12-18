"""Genera, con Pillow, una imagen PNG de 1080x1920 (formato historia de
Instagram) por cada oferta válida. Este módulo solo crea el fichero PNG
en disco (carpeta `output/`); en ningún caso publica nada en Instagram.

Diseño: barra superior negra con marca, badge de descuento rojo rotado,
precio grande + precio anterior tachado, código de cupón opcional, título
del producto con barra roja lateral, foto de producto recortada (sin
bordes blancos sobrantes) dentro de una tarjeta con esquinas redondeadas,
y barra inferior roja con la marca.

Fuentes: usa "Outfit" (Bold/Regular) y "Work Sans Italic" si están
disponibles en las rutas de `config.yaml` (font_bold_path,
font_regular_path, font_italic_path). Si no existen, cae automáticamente
a una fuente del sistema visualmente cercana (Avenir Next / Helvetica
Neue / Arial) para que el proyecto funcione igualmente.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont, ImageOps

from filter_offers import Offer

logger = logging.getLogger(__name__)

# Fuentes del sistema usadas si no se configura una TTF propia (Outfit /
# Work Sans). Se prueban en orden; Avenir Next da el acabado más cercano
# de los disponibles de forma nativa en macOS.
_FONT_FALLBACKS: dict[str, list[tuple[str, Optional[int]]]] = {
    "bold": [
        ("Avenir Next.ttc", 0),  # Avenir Next Bold
        ("HelveticaNeue.ttc", 1),  # Helvetica Neue Bold
        ("Arial Bold.ttf", None),
        ("DejaVuSans-Bold.ttf", None),
    ],
    "regular": [
        ("Avenir Next.ttc", 7),  # Avenir Next Regular
        ("HelveticaNeue.ttc", 0),  # Helvetica Neue Regular
        ("Arial.ttf", None),
        ("DejaVuSans.ttf", None),
    ],
    "italic": [
        ("Avenir Next.ttc", 4),  # Avenir Next Italic
        ("HelveticaNeue.ttc", 2),  # Helvetica Neue Italic
        ("Arial Italic.ttf", None),
    ],
}

_missing_font_warned: set[str] = set()


_MAX_UPSCALE = 1.6


def _load_font(custom_path: Optional[str], size: int, weight: str = "bold") -> ImageFont.ImageFont:
    """Carga la fuente configurada (Outfit/Work Sans); si no existe, cae a
    una fuente del sistema visualmente próxima, avisando una sola vez."""
    if custom_path:
        if Path(custom_path).exists():
            return ImageFont.truetype(custom_path, size)
        if custom_path not in _missing_font_warned:
            logger.warning(
                "No se encontró la fuente '%s' configurada en config.yaml; "
                "usando una fuente del sistema como sustituto. Descárgala "
                "y colócala en esa ruta para un acabado idéntico al diseño.",
                custom_path,
            )
            _missing_font_warned.add(custom_path)

    for font_name, index in _FONT_FALLBACKS.get(weight, _FONT_FALLBACKS["regular"]):
        try:
            if index is not None:
                return ImageFont.truetype(font_name, size, index=index)
            return ImageFont.truetype(font_name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> list[str]:
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        trial = f"{current} {word}".strip()
        if draw.textlength(trial, font=font) <= max_width:
            current = trial
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def _draw_brand_bars(draw: ImageDraw.ImageDraw, canvas: Image.Image, colors: dict, brand: dict, fonts) -> None:
    width, height = canvas.size
    topbar_h = brand["topbar_h"]
    bottombar_h = brand["bottombar_h"]

    # Barra superior negra con circulo rojo + iniciales + nombre de marca.
    draw.rectangle([0, 0, width, topbar_h], fill=colors["ink"])
    bcx, bcy, br = 75, topbar_h // 2, 34
    draw.ellipse([bcx - br, bcy - br, bcx + br, bcy + br], fill=colors["red"])
    f_initials = fonts["bold"](26)
    ibox = draw.textbbox((0, 0), brand["initials"], font=f_initials)
    draw.text(
        (bcx - (ibox[2] - ibox[0]) / 2 - ibox[0], bcy - (ibox[3] - ibox[1]) / 2 - ibox[1]),
        brand["initials"],
        font=f_initials,
        fill="#ffffff",
    )
    f_brand = fonts["bold"](32)
    bx, by = bcx + br + 24, topbar_h // 2
    b1box = draw.textbbox((0, 0), brand["name_white"], font=f_brand)
    draw.text((bx, by - (b1box[3] - b1box[1]) / 2 - b1box[1]), brand["name_white"], font=f_brand, fill="#ffffff")
    b1w = draw.textlength(brand["name_white"], font=f_brand)
    draw.text(
        (bx + b1w, by - (b1box[3] - b1box[1]) / 2 - b1box[1]),
        f" {brand['name_red']}",
        font=f_brand,
        fill=colors["red"],
    )

    # Barra inferior roja con el nombre de marca centrado.
    draw.rectangle([0, height - bottombar_h, width, height], fill=colors["red"])
    f_bottom = fonts["bold"](28)
    bottom_text = f"{brand['name_white']}  {brand['name_red']}"
    btb = draw.textbbox((0, 0), bottom_text, font=f_bottom)
    btw = btb[2] - btb[0]
    draw.text(
        ((width - btw) / 2 - btb[0], height - bottombar_h + (bottombar_h - (btb[3] - btb[1])) / 2 - btb[1]),
        bottom_text,
        font=f_bottom,
        fill="#ffffff",
    )


def _paste_rotated_badge(canvas: Image.Image, draw: ImageDraw.ImageDraw, text: str, x: int, y: int, font, fill: str) -> int:
    """Dibuja una etiqueta rotada -3° (como un sello) y devuelve su alto."""
    pbox = draw.textbbox((0, 0), text, font=font)
    pw, ph = pbox[2] - pbox[0], pbox[3] - pbox[1]
    pad_x, pad_y = 34, 20
    tag_w, tag_h = int(pw + pad_x * 2), int(ph + pad_y * 2)
    tag_img = Image.new("RGBA", (tag_w + 40, tag_h + 40), (0, 0, 0, 0))
    td = ImageDraw.Draw(tag_img)
    td.rounded_rectangle([20, 20, 20 + tag_w, 20 + tag_h], radius=16, fill=fill)
    td.text((20 + pad_x - pbox[0], 20 + pad_y - pbox[1]), text, font=font, fill="#ffffff")
    tag_img = tag_img.rotate(-3, expand=True, resample=Image.BICUBIC)
    canvas.paste(tag_img, (x - 20, y - 20), tag_img)
    return tag_h


def _draw_boxed_note(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    max_w: int,
    label: Optional[str],
    body: str,
    font_label,
    font_body,
    bg: str,
    text_color: str,
) -> int:
    """Dibuja una caja redondeada con una etiqueta en negrita opcional y un
    texto (envuelto a `max_w`) debajo. Devuelve el alto total dibujado."""
    pad_x, pad_y, gap = 24, 18, 8
    inner_w = max_w - pad_x * 2
    lines = _wrap_text(draw, body, font_body, inner_w)

    label_h = 0
    if label:
        lbox = draw.textbbox((0, 0), label, font=font_label)
        label_h = (lbox[3] - lbox[1]) + gap

    line_h = 40
    box_h = pad_y * 2 + label_h + line_h * len(lines)
    draw.rounded_rectangle([x, y, x + max_w, y + box_h], radius=14, fill=bg)

    ty = y + pad_y
    if label:
        lbox = draw.textbbox((0, 0), label, font=font_label)
        draw.text((x + pad_x, ty - lbox[1]), label, font=font_label, fill=text_color)
        ty += (lbox[3] - lbox[1]) + gap

    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font_body)
        draw.text((x + pad_x, ty - bbox[1]), line, font=font_body, fill=text_color)
        ty += line_h

    return box_h


def _crop_promo_frame(photo: Image.Image, top_pct: float, bottom_pct: float, right_pct: float) -> Image.Image:
    """Recorta un % fijo de los bordes de la foto para quitar el marco
    promocional que el propio canal incrusta (barras de marca arriba/abajo
    y panel de precio/código a la derecha), dejando solo el packshot del
    producto a la izquierda. Los porcentajes son estimaciones ajustables
    vía config.yaml — si cortan de más o de menos, se afinan ahí."""
    if top_pct <= 0 and bottom_pct <= 0 and right_pct <= 0:
        return photo
    top = int(photo.height * top_pct)
    bottom = photo.height - int(photo.height * bottom_pct)
    right = photo.width - int(photo.width * right_pct)
    if bottom <= top or right <= 0:
        return photo
    return photo.crop((0, top, right, bottom))


def _crop_to_content(photo: Image.Image, pad: int = 10) -> Image.Image:
    """Recorta los bordes blancos/casi blancos sobrantes de una foto de producto."""
    diff = ImageOps.invert(photo.convert("L").point(lambda p: 255 if p > 245 else 0))
    bbox = diff.getbbox()
    if not bbox:
        return photo
    left, top, right, bottom = bbox
    left = max(0, left - pad)
    top = max(0, top - pad)
    right = min(photo.width, right + pad)
    bottom = min(photo.height, bottom + pad)
    return photo.crop((left, top, right, bottom))


def is_poster_offer(offer: Offer, photo_path: Optional[Path]) -> bool:
    """Cartel ya hecho (con toda la info) en vez de foto de producto: los
    sorteos siempre, y las promos generales cuya imagen es la propia del
    mensaje del canal y es grande."""
    if photo_path is None:
        return False
    label = getattr(offer, "promo_label", None)
    if label == "SORTEO":
        return True
    if label != "PROMO":
        return False
    stem = Path(photo_path).stem
    if stem not in (str(offer.message_id), f"{offer.message_id}_propia"):
        return False
    try:
        with Image.open(photo_path) as im:
            return min(im.size) >= 900
    except Exception:
        return False


def render_poster_story(offer: Offer, render_config: dict, photo_path: Path) -> Path:
    """Historia 9:16 a partir de un cartel: el cartel a todo el ancho sobre
    su propia versión desenfocada, y debajo un hueco libre para el sticker
    de enlace de Instagram."""
    from PIL import ImageEnhance, ImageFilter

    width = render_config.get("width", 1080)
    height = render_config.get("height", 1920)
    output_dir = Path(render_config.get("output_dir", "output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    accent = render_config.get("accent_color", "#E2101C")
    bold = lambda size: _load_font(render_config.get("font_bold_path"), size, weight="bold")

    poster = Image.open(photo_path).convert("RGB")
    # Fondo: el mismo cartel ampliado, desenfocado y oscurecido.
    scale_bg = max(width / poster.width, height / poster.height)
    bg = poster.resize((round(poster.width * scale_bg), round(poster.height * scale_bg)), Image.LANCZOS)
    left, top = (bg.width - width) // 2, (bg.height - height) // 2
    bg = bg.crop((left, top, left + width, top + height)).filter(ImageFilter.GaussianBlur(40))
    canvas = ImageEnhance.Brightness(bg).enhance(0.55)

    # Instagram tapa ~250 px arriba (barra de progreso/perfil) y ~250 abajo.
    safe_top, safe_bottom = 230, 250
    gap_h = 330  # rótulo + hueco del sticker
    max_h = height - safe_top - safe_bottom - gap_h
    scale = min(width / poster.width, max_h / poster.height)
    pw, ph = round(poster.width * scale), round(poster.height * scale)
    poster = poster.resize((pw, ph), Image.LANCZOS)
    if scale > 1:
        from PIL import ImageFilter as _F
        poster = poster.filter(_F.UnsharpMask(radius=2, percent=60, threshold=2))
    block_h = ph + gap_h
    py = safe_top + max(0, (height - safe_top - safe_bottom - block_h) // 2)
    px = (width - pw) // 2
    shadow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rectangle((px, py + 12, px + pw, py + ph + 12), fill=(0, 0, 0, 150))
    canvas = Image.alpha_composite(canvas.convert("RGBA"), shadow.filter(ImageFilter.GaussianBlur(18)))
    canvas.paste(poster, (px, py))

    draw = ImageDraw.Draw(canvas)
    label = "PARTICIPA EN TELEGRAM" if offer.promo_label == "SORTEO" else "VER LA PROMO AQUÍ"
    font = bold(54)
    tw = draw.textlength(label, font=font)
    ty = py + ph + 40
    pill_pad = 34
    draw.rounded_rectangle(
        (width / 2 - tw / 2 - pill_pad, ty - 14, width / 2 + tw / 2 + pill_pad, ty + 72),
        radius=43, fill=accent,
    )
    draw.text((width / 2, ty + 29), label, font=font, fill="white", anchor="mm")
    # Flecha hacia el hueco.
    ay = ty + 92
    draw.polygon([(width / 2 - 22, ay), (width / 2 + 22, ay), (width / 2, ay + 24)], fill="white")

    # Hueco del sticker: rectángulo discontinuo, sin nada dentro.
    gx0, gy0, gx1, gy1 = width / 2 - 260, ay + 40, width / 2 + 260, ay + 40 + 120
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(overlay).rounded_rectangle((gx0, gy0, gx1, gy1), radius=30, fill=(255, 255, 255, 40))
    canvas = Image.alpha_composite(canvas, overlay)
    draw = ImageDraw.Draw(canvas)
    dash, gapd = 18, 12
    def _dashed(x0, y0, x1, y1):
        length = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
        n = int(length // (dash + gapd)) + 1
        for i in range(n):
            a = i * (dash + gapd) / length
            b = min(1, (i * (dash + gapd) + dash) / length)
            draw.line((x0 + (x1 - x0) * a, y0 + (y1 - y0) * a, x0 + (x1 - x0) * b, y0 + (y1 - y0) * b), fill="white", width=4)
    r = 30
    _dashed(gx0 + r, gy0, gx1 - r, gy0)
    _dashed(gx0 + r, gy1, gx1 - r, gy1)
    _dashed(gx0, gy0 + r, gx0, gy1 - r)
    _dashed(gx1, gy0 + r, gx1, gy1 - r)
    for cx, cy, start in ((gx0 + r, gy0 + r, 180), (gx1 - r, gy0 + r, 270), (gx1 - r, gy1 - r, 0), (gx0 + r, gy1 - r, 90)):
        draw.arc((cx - r, cy - r, cx + r, cy + r), start, start + 90, fill="white", width=4)

    dest = output_dir / f"offer_{offer.message_id}_{offer.discount_percent}pct.png"
    canvas.convert("RGB").save(dest, "PNG")
    logger.info("Historia de cartel generada: %s", dest)
    return dest


def render_offer(offer: Offer, render_config: dict, photo_path: Optional[Path] = None) -> Path:
    """Renderiza una oferta como PNG 1080x1920 y devuelve la ruta del fichero."""
    if is_poster_offer(offer, photo_path):
        return render_poster_story(offer, render_config, photo_path)
    width = render_config.get("width", 1080)
    height = render_config.get("height", 1920)
    output_dir = Path(render_config.get("output_dir", "output"))
    output_dir.mkdir(parents=True, exist_ok=True)

    colors = {
        "red": render_config.get("accent_color", "#E2101C"),
        "dark_red": render_config.get("dark_red_color", "#A10C15"),
        "ink": render_config.get("text_color", "#0D0D0D"),
        "gray": render_config.get("muted_color", "#8A8A8A"),
        "card_bg": render_config.get("card_bg_color", "#FAFAFA"),
    }
    brand = {
        "initials": render_config.get("brand_initials", "SC"),
        "name_white": render_config.get("brand_name", "SUPERCHOLLAZOS"),
        "name_red": render_config.get("brand_name_accent", "& SORTEOS"),
        "topbar_h": render_config.get("topbar_height", 130),
        "bottombar_h": render_config.get("bottombar_height", 110),
    }

    font_bold_path = render_config.get("font_bold_path")
    font_regular_path = render_config.get("font_regular_path")
    fonts = {
        "bold": lambda s: _load_font(font_bold_path, s, weight="bold"),
        "regular": lambda s: _load_font(font_regular_path, s, weight="regular"),
    }

    margin = render_config.get("margin", 55)
    topbar_h = brand["topbar_h"]
    bottombar_h = brand["bottombar_h"]

    canvas = Image.new("RGB", (width, height), "#ffffff")
    draw = ImageDraw.Draw(canvas)

    _draw_brand_bars(draw, canvas, colors, brand, fonts)

    y = topbar_h + 40

    # --- Badge de descuento (rojo, rotado) ---
    # Las promos de "2ª unidad" no son un descuento sobre un único
    # producto, sino sobre la segunda unidad al comprar dos: se indica
    # explícitamente para no confundirlo con un descuento normal.
    promo_label = getattr(offer, "promo_label", None)
    if promo_label:
        pct_text = promo_label
    elif offer.is_second_unit:
        pct_text = f"2ª UNIDAD -{offer.discount_percent}%"
    else:
        pct_text = f"-{offer.discount_percent}%"
    badge_font_size = 58 if len(pct_text) <= 5 else 40
    f_pct = fonts["bold"](badge_font_size)
    # Las reseñas sin descuento no llevan etiqueta (un "-0%" no aporta nada).
    if not (offer.is_customer_review and not promo_label and not offer.discount_percent):
        tag_h = _paste_rotated_badge(canvas, draw, pct_text, margin, y, f_pct, colors["red"])
        y += tag_h + 30

    # --- Precio final grande ---
    if offer.final_price:
        f_price = fonts["bold"](84)
        pmbox = draw.textbbox((0, 0), offer.final_price, font=f_price)
        draw.text((margin, y - pmbox[1]), offer.final_price, font=f_price, fill=colors["ink"])
        y += (pmbox[3] - pmbox[1]) + 14

        # --- Precio anterior, tachado ---
        if offer.original_price:
            f_old = fonts["bold"](36)
            label = "antes "
            olbox = draw.textbbox((0, 0), label, font=f_old)
            draw.text((margin, y - olbox[1]), label, font=f_old, fill=colors["gray"])
            lw = draw.textlength(label, font=f_old)
            opbox = draw.textbbox((0, 0), offer.original_price, font=f_old)
            ox = margin + lw
            draw.text((ox, y - opbox[1]), offer.original_price, font=f_old, fill=colors["gray"])
            ow = draw.textlength(offer.original_price, font=f_old)
            sy = y + (opbox[3] - opbox[1]) / 2 - 2
            draw.line([(ox, sy), (ox + ow, sy)], fill=colors["gray"], width=4)
            y += (opbox[3] - opbox[1]) + 34
        else:
            y += 20
    else:
        y += 10

    # --- Código de cupón, opcional ---
    if offer.coupon_code:
        f_code = fonts["bold"](32)
        code_text = f"CÓDIGO: {offer.coupon_code}"
        cbox = draw.textbbox((0, 0), code_text, font=f_code)
        cw, ch = cbox[2] - cbox[0], cbox[3] - cbox[1]
        cpad_x, cpad_y = 20, 12
        code_w, code_h = cw + cpad_x * 2, ch + cpad_y * 2
        draw.rounded_rectangle(
            [margin, y, margin + code_w, y + code_h], radius=10, outline=colors["red"], width=4, fill="#ffffff"
        )
        draw.text((margin + cpad_x - cbox[0], y + cpad_y - cbox[1]), code_text, font=f_code, fill=colors["red"])
        y += code_h + 26

    # --- Título del producto, con barra roja lateral. Nunca se corta:
    # si no cabe en 2 líneas se reduce la letra (hasta 3 líneas). ---
    max_w = width - 2 * margin - 26
    for font_px, max_lines in ((44, 2), (38, 2), (38, 3), (32, 3), (28, 4)):
        f_name = fonts["bold"](font_px)
        lines = _wrap_text(draw, offer.title, f_name, max_w)
        if len(lines) <= max_lines:
            break
    line_h = int(font_px * 1.32)
    if lines:
        draw.rectangle([margin, y + 6, margin + 8, y + 6 + (len(lines) * line_h - 14)], fill=colors["red"])
    tx = margin + 26
    for line in lines:
        lb = draw.textbbox((0, 0), line, font=f_name)
        draw.text((tx, y - lb[1]), line, font=f_name, fill=colors["ink"])
        y += line_h

    # --- Talla, si se detectó, aparte del título ---
    if offer.size:
        f_size = fonts["bold"](48)
        size_text = f"Talla {offer.size}"
        sbox = draw.textbbox((0, 0), size_text, font=f_size)
        draw.text((tx, y + 4 - sbox[1]), size_text, font=f_size, fill=colors["gray"])
        y += (sbox[3] - sbox[1]) + 24

    # --- Reseña de clienta: caja resaltada en amarillo/naranja clarito.
    # Solo se dibuja si hay una cita REAL (nunca se inventa un texto de
    # relleno): is_customer_review se marca a mano, caso a caso. ---
    if offer.is_customer_review and offer.review_quote:
        f_review_label = fonts["bold"](30)
        f_review_body = fonts["regular"](32)
        box_w = width - 2 * margin
        box_h = _draw_boxed_note(
            draw, margin, y, box_w,
            None,  # el título ya dice "Reseña personal" / "Reseña de clienta"
            f'"{offer.review_quote}"',
            f_review_label, f_review_body,
            bg="#FFE9B3", text_color="#7A4B00",
        )
        y += box_h + 28

    # --- Nota personal del canal (p.ej. "Os aviso que van A VOLAR!"),
    # mostrada aparte como un comentario, no como parte del título. ---
    elif offer.personal_note:
        f_note = fonts["bold"](32)
        box_w = width - 2 * margin
        box_h = _draw_boxed_note(
            draw, margin, y, box_w,
            None,
            offer.personal_note,
            f_note, f_note,
            bg="#F2F2F2", text_color=colors["ink"],
        )
        y += box_h + 28

    y += 40

    # --- Foto de producto: grande, a todo el ancho, justo debajo del texto ---
    if photo_path and Path(photo_path).exists():
        try:
            available_w = width - 2 * margin
            available_h = max(1, height - bottombar_h - 30 - y)

            product = Image.open(photo_path).convert("RGB")
            product = _crop_promo_frame(
                product,
                top_pct=render_config.get("photo_crop_top_percent", 0) / 100,
                bottom_pct=render_config.get("photo_crop_bottom_percent", 0) / 100,
                right_pct=render_config.get("photo_crop_right_percent", 0) / 100,
            )
            product = _crop_to_content(product)

            ratio = min(available_w / product.width, available_h / product.height)
            # Una foto pequeña estirada a todo el ancho se ve borrosa: como
            # mucho se amplía 1,6x (y se le da un poco de nitidez).
            ratio = min(ratio, _MAX_UPSCALE)
            new_size = (max(1, int(product.width * ratio)), max(1, int(product.height * ratio)))
            product_resized = product.resize(new_size, Image.LANCZOS)
            if ratio > 1.05:
                from PIL import ImageFilter

                product_resized = product_resized.filter(ImageFilter.UnsharpMask(radius=1.6, percent=70, threshold=2))
            paste_x = margin + (available_w - new_size[0]) // 2
            capped = ratio == _MAX_UPSCALE
            paste_y = y + (max(0, (available_h - new_size[1]) // 3) if capped else 0)
            canvas.paste(product_resized, (paste_x, paste_y))
        except Exception:
            logger.exception("No se pudo procesar la imagen de producto %s", photo_path)

    filename = f"offer_{offer.message_id}_{offer.discount_percent}pct.png"
    dest = output_dir / filename
    canvas.save(dest, "PNG")
    logger.info("Imagen generada: %s", dest)
    return dest
