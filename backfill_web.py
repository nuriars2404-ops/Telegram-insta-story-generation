"""Backfill puntual: recupera ofertas del grupo publicadas antes de que el
bot empezara a seguirlas (o mientras el proceso estaba parado), usando la
vista previa web pública del grupo (t.me/s/<usuario>) en vez de la API de
bots — la API de Telegram (get_updates) solo entrega updates pendientes de
confirmar y nunca reenvía uno ya consumido, así que los mensajes antiguos
no son recuperables por ese camino una vez el offset ya pasó de ellos.

Solo funciona con grupos/canales públicos (con @usuario), que exponen esa
vista previa sin necesidad de autenticación. Genera las imágenes en
output/ y añade sus enlaces a output/enlaces.txt, igual que el pipeline
normal, pero SIN enviarlas por Telegram (backfill puntual bajo demanda).
"""
from __future__ import annotations

import argparse
import asyncio
import html as html_module
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

import requests

from bot import TelegramMessage, fetch_link_preview_photo
from filter_offers import filter_offers
from renderer import render_offer
from scheduler import append_offer_link, load_config

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("backfill_web")

_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; backfill-script/1.0)"}
_TEXT_DIV_PATTERN = re.compile(
    r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.DOTALL
)
_TAG_PATTERN = re.compile(r"<[^>]+>")
_BR_PATTERN = re.compile(r"<br\s*/?>", re.IGNORECASE)
# Fecha/hora real de publicación (UTC), p.ej. <time datetime="2026-08-25T17:01:34+00:00">.
_TIME_PATTERN = re.compile(r'<time[^>]+datetime="([^"]+)"')


def _group_username(group_id: str) -> str:
    text = str(group_id).strip()
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):]
            break
    return text.lstrip("@")


def _html_to_text(fragment: str) -> str:
    fragment = _BR_PATTERN.sub("\n", fragment)
    fragment = _TAG_PATTERN.sub("", fragment)
    return html_module.unescape(fragment).strip()


# Vista previa de enlace que fija el canal (normalmente la imagen de
# img.bytelix.com con la foto del producto en su plantilla).
# Foto subida en el propio mensaje (promos sin producto concreto).
_PHOTO_WRAP_PATTERN = re.compile(r"tgme_widget_message_photo_wrap[^>]*background-image:url\('(https://[^']+)'\)")
_PREVIEW_HREF_PATTERN = re.compile(r'class="tgme_widget_message_link_preview" href="([^"]+)"')


def fetch_messages_since(username: str, min_message_id: int, max_pages: int = 30) -> list[TelegramMessage]:
    """Recorre hacia atrás la vista previa web del grupo hasta llegar a
    `min_message_id` (excluido) o quedarse sin páginas nuevas.

    El `data-post` se ancla al nombre de usuario exacto del canal: la
    página pública a veces incrusta vistas previas o sugerencias de OTROS
    canales de Telegram con su propio `data-post="otro_canal/NNNN"`, y un
    patrón sin anclar los capturaría igualmente, mezclando mensajes ajenos
    (con ids completamente distintos) con los del grupo real.
    """
    post_pattern = re.compile(rf'data-post="{re.escape(username)}/(\d+)"')
    messages: dict[int, TelegramMessage] = {}
    before: int | None = None
    seen_before_values: set[int] = set()

    for _ in range(max_pages):
        url = f"https://t.me/s/{username}"
        if before is not None:
            url += f"?before={before}"
        resp = requests.get(url, headers=_HEADERS, timeout=15)
        resp.raise_for_status()
        page_html = resp.text

        ids_on_page = [int(m.group(1)) for m in post_pattern.finditer(page_html)]
        if not ids_on_page:
            break

        # Empareja cada id de mensaje con el bloque de texto que le sigue en el HTML.
        id_matches = list(post_pattern.finditer(page_html))
        for i, id_match in enumerate(id_matches):
            msg_id = int(id_match.group(1))
            if msg_id <= min_message_id or msg_id in messages:
                continue
            block_start = id_match.end()
            block_end = id_matches[i + 1].start() if i + 1 < len(id_matches) else len(page_html)
            block = page_html[block_start:block_end]
            text_match = _TEXT_DIV_PATTERN.search(block)
            if not text_match:
                continue
            text = _html_to_text(text_match.group(1))
            if not text:
                continue
            preview_match = _PREVIEW_HREF_PATTERN.search(block)
            own_photo = _PHOTO_WRAP_PATTERN.search(block)
            time_match = _TIME_PATTERN.search(block)
            msg_date = (
                datetime.fromisoformat(time_match.group(1)) if time_match else datetime.now(timezone.utc)
            )
            messages[msg_id] = TelegramMessage(
                message_id=msg_id,
                date=msg_date,
                text=text,
                photo_file_id=None,
                media_group_id=None,
                preview_url=(
                    html_module.unescape(preview_match.group(1)) if preview_match
                    else own_photo.group(1) if own_photo else None
                ),
            )

        oldest_on_page = min(ids_on_page)
        if oldest_on_page <= min_message_id:
            break
        if oldest_on_page in seen_before_values:
            break
        seen_before_values.add(oldest_on_page)
        before = oldest_on_page

    return sorted(messages.values(), key=lambda m: m.message_id)


async def run(min_message_id: int) -> int:
    config = load_config()
    username = _group_username(config["telegram_group_id"])
    render_config = config.get("render", {})
    min_discount = config.get("filters", {}).get("min_discount_percent", 50)
    min_discount_aliexpress = config.get("filters", {}).get("min_discount_percent_aliexpress")

    logger.info("Recuperando mensajes de @%s posteriores al id %d desde la vista web pública...", username, min_message_id)
    messages = fetch_messages_since(username, min_message_id)
    logger.info("Mensajes recuperados: %d", len(messages))

    output_dir = Path(render_config.get("output_dir", "output"))
    photos_dir = output_dir / "tmp_photos"
    links_path = output_dir / "enlaces.txt"

    offers = filter_offers(
        messages,
        min_discount_percent=min_discount,
        min_discount_percent_aliexpress=min_discount_aliexpress,
    )
    logger.info("Ofertas con descuento >= %d%% (AliExpress >= %s%%): %d", min_discount, min_discount_aliexpress, len(offers))

    generated = 0
    for offer in offers:
        photo_path = None
        if offer.source_url:
            photo_path = await asyncio.to_thread(
                fetch_link_preview_photo, offer.source_url, photos_dir / f"{offer.message_id}.jpg"
            )
        image_path = render_offer(offer, render_config, photo_path=photo_path)
        append_offer_link(links_path, image_path, offer)
        generated += 1
        logger.info("Generada: %s (%s)", image_path.name, offer.title)

    logger.info("Backfill completo: %d imagen(es) nueva(s) en '%s'.", generated, output_dir)
    return generated


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill de ofertas antiguas desde la vista web pública del grupo.")
    parser.add_argument(
        "--since-message-id",
        type=int,
        default=0,
        help="Solo procesa mensajes con id mayor que este (para no repetir ofertas ya generadas).",
    )
    args = parser.parse_args()
    asyncio.run(run(args.since_message_id))


if __name__ == "__main__":
    main()
