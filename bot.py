"""Cliente de Telegram: obtiene únicamente los mensajes nuevos del grupo
configurado desde la última ejecución, usando python-telegram-bot.

Nota importante sobre el API de bots de Telegram:
- Un bot solo puede leer los mensajes de un grupo si el "privacy mode" está
  desactivado (BotFather -> /setprivacy -> Disable) o si el bot es
  administrador del grupo.
- `get_updates` solo devuelve mensajes que Telegram tiene en cola para el
  bot (normalmente hasta 24h). No es posible recuperar el historial
  completo del grupo desde antes de que el bot empezara a recibir updates.
- Para no reprocesar mensajes ya vistos, se guarda el último `update_id`
  procesado en un fichero de estado (ver `StateStore`) y en cada
  ejecución se pide a Telegram solo los updates posteriores a ese id.
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests
from telegram import Bot

logger = logging.getLogger(__name__)


@dataclass
class TelegramMessage:
    message_id: int
    date: datetime
    text: str
    photo_file_id: Optional[str] = None
    media_group_id: Optional[str] = None
    preview_url: Optional[str] = None


def _normalize_group_identifier(raw: int | str) -> str:
    """Normaliza `telegram_group_id` para poder compararlo con el chat del
    mensaje. Acepta un ID numérico (p.ej. -1001234567890), un @usuario
    (p.ej. @superchollazosysorteos) o un enlace público
    (p.ej. https://t.me/superchollazosysorteos)."""
    text = str(raw).strip()
    if text.lstrip("-").isdigit():
        return text
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):]
            break
    return f"@{text.lstrip('@').lower()}"


def _message_matches_group(msg, group_id: int | str) -> bool:
    target = _normalize_group_identifier(group_id)
    if target.lstrip("-").isdigit():
        return str(msg.chat_id) == target
    username = getattr(msg.chat, "username", None)
    return bool(username) and f"@{username.lower()}" == target


class StateStore:
    """Persiste el último update_id de Telegram procesado entre ejecuciones."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> dict:
        if self.path.exists():
            return json.loads(self.path.read_text(encoding="utf-8"))
        return {"last_update_id": 0}

    def save(self, state: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def _fetch_queue(queue_url: str, bot_token: str, offset: int) -> list[dict]:
    """Lee los updates que el Worker de Cloudflare ha recibido por webhook
    (con el webhook activo, getUpdates deja de funcionar). La clave es
    sha256("queue:" + token), igual que en webhook/src/index.js."""
    import hashlib

    key = hashlib.sha256(f"queue:{bot_token}".encode()).hexdigest()
    resp = requests.get(
        queue_url.rstrip("/") + "/queue",
        params={"offset": offset},
        headers={"X-Queue-Key": key},
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Cola del Worker respondió {data}")
    return data["result"]


# Chats que han pedido una revisión manual en esta ejecución (ver arriba).
MANUAL_REVIEW_CHATS: set[int] = set()
# Órdenes sobre ofertas ya enviadas (botones Rehacer/Quitar y respuestas
# con correcciones), recogidas de la cola y procesadas por offer_editor.
PENDING_COMMANDS: list[dict] = []
_OFFER_FILENAME_ID = re.compile(r"offer_(\d+)_")
_PHOTO_PROMPT_ID = re.compile(r"oferta n\.º (\d+)")


async def fetch_new_messages(
    bot_token: str, group_id: int | str, state_store: StateStore, queue_url: Optional[str] = None
) -> list[TelegramMessage]:
    """Descarga solo los mensajes nuevos del grupo desde la última ejecución.

    `group_id` acepta un ID numérico, un @usuario o un enlace público
    (https://t.me/usuario) — ver `_normalize_group_identifier`.
    """
    state = state_store.load()
    last_update_id = state.get("last_update_id", 0)
    offset = last_update_id + 1 if last_update_id else None

    messages: list[TelegramMessage] = []
    max_update_id = last_update_id

    bot = Bot(token=bot_token)
    async with bot:
        updates = None
        if queue_url:
            try:
                import asyncio
                from telegram import Update

                raw = await asyncio.to_thread(_fetch_queue, queue_url, bot_token, offset or 0)
                updates = [Update.de_json(u, bot) for u in raw]
                logger.info("Cola del Worker: %d update(s) desde el %s", len(updates), offset)
            except Exception:
                logger.exception("No se pudo leer la cola del Worker; pruebo con getUpdates")
        if updates is None:
            try:
                updates = await bot.get_updates(
                    offset=offset,
                    timeout=10,
                    allowed_updates=["message", "channel_post", "edited_message", "edited_channel_post"],
                )
            except Exception:
                # Con el webhook activo getUpdates da "Conflict": queda el
                # barrido web de respaldo.
                logger.exception("getUpdates no disponible")
                updates = []
        for update in updates:
            max_update_id = max(max_update_id, update.update_id)

            # Botón "Revisar ofertas ahora" (lo gestiona el Worker): se
            # apunta quién lo pidió para contestarle al terminar.
            cq = getattr(update, "callback_query", None)
            if cq is not None and cq.data == "revisar" and cq.message is not None:
                MANUAL_REVIEW_CHATS.add(cq.message.chat_id)
                continue
            if cq is not None and cq.message is not None and re.match(r"^titulo:\d+:\d+$", cq.data or ""):
                _, offer_id, option = cq.data.split(":")
                PENDING_COMMANDS.append({
                    "kind": "titulo", "offer_id": int(offer_id), "option": int(option),
                    "chat_id": cq.message.chat_id, "message_id": cq.message.message_id,
                })
                continue
            if cq is not None and cq.message is not None and re.match(r"^(rehacer|quitar):\d+$", cq.data or ""):
                kind, offer_id = cq.data.split(":")
                PENDING_COMMANDS.append({
                    "kind": kind, "offer_id": int(offer_id),
                    "chat_id": cq.message.chat_id, "message_id": cq.message.message_id,
                })
                continue

            # Respuesta en el chat privado a una oferta enviada: corrección.
            pm = update.message
            if pm is not None and pm.chat.type == "private" and pm.reply_to_message is not None:
                ref = pm.reply_to_message
                fname = ref.document.file_name if ref.document else ""
                m_id = _OFFER_FILENAME_ID.search(fname or "")
                target_msg = ref.message_id
                if not m_id:
                    # Respuesta al mensaje «📷 Mándame la foto…» del botón.
                    m_id = _PHOTO_PROMPT_ID.search(ref.text or "")
                    target_msg = None  # se cambia el mensaje de la oferta
                if m_id:
                    photo_id = None
                    if pm.photo:
                        photo_id = pm.photo[-1].file_id
                    elif pm.document and (pm.document.mime_type or "").startswith("image/"):
                        photo_id = pm.document.file_id
                    PENDING_COMMANDS.append({
                        "kind": "corregir", "offer_id": int(m_id.group(1)),
                        "chat_id": pm.chat_id, "message_id": target_msg,
                        "text": pm.text or pm.caption or "", "photo_file_id": photo_id,
                    })
                continue
            # Mensaje suelto (sin responder a nada) en el chat privado: se
            # aplica a la última oferta enviada. offer_id 0 = "la última".
            if (
                pm is not None and pm.chat.type == "private" and pm.reply_to_message is None
                and not (pm.text or "").strip().startswith("/")
                and ((pm.text or "").strip() or pm.photo)
            ):
                PENDING_COMMANDS.append({
                    "kind": "corregir", "offer_id": 0,
                    "chat_id": pm.chat_id, "message_id": None,
                    "text": pm.text or pm.caption or "",
                    "photo_file_id": pm.photo[-1].file_id if pm.photo else None,
                })
                continue

            msg = update.message or update.channel_post or update.edited_message or update.edited_channel_post
            update_kind = (
                "message" if update.message else
                "channel_post" if update.channel_post else
                "edited_message" if update.edited_message else
                "edited_channel_post" if update.edited_channel_post else
                "unknown"
            )
            if msg is None:
                continue
            if not _message_matches_group(msg, group_id):
                continue

            text = msg.text or msg.caption or ""

            # La imagen normalmente llega como "foto" comprimida de Telegram,
            # pero algunos bots de automatización (los que generan el
            # gráfico con precio superpuesto) la envían como "documento" de
            # imagen para no perder calidad. Se comprueban ambos casos.
            if msg.photo:
                photo_file_id = msg.photo[-1].file_id
            elif msg.document and (msg.document.mime_type or "").startswith("image/"):
                photo_file_id = msg.document.file_id
            else:
                photo_file_id = None

            # Si no hay foto/documento subido, puede que el bot que publica
            # la oferta esté fijando una vista previa de enlace personalizada
            # (link_preview_options.url), que no tiene por qué coincidir con
            # ningún enlace visible en el propio texto del mensaje.
            preview_options = getattr(msg, "link_preview_options", None)
            preview_url = None
            if preview_options and not getattr(preview_options, "is_disabled", False):
                preview_url = getattr(preview_options, "url", None)

            logger.info(
                "Mensaje %s (%s, media_group_id=%s): foto=%s (photo=%s, document=%s), "
                "preview_url=%s, texto=%r",
                msg.message_id,
                update_kind,
                msg.media_group_id,
                bool(photo_file_id),
                bool(msg.photo),
                bool(msg.document),
                preview_url,
                text[:60],
            )

            messages.append(
                TelegramMessage(
                    message_id=msg.message_id,
                    date=msg.date,
                    text=text,
                    photo_file_id=photo_file_id,
                    media_group_id=msg.media_group_id,
                    preview_url=preview_url,
                )
            )

    state["last_update_id"] = max_update_id
    state_store.save(state)
    return messages


async def download_photo(bot_token: str, file_id: str, dest_path: Path) -> Path:
    """Descarga la foto adjunta a un mensaje (si la tiene) a `dest_path`."""
    dest_path = Path(dest_path)
    bot = Bot(token=bot_token)
    async with bot:
        file = await bot.get_file(file_id)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        await file.download_to_drive(custom_path=str(dest_path))
    return dest_path


def offer_keyboard(offer_id: int, ask_photo: bool = False):
    """Botones bajo cada oferta del chat privado (los gestiona el Worker,
    que arranca la revisión; GitHub Actions hace el trabajo). Con
    ask_photo sale además «📷 Poner mi foto» (foto ampliada con IA,
    pequeña o sin foto)."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    rows = [[
        InlineKeyboardButton("🔄 Rehacer", callback_data=f"rehacer:{offer_id}"),
        InlineKeyboardButton("🗑 Quitar del canal", callback_data=f"quitar:{offer_id}"),
    ]]
    if ask_photo:
        rows.append([InlineKeyboardButton("📷 Poner mi foto", callback_data=f"foto:{offer_id}")])
    return InlineKeyboardMarkup(rows)


async def send_photo(
    bot_token: str, chat_id: int | str, image_path: Path, caption: str = "", reply_markup=None
) -> Optional[int]:
    """Envía una imagen generada al chat indicado (p.ej. tu chat privado
    con el bot), como documento para no perder calidad por la compresión
    que Telegram aplica a las fotos normales. Devuelve el message_id."""
    bot = Bot(token=bot_token)
    async with bot:
        with open(image_path, "rb") as f:
            msg = await bot.send_document(
                chat_id=chat_id, document=f, filename=Path(image_path).name,
                caption=caption[:1024], reply_markup=reply_markup,
            )
    return msg.message_id


async def edit_document(
    bot_token: str, chat_id: int | str, message_id: int, image_path: Path, caption: str, reply_markup=None,
    as_photo: bool = False,
) -> None:
    """Cambia en su sitio la imagen y el texto de un mensaje ya enviado."""
    from telegram import InputMediaDocument, InputMediaPhoto

    bot = Bot(token=bot_token)
    async with bot:
        with open(image_path, "rb") as f:
            await bot.edit_message_media(
                chat_id=chat_id, message_id=message_id,
                media=(
                    InputMediaPhoto(f, caption=caption[:1024]) if as_photo
                    else InputMediaDocument(f, filename=Path(image_path).name, caption=caption[:1024])
                ),
                reply_markup=reply_markup,
            )


_OG_IMAGE_PATTERN = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
# Las URL de imagen de Amazon incluyen modificadores dinámicos que componen
# overlays (estrellas de valoración, carteles de oferta...) sobre la foto
# original, con un ID base tipo ".../images/I/<ID>._AC_SX679_...jpg" o
# ".../images/I/<ID>.jpg_BO30,...jpg". El ID puede incluir "+" (variantes de
# color). Quitando esos modificadores y quedándonos solo con el ID base se
# obtiene la foto de fábrica, sin overlays.
_AMAZON_IMAGE_BASE_PATTERN = re.compile(
    r"(https?://[a-zA-Z0-9.-]*media-amazon\.com/images/I/[A-Za-z0-9+\-]+)", re.IGNORECASE
)
# Muchas páginas de producto de Amazon NO incluyen etiqueta og:image (o su
# valor no sirve), pero siempre incrustan la foto de alta resolución sin
# overlays en el atributo "data-old-hires" / campo JSON "hiRes" de la galería
# de imágenes. Se prueba esto ANTES que og:image por ser más fiable en Amazon.
_AMAZON_HIRES_PATTERN = re.compile(r'(?:data-old-hires="|"hiRes":")(https?://[^"]+\.(?:jpg|jpeg|png))"')


def _clean_amazon_image_url(image_url: str) -> str:
    match = _AMAZON_IMAGE_BASE_PATTERN.match(image_url)
    return f"{match.group(1)}.jpg" if match else image_url
_BROWSER_HEADERS = {
    # Muchas tiendas (Amazon incluido) solo incluyen las etiquetas
    # og:image/twitter:image cuando detectan un user-agent de "bot" de
    # vista previa (el mismo que usa Telegram); con un user-agent de
    # navegador normal no las incluyen. Se imita ese user-agent a propósito.
    "User-Agent": "TelegramBot (like TwitterBot)"
}


def fetch_link_preview_photo(url: str, dest_path: Path) -> Optional[Path]:
    """Descarga la imagen de vista previa (og:image) de un enlace externo.

    Algunos canales no suben la foto del producto como foto/documento de
    Telegram: lo que se ve en la app es la vista previa automática del
    enlace de afiliado, que Telegram genera a partir de la etiqueta
    `og:image` de la página de destino. Un bot no puede descargar esa
    vista previa vía la API de Telegram, así que se visita el enlace
    directamente por HTTP para extraer la misma imagen.

    Nota: esto hace una petición HTTP real al enlace (p.ej. un acortador
    de afiliado), lo que podría contabilizarse como una visita/clic según
    cómo funcione ese servicio.

    Reintenta con espera creciente si la página de destino falla con un
    error de servidor (5xx): Amazon a veces devuelve un 5xx puntual, y
    esto es algo más frecuente desde IPs de centros de datos (como las de
    GitHub Actions) que desde una IP residencial normal.
    """
    dest_path = Path(dest_path)
    last_error: Optional[Exception] = None
    # Un reintento corto: si Amazon sigue bloqueando, se usa el recorte de
    # la imagen del canal (crop_channel_preview_photo) en vez de esperar.
    backoffs = [3]
    for attempt in range(len(backoffs) + 1):
        try:
            resp = requests.get(url, headers=_BROWSER_HEADERS, timeout=10, allow_redirects=True)
            resp.raise_for_status()

            content_type = resp.headers.get("content-type", "")
            if content_type.startswith("image/"):
                # La URL ya es directamente una imagen (no una página HTML).
                image_bytes = resp.content
            else:
                hires_match = _AMAZON_HIRES_PATTERN.search(resp.text)
                og_match = _OG_IMAGE_PATTERN.search(resp.text)
                if hires_match:
                    # Foto de fábrica en alta resolución, sin overlays: más
                    # fiable que og:image en Amazon (muchas fichas de
                    # producto ni siquiera incluyen esa etiqueta).
                    image_url = hires_match.group(1)
                elif og_match:
                    image_url = _clean_amazon_image_url(og_match.group(1))
                else:
                    logger.info("Sin imagen de producto en la vista previa de %s", url)
                    return None
                if "/images/G/" in image_url or "amazon_logo" in image_url.lower():
                    # Logo genérico de Amazon (páginas de tienda/promo): no es
                    # una foto de producto.
                    logger.info("La vista previa de %s es el logo de Amazon, se descarta", url)
                    return None
                image_resp = requests.get(image_url, headers=_BROWSER_HEADERS, timeout=15)
                image_resp.raise_for_status()
                image_bytes = image_resp.content

            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(image_bytes)
            return dest_path
        except requests.HTTPError as exc:
            last_error = exc
            status = exc.response.status_code if exc.response is not None else None
            if status is not None and 500 <= status < 600 and attempt < len(backoffs):
                time.sleep(backoffs[attempt])
                continue
            break
        except Exception as exc:
            last_error = exc
            break

    logger.warning("No se pudo obtener la vista previa del enlace %s: %s", url, last_error)
    return None


# Plantilla fija de las imágenes que publica el canal (img.bytelix.com,
# 800x666): franja blanca entre dos líneas rojas en diagonal, con la foto
# del producto a la izquierda y el precio/logo de la tienda a la derecha.
_PREVIEW_W, _PREVIEW_H = 800, 666
_PRODUCT_MAX_X = 470  # a partir de aquí empieza el bloque del precio


def _preview_band(x: float) -> tuple[float, float]:
    """Límites (arriba, abajo) de la franja blanca en la columna x."""
    top = 147 - 0.0705 * x
    bottom = 651 - 0.068 * x
    return top, bottom


def _looks_like_channel_template(im) -> bool:
    def is_red(p):
        return p[0] > 150 and p[1] < 80 and p[2] < 80

    for x in (5, 200, 460):
        top, bottom = _preview_band(x)
        if not any(is_red(im.getpixel((x, int(top) + d))) for d in range(-3, 4)):
            return False
        if not any(is_red(im.getpixel((x, int(bottom) + d))) for d in range(-3, 4)):
            return False
    return True


def crop_channel_preview_photo(image_url: str, dest_path: Path) -> Optional[Path]:
    """Respaldo cuando Amazon/AliExpress bloquean la descarga de la foto
    limpia (muy habitual desde GitHub Actions): descarga la imagen que el
    canal fija como vista previa y recorta SOLO la zona del producto,
    dejando fuera precio, logo de la tienda y barras de marca. Si la imagen
    no tiene la plantilla esperada, no se usa (mejor sin foto que con el
    cartel de otro)."""
    from io import BytesIO

    from PIL import Image

    try:
        resp = requests.get(image_url, headers=_BROWSER_HEADERS, timeout=15)
        resp.raise_for_status()
        im = Image.open(BytesIO(resp.content)).convert("RGB")
    except Exception as exc:
        logger.warning("No se pudo descargar la imagen del canal %s: %s", image_url, exc)
        return None

    if im.size != (_PREVIEW_W, _PREVIEW_H):
        if abs(im.size[0] / im.size[1] - _PREVIEW_W / _PREVIEW_H) > 0.02:
            logger.info("Imagen del canal con otro formato (%s), no se recorta", im.size)
            return None
        im = im.resize((_PREVIEW_W, _PREVIEW_H), Image.LANCZOS)
    if not _looks_like_channel_template(im):
        logger.info("Imagen del canal sin la plantilla esperada, no se recorta: %s", image_url)
        return None

    px = im.load()

    def column_has_ink(x: int) -> bool:
        top, bottom = _preview_band(x)
        return any(min(px[x, y]) < 232 for y in range(int(top) + 6, int(bottom) - 5))

    # El producto termina en el primer hueco blanco (>= 6 columnas) antes
    # del precio; así no se cuela ningún número del precio en el recorte.
    ink = [column_has_ink(x) for x in range(_PREVIEW_W // 2 + 140)]
    cut = _PRODUCT_MAX_X
    for x in range(200, len(ink) - 6):
        if any(ink[:x]) and not any(ink[x:x + 6]):
            cut = x
            break

    # Caja del producto: píxeles no blancos dentro de la franja blanca.
    min_x, min_y, max_x, max_y = cut, _PREVIEW_H, -1, -1
    for x in range(0, cut):
        top, bottom = _preview_band(x)
        for y in range(int(top) + 6, int(bottom) - 5):
            p = px[x, y]
            if min(p) < 232:
                if x < min_x: min_x = x
                if x > max_x: max_x = x
                if y < min_y: min_y = y
                if y > max_y: max_y = y
    if max_x - min_x < 60 or max_y - min_y < 60:
        logger.info("No se encontró el producto en la imagen del canal %s", image_url)
        return None

    pad = 8
    box = (max(min_x - pad, 0), max(min_y - pad, 0), min(max_x + pad, cut), min(max_y + pad, _PREVIEW_H))
    crop = im.crop(box)
    # Lo que quede fuera de la franja (esquinas de las diagonales) se
    # pinta de blanco para que no asomen trozos de las líneas rojas.
    cpx = crop.load()
    for cx in range(crop.size[0]):
        top, bottom = _preview_band(cx + box[0])
        for cy in range(crop.size[1]):
            y = cy + box[1]
            if y <= top + 5 or y >= bottom - 4:
                cpx[cx, cy] = (255, 255, 255)

    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    crop.save(dest_path, "JPEG", quality=95)
    logger.info("Foto recortada de la imagen del canal (%dx%d)", *crop.size)
    return dest_path

_ASIN_IN_URL = re.compile(r"/(?:dp|gp/product|gp/aw/d|d)/([A-Z0-9]{10})(?:[/?]|$)", re.I)
_TAG_IN_URL = re.compile(r"[?&]tag=([\w-]+)")


def resolve_amazon_asin(url: str) -> tuple[Optional[str], Optional[str]]:
    """Saca el ASIN (código de producto) y la etiqueta de afiliado de un
    enlace de oferta. Los acortadores (link.bytelix, amzn.to...) solo se
    consultan para leer a dónde redirigen, sin abrir la ficha de Amazon."""
    current = url
    for _ in range(4):
        m = _ASIN_IN_URL.search(current)
        if m and "amazon." in current:
            tag = _TAG_IN_URL.search(current)
            return m.group(1).upper(), tag.group(1) if tag else None
        if "amazon." in current and "/dp/" not in current:
            pass
        try:
            resp = requests.get(current, allow_redirects=False, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        except Exception:
            return None, None
        nxt = resp.headers.get("location")
        if not nxt:
            return None, None
        current = requests.compat.urljoin(current, nxt)
    return None, None


def fetch_amazon_api_photo(url: str, worker_url: str, queue_key: str, dest_path: Path,
                           default_tag: Optional[str] = None) -> Optional[Path]:
    """Foto oficial del producto con la API de Amazon Afiliados (a través
    del Worker, que guarda las claves). Se descarga a tamaño original."""
    if not worker_url or not url:
        return None
    asin, tag = resolve_amazon_asin(url)
    if not asin:
        return None
    try:
        resp = requests.get(
            worker_url.rstrip("/") + "/amazon-image",
            params={"asin": asin, "tag": tag or default_tag or ""},
            headers={"X-Queue-Key": queue_key}, timeout=25,
        )
        data = resp.json()
    except Exception as exc:
        logger.warning("API de Amazon: sin respuesta para %s: %s", asin, exc)
        return None
    image_url = data.get("image")
    if not image_url:
        logger.info("API de Amazon: sin foto para %s (%s)", asin, data)
        return None
    for candidate in (_clean_amazon_image_url(image_url), image_url):
        try:
            img = requests.get(candidate, timeout=20)
            img.raise_for_status()
            if not img.headers.get("content-type", "").startswith("image/"):
                continue
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(img.content)
            logger.info("Foto oficial de Amazon para %s", asin)
            return dest_path
        except Exception as exc:
            logger.warning("No se pudo descargar la foto oficial %s: %s", candidate, exc)
    return None
