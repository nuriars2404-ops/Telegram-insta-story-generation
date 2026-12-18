"""Punto de entrada del servicio: `python scheduler.py`.

Consulta el grupo de Telegram a las 12:00 y 18:00 (hora local, según
`schedule.timezone` en config.yaml), procesa solo los mensajes nuevos desde
la última ejecución, filtra las ofertas con descuento >= al umbral
configurado y genera una imagen PNG 1080x1920 por cada oferta válida en
`output/`. Este servicio NO publica nada en Instagram: solo deja las
imágenes listas para que las publiques tú, manual o mediante otra
herramienta.

Además de los horarios programados, si `telegram_delivery_chat_id` está
configurado puedes escribirle "/revisar" al bot en tu chat privado para
disparar una revisión al instante (el proceso tiene que estar corriendo
para que el bot pueda responder — ver README).

Nota de arquitectura importante: la API de Telegram (`get_updates`) permite
como mucho UN consumidor por bot, y cada llamada con un `offset` CONFIRMA
(borra de la cola del servidor) todos los updates anteriores a ese offset,
tanto si el offset se guarda localmente como si no. Por eso todo el
servicio usa un ÚNICO bucle de sondeo (`poll_updates_loop`) en vez de dos
sondeos independientes (uno para el grupo y otro para "/revisar"): un
segundo sondeo, aunque no persista su propio puntero, seguiría confirmando
esos updates ante Telegram y los mensajes del grupo desaparecerían de la
cola sin haber sido procesados como ofertas.
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

import yaml
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from telegram import Bot

from bot import (
    StateStore,
    TelegramMessage,
    _message_matches_group,
    crop_channel_preview_photo,
    download_photo,
    fetch_amazon_api_photo,
    fetch_link_preview_photo,
    fetch_new_messages,
    offer_keyboard,
    send_photo,
)
import channel_delivery
from upscale import is_ai_upscaled, upscale_photo
import offer_editor
from filter_offers import Offer, filter_offers
from renderer import render_offer

# Cuántos ciclos (uno cada ~20 min en GitHub Actions) se reintenta conseguir
# la foto de una oferta antes de rendirse y dejarla sin foto para siempre.
_MAX_PHOTO_RETRY_ATTEMPTS = 3

_OFFER_ID_PATTERN = re.compile(r"offer_(\d+)_")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("scheduler")

CONFIG_PATH = Path(__file__).parent / "config.yaml"

# Mensajes del grupo ya confirmados ante Telegram (por poll_updates_loop)
# pero aún no convertidos en ofertas: se acumulan aquí hasta que toque
# procesarlos (cron programado o comando "/revisar").
_pending_messages: list[TelegramMessage] = []


_API_CONFIG: dict = {}


def _set_api_config(config: dict) -> None:
    import hashlib

    worker = config.get("updates_queue_url")
    token = config.get("telegram_bot_token") or ""
    if worker and token:
        _API_CONFIG.update(
            worker=worker,
            key=hashlib.sha256(f"queue:{token}".encode()).hexdigest(),
            tag=config.get("amazon_partner_tag"),
        )


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    _set_api_config(config)
    return config


def _max_processed_message_id(links_path: Path) -> int:
    """Último message_id ya registrado en `enlaces.txt` (sirve de ancla al
    barrido web de respaldo, para no reprocesar lo que ya se generó)."""
    if not links_path.exists():
        return 0
    max_id = 0
    with open(links_path, "r", encoding="utf-8") as f:
        for line in f:
            m = _OFFER_ID_PATTERN.search(line)
            if m:
                max_id = max(max_id, int(m.group(1)))
    return max_id


def _processed_offer_ids(links_path: Path) -> set[int]:
    if not links_path.exists():
        return set()
    return {int(m) for m in re.findall(r"offer_(\d+)_", links_path.read_text(encoding="utf-8"))}


def append_offer_link(links_path: Path, image_path: Path, offer) -> None:
    """Añade una línea a `output/enlaces.txt` con el enlace de afiliado de
    cada oferta generada, para poder añadirlo manualmente al publicar la
    historia en Instagram (este proyecto no publica nada automáticamente)."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    link = offer.affiliate_url or "(sin enlace)"
    line = f"[{timestamp}] {image_path.name} — {offer.title} (-{offer.discount_percent}%) — {link}\n"
    links_path.parent.mkdir(parents=True, exist_ok=True)
    with open(links_path, "a", encoding="utf-8") as f:
        f.write(line)


def _pending_photos_path(render_config: dict) -> Path:
    return Path(render_config.get("output_dir", "output")) / "fotos_pendientes.json"


def _load_pending_photos(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def _save_pending_photos(path: Path, items: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")


async def _fetch_offer_photo(offer: Offer, bot_token: str, photos_dir: Path) -> Optional[Path]:
    """Intenta conseguir la foto de `offer`: primero la que haya subido el
    canal a Telegram, y si no hay, la de la vista previa del enlace de
    afiliado (ver `bot.fetch_link_preview_photo`). Comparte la misma lógica
    entre el primer intento y los reintentos posteriores (`_retry_pending_photos`).

    Nota: NO se usa como respaldo la imagen que el canal incrusta en el
    propio mensaje (p.ej. img.bytelix.com/...) — esa versión lleva precio,
    estrellas y cartel de oferta superpuestos, justo lo que no queremos. Si
    Amazon/AliExpress no da una foto limpia, la oferta se genera sin foto en
    vez de usar esa versión con marca."""
    photo_path = None
    # Sorteo: el cartel del canal se usa entero (lleva premio, fecha y
    # cómo participar), sin recortes ni búsquedas en Amazon.
    if offer.promo_label == "SORTEO":
        if offer.photo_file_id:
            try:
                return await download_photo(bot_token, offer.photo_file_id, photos_dir / f"{offer.message_id}.jpg")
            except Exception:
                logger.exception("No se pudo descargar la foto del sorteo %s", offer.message_id)
        if offer.preview_image_url:
            return await asyncio.to_thread(
                fetch_link_preview_photo, offer.preview_image_url, photos_dir / f"{offer.message_id}_sorteo.jpg"
            )
        return None
    if offer.photo_file_id:
        try:
            photo_path = await download_photo(
                bot_token, offer.photo_file_id, photos_dir / f"{offer.message_id}.jpg"
            )
        except Exception:
            logger.exception("No se pudo descargar la foto de la oferta %s", offer.message_id)

    # Si el único "enlace" es la propia imagen del canal (con precio y
    # logos), no se usa entera: se pasa directamente al recorte de abajo.
    if photo_path is None and offer.source_url and offer.source_url != offer.preview_image_url:
        photo_path = await asyncio.to_thread(
            fetch_link_preview_photo, offer.source_url, photos_dir / f"{offer.message_id}.jpg"
        )

    # Si no hay foto original grande (Amazon bloquea la ficha desde
    # GitHub): foto oficial de la API de Amazon Afiliados (500 px) ampliada
    # con inteligencia artificial (ver upscale.py).
    if not photo_is_good(photo_path) and offer.affiliate_url and _API_CONFIG.get("worker"):
        api_photo = await asyncio.to_thread(
            fetch_amazon_api_photo, offer.affiliate_url, _API_CONFIG["worker"], _API_CONFIG["key"],
            photos_dir / f"{offer.message_id}_amazon.jpg", _API_CONFIG.get("tag"),
        )
        if api_photo is not None:
            bigger = await asyncio.to_thread(upscale_photo, api_photo)
            photo_path = bigger or (photo_path or api_photo)

    # Respaldo: Amazon bloquea muchísimo desde GitHub Actions (503), así
    # que si no hay foto limpia se recorta la zona del producto de la
    # imagen que publica el propio canal (sin precio ni logos).
    if photo_path is None and offer.preview_image_url:
        photo_path = await asyncio.to_thread(
            crop_channel_preview_photo, offer.preview_image_url, photos_dir / f"{offer.message_id}_canal.jpg"
        )
    # Foto propia del mensaje del canal (promos con imagen, sin plantilla).
    if photo_path is None and offer.preview_image_url and "telesco.pe" in offer.preview_image_url:
        photo_path = await asyncio.to_thread(
            fetch_link_preview_photo, offer.preview_image_url, photos_dir / f"{offer.message_id}_propia.jpg"
        )
    return photo_path


def photo_quality_note(photo_path: Optional[Path]) -> str:
    """Aviso para el chat privado si la foto conseguida es pequeña (se
    vería borrosa en la historia)."""
    if photo_path is None:
        return ""
    try:
        from PIL import Image

        with Image.open(photo_path) as im:
            side = max(im.size)
    except Exception:
        return ""
    if side >= _GOOD_PHOTO_PX:
        if is_ai_upscaled(photo_path):
            return ("\n\n🪄 Foto oficial de Amazon ampliada con IA. Si no te gusta, "
                    "pulsa 📷 Poner mi foto y la cambio también en el canal.")
        return ""
    return (f"\n\n📷 Foto pequeña ({side}px): NO se publica en el canal de Muse hasta "
            "que pulses 📷 Poner mi foto y me mandes una mejor.")


def needs_own_photo(photo_path: Optional[Path]) -> bool:
    """Sale el botón «📷 Poner mi foto»: sin foto, pequeña o ampliada con IA."""
    return photo_path is None or not photo_is_good(photo_path) or is_ai_upscaled(photo_path)


def photo_is_good(photo_path: Optional[Path]) -> bool:
    """La foto es lo bastante grande para que Muse la publique nítida."""
    if photo_path is None:
        return False
    try:
        from PIL import Image

        with Image.open(photo_path) as im:
            return max(im.size) >= _GOOD_PHOTO_PX
    except Exception:
        return False


_GOOD_PHOTO_PX = 700


async def _retry_pending_photos(config: dict) -> None:
    """Reintenta conseguir la foto de ofertas que ya se enviaron sin ella
    (p.ej. porque Amazon devolvió un error 5xx puntual en su momento) y, si
    esta vez sí se consigue, reenvía la imagen corregida por Telegram. Se
    llama al principio de cada ciclo, así que el reintento ocurre en el
    siguiente pase (~20 min después en GitHub Actions), cuando lo más
    probable es que el bloqueo puntual de Amazon ya haya desaparecido."""
    bot_token = config["telegram_bot_token"]
    render_config = config.get("render", {})
    delivery_chat_id = config.get("telegram_delivery_chat_id") or None
    output_dir = Path(render_config.get("output_dir", "output"))
    photos_dir = output_dir / "tmp_photos"
    pending_path = _pending_photos_path(render_config)

    pending = _load_pending_photos(pending_path)
    if not pending:
        return

    still_pending = []
    for i, item in enumerate(pending):
        offer = Offer(**item["offer"])
        if i > 0 and offer.source_url:
            await asyncio.sleep(0.7)
        photo_path = await _fetch_offer_photo(offer, bot_token, photos_dir)

        if photo_path is not None:
            item_store = offer_editor.recall(config, offer.message_id)
            if item_store and item_store.get("has_photo"):
                continue  # ya se rehízo a mano con foto
            image_path = render_offer(offer, render_config, photo_path=photo_path)
            caption = _offer_caption(offer)
            offer_editor.remember(config, offer, True)
            if delivery_chat_id:
                try:
                    await send_photo(
                        bot_token, delivery_chat_id, image_path,
                        caption="(foto conseguida tras reintento)\n" + caption + photo_quality_note(photo_path),
                        reply_markup=offer_keyboard(offer.message_id, needs_own_photo(photo_path)),
                    )
                    logger.info("Oferta %s reenviada con foto tras reintento", offer.message_id)
                except Exception:
                    logger.exception("No se pudo reenviar la oferta %s corregida", offer.message_id)
            if channel_ready(offer) and photo_is_good(photo_path):
                await channel_delivery.deliver(config, offer, image_path, caption)
            continue

        item["attempts"] = item.get("attempts", 0) + 1
        if item["attempts"] < _MAX_PHOTO_RETRY_ATTEMPTS:
            still_pending.append(item)
        else:
            logger.warning(
                "Oferta %s se queda sin foto definitivamente tras %d reintentos",
                offer.message_id, item["attempts"],
            )

    _save_pending_photos(pending_path, still_pending)


def channel_ready(offer: Offer) -> bool:
    """Solo pasa al canal de Muse lo que tiene enlace de tienda, o las
    reseñas de clientas (que normalmente no llevan enlace)."""
    if offer.affiliate_url:
        return True
    return bool(offer.is_customer_review and offer.review_kind == "clienta")


def _offer_caption(offer: Offer) -> str:
    """Texto que acompaña a cada oferta: el mismo para el chat privado y
    para el canal (título, etiqueta/descuento, precio y enlace final)."""
    link_line = offer.affiliate_url or "(sin enlace)"
    if offer.is_customer_review and not offer.discount_percent and not offer.promo_label:
        return f"{offer.title}\n{link_line}"
    badge = offer.promo_label or f"-{offer.discount_percent}%"
    middle = f"{badge}  ·  {offer.final_price}" if offer.final_price else badge
    title = f"{offer.title} · Talla {offer.size}" if offer.size else offer.title
    return f"{title}\n{middle}\n{link_line}"


async def _retry_pending_channel(config: dict) -> None:
    """Reintenta publicar en el canal las ofertas que fallaron en
    ejecuciones anteriores, regenerando su imagen igual que la primera vez."""
    bot_token = config["telegram_bot_token"]
    render_config = config.get("render", {})
    photos_dir = Path(render_config.get("output_dir", "output")) / "tmp_photos"

    async def render_pending(offer_dict: dict) -> Path:
        offer = Offer(**offer_dict)
        photo_path = await _fetch_offer_photo(offer, bot_token, photos_dir)
        return render_offer(offer, render_config, photo_path=photo_path)

    await channel_delivery.retry_pending(config, render_pending)


async def _generate_offers(messages: list[TelegramMessage], config: dict) -> int:
    """Filtra `messages` y genera una imagen por cada oferta válida.
    Devuelve el número de ofertas generadas."""
    bot_token = config["telegram_bot_token"]
    render_config = config.get("render", {})
    min_discount = config.get("filters", {}).get("min_discount_percent", 50)
    min_discount_aliexpress = config.get("filters", {}).get("min_discount_percent_aliexpress")
    delivery_chat_id = config.get("telegram_delivery_chat_id") or None

    output_dir = Path(render_config.get("output_dir", "output"))
    photos_dir = output_dir / "tmp_photos"
    links_path = output_dir / "enlaces.txt"

    await _retry_pending_photos(config)
    await _retry_pending_channel(config)

    offers = filter_offers(
        messages,
        min_discount_percent=min_discount,
        min_discount_percent_aliexpress=min_discount_aliexpress,
    )
    logger.info("Ofertas con descuento >= %d%% (AliExpress >= %s%%): %d", min_discount, min_discount_aliexpress, len(offers))
    # Los sorteos no llevan enlace de tienda: se enlaza la publicación del
    # canal, donde se explica cómo participar.
    for o in offers:
        if o.promo_label == "SORTEO" and not o.affiliate_url:
            try:
                from backfill_web import _group_username

                o.affiliate_url = f"https://t.me/{_group_username(config['telegram_group_id'])}/{o.message_id}"
            except Exception:
                logger.exception("No se pudo formar el enlace del sorteo %s", o.message_id)
    # El canal original edita a menudo sus mensajes y cada edición llega
    # como un update nuevo: una oferta ya enviada no se vuelve a enviar.
    already = _processed_offer_ids(links_path) | {int(k) for k in offer_editor._load_all(config).get("ofertas", {})}
    skipped = [o.message_id for o in offers if int(o.message_id) in already]
    if skipped:
        logger.info("Ya enviadas antes (ediciones del canal), no se repiten: %s", skipped)
    offers = [o for o in offers if int(o.message_id) not in already]
    if not offers:
        return 0

    new_pending_items = []
    for i, offer in enumerate(offers):
        if i > 0 and offer.source_url:
            # Si hay un atasco grande (p.ej. tras varias horas sin que el
            # cron se dispare) se piden muchas fotos a Amazon/AliExpress
            # seguidas desde la misma IP, justo el patrón que más dispara
            # sus bloqueos anti-bot. Un pequeño respiro entre peticiones
            # reduce cuántas fallan en el primer intento (el reintento del
            # siguiente ciclo sigue ahí como red de seguridad para las que
            # fallen de todos modos).
            await asyncio.sleep(0.7)

        photo_path = await _fetch_offer_photo(offer, bot_token, photos_dir)

        image_path = render_offer(offer, render_config, photo_path=photo_path)
        append_offer_link(links_path, image_path, offer)

        caption = _offer_caption(offer)
        has_photo = photo_path is not None
        offer_editor.remember(config, offer, has_photo)
        if delivery_chat_id:
            try:
                private_caption = caption if has_photo else offer_editor._no_photo_caption(caption)
                private_caption += photo_quality_note(photo_path)
                sent_id = await send_photo(
                    bot_token, delivery_chat_id, image_path,
                    caption=private_caption, reply_markup=offer_keyboard(offer.message_id, needs_own_photo(photo_path)),
                )
                offer_editor.remember(config, offer, has_photo, msg_id=sent_id)
            except Exception:
                logger.exception("No se pudo enviar la imagen de la oferta %s por Telegram", offer.message_id)

        # Copia idéntica en el canal privado (si está configurado). Va
        # después del chat privado y nunca lanza excepciones. Lo que llega
        # al canal lo publica Muse tal cual: sin enlace de tienda o sin foto
        # no se manda (salvo reseñas de clientas, que normalmente no llevan
        # enlace). Las que se quedan sin foto se mandan cuando se rehacen.
        if not has_photo:
            pass
        elif channel_ready(offer):
            # Foto pequeña: espera a que llegue una mejor (respuesta con foto).
            if photo_is_good(photo_path):
                await channel_delivery.deliver(config, offer, image_path, caption)
            else:
                logger.info("Oferta %s: foto pequeña, no va al canal hasta tener una mejor", offer.message_id)
                if delivery_chat_id:
                    try:
                        await _reply(
                            bot_token, delivery_chat_id,
                            f"📷 «{offer.title[:60]}» tiene la foto pequeña y NO ha ido al canal de Muse.\n"
                            "Mantén pulsada la oferta de arriba → Responder → manda una foto buena del producto.",
                        )
                    except Exception:
                        logger.exception("No se pudo avisar de la foto pequeña de %s", offer.message_id)
        elif channel_delivery.channel_id_from_config(config) and delivery_chat_id:
            try:
                await _reply(bot_token, delivery_chat_id, f"⚠️ Sin enlace: «{offer.title[:60]}» NO se ha enviado al canal de Muse.")
            except Exception:
                logger.exception("No se pudo avisar de la oferta sin enlace %s", offer.message_id)

        # Si no se consiguió foto pero había algo de donde sacarla (foto
        # subida o enlace de afiliado), se reintenta en el siguiente ciclo
        # en vez de dejarla sin foto para siempre (ver _retry_pending_photos).
        if photo_path is None and (offer.photo_file_id or offer.source_url):
            new_pending_items.append({"offer": dataclasses.asdict(offer), "attempts": 0})

    if new_pending_items:
        pending_path = _pending_photos_path(render_config)
        existing = _load_pending_photos(pending_path)
        _save_pending_photos(pending_path, existing + new_pending_items)

    logger.info(
        "Listo. Recuerda: este servicio NO publica en Instagram, solo genera "
        "las imagenes en '%s'.",
        render_config.get("output_dir", "output"),
    )
    return len(offers)


async def _augment_with_web_backfill(
    messages: list[TelegramMessage], config: dict
) -> list[TelegramMessage]:
    """Añade a `messages` (ya recibidos vía Bot API) los que el barrido
    web de respaldo encuentre desde el último mensaje registrado en
    `enlaces.txt` — necesario porque `get_updates` tiene un tope de 100
    mensajes por llamada y puede perder mensajes si el servicio ha estado
    parado o desconectado un rato. Deduplica por message_id (los de Bot
    API tienen prioridad porque ya traen `photo_file_id`). Usado tanto por
    el comando "/revisar"/cron como por la pasada puntual
    (`run_pipeline_oneoff_async`, p.ej. desde un cron externo como GitHub
    Actions)."""
    render_config = config.get("render", {})
    links_path = Path(render_config.get("output_dir", "output")) / "enlaces.txt"
    last_id = _max_processed_message_id(links_path)

    try:
        from backfill_web import _group_username, fetch_messages_since

        username = _group_username(config["telegram_group_id"])
        web_messages = await asyncio.to_thread(fetch_messages_since, username, last_id, 60)
        logger.info("Barrido web de respaldo desde el id %d: %d mensaje(s) recuperados", last_id, len(web_messages))
    except Exception:
        logger.exception("Error en el barrido web de respaldo; sigo solo con lo del sondeo")
        web_messages = []

    seen_ids = {m.message_id for m in messages}
    return messages + [m for m in web_messages if m.message_id not in seen_ids]


async def process_pending_offers(config: dict) -> int:
    """Convierte en ofertas los mensajes del grupo acumulados por
    `poll_updates_loop` desde la última vez que se procesaron (cron o
    "/revisar"), vacía el buffer, y los completa con el barrido web de
    respaldo (ver `_augment_with_web_backfill`)."""
    global _pending_messages
    messages, _pending_messages = _pending_messages, []
    logger.info("Procesando %d mensaje(s) del grupo acumulados por sondeo...", len(messages))

    merged = await _augment_with_web_backfill(messages, config)

    try:
        return await _generate_offers(merged, config)
    except Exception:
        logger.exception("Error generando ofertas a partir de los mensajes acumulados")
        return 0


async def run_pipeline_oneoff_async(config: dict) -> int:
    """Pasada única e independiente del pipeline: hace su propia consulta a
    Telegram (get_updates), la completa con el barrido web de respaldo
    (ver `_augment_with_web_backfill`) y genera ofertas con lo que
    encuentre. Pensada para uso manual/pruebas (`python scheduler.py
    --run-now`) o para un cron externo sin estado continuo (p.ej. GitHub
    Actions, que arranca un proceso nuevo cada vez) — cuando el servicio
    continuo (`poll_updates_loop`) NO está corriendo a la vez, si lo
    estuviera, esta llamada competiría por el mismo `get_updates` y ambas
    se robarían mensajes entre sí."""
    bot_token = config["telegram_bot_token"]
    group_id = config["telegram_group_id"]
    state_path = Path(config.get("state", {}).get("file", "state.json"))
    state_store = StateStore(state_path)

    logger.info("Consultando mensajes nuevos del grupo %s...", group_id)
    messages = await fetch_new_messages(
        bot_token, group_id, state_store, queue_url=config.get("updates_queue_url") or None
    )
    logger.info("Mensajes nuevos recibidos: %d", len(messages))

    merged = await _augment_with_web_backfill(messages, config)

    try:
        count = await _generate_offers(merged, config)
    except Exception:
        logger.exception("Error ejecutando el pipeline de generación de ofertas")
        count = 0

    # Botones Rehacer/Quitar y correcciones respondiendo a una oferta.
    from bot import PENDING_COMMANDS

    if PENDING_COMMANDS:
        await offer_editor.process_commands(config, list(PENDING_COMMANDS))
        PENDING_COMMANDS.clear()

    # Si alguien pulsó "Revisar ofertas ahora", se le contesta siempre,
    # haya o no ofertas (antes parecía que el botón no hacía nada).
    from bot import MANUAL_REVIEW_CHATS

    min_discount = config.get("filters", {}).get("min_discount_percent", 50)
    if count:
        text = f"✅ Listo: {count} oferta(s) nueva(s) enviada(s)."
    else:
        text = (
            f"✅ Revisado. No hay ofertas nuevas que cumplan el filtro "
            f"(Amazon {min_discount} % o más; AliExpress todas)."
        )
    # Quien lo pidiera desde el bot "Control revisa" recibe el resultado a
    # través del Worker (que es quien tiene el token de ese bot).
    queue_url = config.get("updates_queue_url")
    if queue_url:
        try:
            import hashlib

            import requests

            key = hashlib.sha256(f"queue:{bot_token}".encode()).hexdigest()
            await asyncio.to_thread(
                requests.post,
                queue_url.rstrip("/") + "/notify",
                json={"text": text},
                headers={"X-Queue-Key": key},
                timeout=20,
            )
        except Exception:
            logger.exception("No se pudo avisar del resultado a Control revisa")

    if MANUAL_REVIEW_CHATS:
        for chat_id in MANUAL_REVIEW_CHATS:
            try:
                await _reply(bot_token, chat_id, text)
            except Exception:
                logger.exception("No se pudo contestar a la revisión manual")
    return count


def run_pipeline() -> None:
    """Ejecuta una pasada completa del pipeline de forma síncrona (para pruebas manuales).
    No usar mientras `python scheduler.py` esté corriendo (ver `run_pipeline_oneoff_async`)."""
    config = load_config()
    asyncio.run(run_pipeline_oneoff_async(config))


async def _reply(bot_token: str, chat_id: str, text: str) -> None:
    bot = Bot(token=bot_token)
    async with bot:
        await bot.send_message(chat_id=chat_id, text=text)


async def poll_updates_loop(config: dict) -> None:
    """Único bucle de sondeo (long-polling) del servicio: consulta
    `get_updates`, persiste SIEMPRE el offset avanzado en state.json (ver
    nota de arquitectura al inicio del fichero), separa los mensajes del
    grupo (que se acumulan en `_pending_messages` para la siguiente pasada
    programada) del comando "/revisar" en el chat privado (que dispara una
    pasada inmediata).
    """
    bot_token = config["telegram_bot_token"]
    group_id = config["telegram_group_id"]
    delivery_chat_id = str(config.get("telegram_delivery_chat_id") or "")
    state_path = Path(config.get("state", {}).get("file", "state.json"))
    state_store = StateStore(state_path)
    bot = Bot(token=bot_token)

    logger.info("Escuchando actualizaciones de Telegram (grupo%s)...", " + comando /revisar" if delivery_chat_id else "")
    async with bot:
        while True:
            state = state_store.load()
            last_update_id = state.get("last_update_id", 0)
            offset = last_update_id + 1 if last_update_id else None
            try:
                updates = await bot.get_updates(
                    offset=offset,
                    timeout=25,
                    allowed_updates=["message", "channel_post", "edited_message", "edited_channel_post"],
                )
            except Exception:
                logger.exception("Error consultando updates de Telegram; reintentando en unos segundos.")
                await asyncio.sleep(5)
                continue

            if not updates:
                continue

            max_update_id = last_update_id
            triggered = False
            for update in updates:
                max_update_id = max(max_update_id, update.update_id)
                msg = (
                    update.message
                    or update.channel_post
                    or update.edited_message
                    or update.edited_channel_post
                )
                if msg is None:
                    continue

                if delivery_chat_id and str(msg.chat_id) == delivery_chat_id:
                    if (msg.text or "").strip().lower() == "/revisar":
                        triggered = True
                    continue

                if not _message_matches_group(msg, group_id):
                    continue

                text = msg.text or msg.caption or ""
                if msg.photo:
                    photo_file_id = msg.photo[-1].file_id
                elif msg.document and (msg.document.mime_type or "").startswith("image/"):
                    photo_file_id = msg.document.file_id
                else:
                    photo_file_id = None

                preview_options = getattr(msg, "link_preview_options", None)
                preview_url = None
                if preview_options and not getattr(preview_options, "is_disabled", False):
                    preview_url = getattr(preview_options, "url", None)

                _pending_messages.append(
                    TelegramMessage(
                        message_id=msg.message_id,
                        date=msg.date,
                        text=text,
                        photo_file_id=photo_file_id,
                        media_group_id=msg.media_group_id,
                        preview_url=preview_url,
                    )
                )

            # Persistir SIEMPRE, aunque no haya "/revisar": Telegram ya ha
            # confirmado estos updates igualmente al pedir este offset.
            state["last_update_id"] = max_update_id
            state_store.save(state)

            if triggered:
                await _reply(bot_token, delivery_chat_id, "Revisando el grupo de ofertas...")
                count = await process_pending_offers(config)
                reply = (
                    f"Listo — {count} oferta(s) nueva(s) generada(s)."
                    if count
                    else "Listo — no hay ofertas nuevas que cumplan el filtro."
                )
                await _reply(bot_token, delivery_chat_id, reply)


def build_scheduler(config: dict) -> AsyncIOScheduler:
    tz = config.get("schedule", {}).get("timezone", "UTC")
    hours = config.get("schedule", {}).get("hours", ["12:00", "18:00"])

    scheduler = AsyncIOScheduler(timezone=tz)
    for hour_str in hours:
        hour, minute = (int(part) for part in hour_str.split(":"))
        scheduler.add_job(
            process_pending_offers,
            args=[config],
            trigger=CronTrigger(hour=hour, minute=minute, timezone=tz),
            name=f"generate_offers_{hour_str}",
        )
        logger.info("Job programado a las %s (%s)", hour_str, tz)
    return scheduler


async def main_async(run_now: bool) -> None:
    config = load_config()
    logger.info("Iniciando telegram-instagram-story-generator...")

    scheduler = build_scheduler(config)
    scheduler.start()

    poll_task = asyncio.create_task(poll_updates_loop(config))

    if run_now:
        # Da un respiro al bucle de sondeo para que recoja lo que haya
        # pendiente antes de procesarlo.
        await asyncio.sleep(3)
        await process_pending_offers(config)

    logger.info("Servicio activo (cron + comando /revisar). Presiona Ctrl+C para detener.")
    try:
        await poll_task
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        logger.info("Deteniendo...")
        poll_task.cancel()
        scheduler.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generador de historias de Instagram a partir de ofertas de Telegram."
    )
    parser.add_argument(
        "--run-now",
        action="store_true",
        help="Ejecuta el pipeline una vez de inmediato (útil para pruebas), "
        "además de dejarlo programado a las horas configuradas.",
    )
    args = parser.parse_args()

    try:
        asyncio.run(main_async(run_now=args.run_now))
    except (KeyboardInterrupt, SystemExit):
        logger.info("Detenido por el usuario.")


if __name__ == "__main__":
    main()
