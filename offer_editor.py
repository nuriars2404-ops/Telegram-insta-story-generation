"""Rehacer y corregir ofertas ya enviadas, desde el chat privado.

- Botón "🔄 Rehacer": vuelve a buscar la foto y regenera la imagen.
- Botón "🗑 Quitar del canal": la borra del canal de Muse (o evita que
  llegue a publicarse).
- Responder a una oferta con texto (o con una foto) la corrige. Se
  entienden frases sencillas, una por línea, por ejemplo:
      título: Pack 4 Sanytol
      etiqueta: 3x2          (o 2x1, PROMO, "sin etiqueta")
      descuento: 50
      precio: 9,99€          antes: 19,99€
      enlace: https://...
      es reseña personal     /  es reseña de clienta  /  no es reseña
      rehacer   /   quitar
  y una foto enviada como respuesta se usa como foto del producto.

La imagen corregida sustituye a la anterior en el chat privado y, si ya
estaba publicada, también en el canal de Muse (antes de que Muse la lea).
Las ofertas se recuerdan en state.json (clave "ofertas").
"""
from __future__ import annotations

import dataclasses
import json
import logging
import re
from pathlib import Path
from typing import Optional

import channel_delivery
from filter_offers import Offer

logger = logging.getLogger("offer_editor")

_KEEP = 400

HELP_TEXT = (
    "Para corregir una oferta, respóndeme a su mensaje con una o varias líneas:\n"
    "• título: …\n"
    "• etiqueta: 2x1 / 3x2 / PROMO / sin etiqueta\n"
    "• descuento: 50\n"
    "• precio: 9,99€  ·  antes: 19,99€\n"
    "• enlace: https://…\n"
    "• es reseña personal / es reseña de clienta / no es reseña\n"
    "• rehacer · quitar\n"
    "O respóndele con una foto para usarla como foto del producto."
)


def _state_path(config: dict) -> Path:
    return Path(config.get("state", {}).get("file", "state.json"))


def _load_all(config: dict) -> dict:
    path = _state_path(config)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _save_all(config: dict, full: dict) -> None:
    _state_path(config).write_text(json.dumps(full, indent=2, ensure_ascii=False), encoding="utf-8")


def remember(config: dict, offer: Offer, has_photo: bool, manual_photo: Optional[str] = None) -> None:
    full = _load_all(config)
    store = full.setdefault("ofertas", {})
    key = str(offer.message_id)
    previous = store.pop(key, {})
    store[key] = {
        "offer": dataclasses.asdict(offer),
        "has_photo": has_photo,
        "foto_manual": manual_photo or previous.get("foto_manual"),
    }
    if len(store) > _KEEP:
        full["ofertas"] = dict(list(store.items())[-_KEEP:])
    _save_all(config, full)


def recall(config: dict, offer_id: int) -> Optional[dict]:
    return _load_all(config).get("ofertas", {}).get(str(offer_id))


def _clean_value(v: str) -> str:
    return v.strip().strip('"«»“”').strip()


def apply_corrections(offer: Offer, text: str) -> tuple[list[str], list[str]]:
    """Aplica las correcciones de `text` sobre `offer`. Devuelve (hecho,
    no entendido)."""
    done, unknown = [], []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        m = re.match(r"^(t[ií]tulo|nombre)\s*[:=\-]?\s*(.+)$", line, re.I)
        if m:
            offer.title = _clean_value(m.group(2))
            done.append(f"título → {offer.title}")
            continue
        m = re.match(r"^(etiqueta|promo)\s*[:=\-]?\s*(.+)$", line, re.I)
        if m:
            val = _clean_value(m.group(2))
            if val.lower() in ("no", "ninguna", "quitar", "sin etiqueta", "nada"):
                offer.promo_label = None
                done.append("sin etiqueta")
            else:
                compact = re.sub(r"\s", "", val)
                offer.promo_label = compact.lower() if re.fullmatch(r"\d[xX×]\d", compact) else val.upper()
                offer.is_customer_review = False
                done.append(f"etiqueta → {offer.promo_label}")
            continue
        if low in ("sin etiqueta", "quita la etiqueta"):
            offer.promo_label = None
            done.append("sin etiqueta")
            continue
        m = re.match(r"^(descuento|dto)\s*[:=\-]?\s*-?\s*(\d{1,3})\s*%?$", line, re.I)
        if m:
            offer.discount_percent = int(m.group(2))
            offer.promo_label = None
            offer.is_customer_review = False
            done.append(f"descuento → -{offer.discount_percent}%")
            continue
        m = re.match(r"^(precio|ahora)\s*[:=\-]?\s*(.+)$", line, re.I)
        if m:
            offer.final_price = _clean_value(m.group(2))
            if not re.search(r"€|\$", offer.final_price):
                offer.final_price += "€"
            done.append(f"precio → {offer.final_price}")
            continue
        m = re.match(r"^(antes|precio anterior)\s*[:=\-]?\s*(.+)$", line, re.I)
        if m:
            offer.original_price = _clean_value(m.group(2))
            if not re.search(r"€|\$", offer.original_price):
                offer.original_price += "€"
            done.append(f"antes → {offer.original_price}")
            continue
        m = re.match(r"^(enlace|link)\s*[:=\-]?\s*(https?://\S+)$", line, re.I)
        if m:
            offer.affiliate_url = m.group(2)
            done.append("enlace cambiado")
            continue
        if re.search(r"rese[ñn]a\s+personal|es\s+de\s+(mi\s+jefa|la\s+jefa)", low) and not low.startswith("no"):
            offer.is_customer_review, offer.review_kind, offer.promo_label = True, "personal", None
            offer.title = "Reseña personal"
            done.append("es reseña personal")
            continue
        if re.search(r"rese[ñn]a\s+de\s+clienta", low) and not low.startswith("no"):
            offer.is_customer_review, offer.review_kind, offer.promo_label = True, "clienta", None
            offer.title = "Reseña de clienta"
            done.append("es reseña de clienta")
            continue
        if re.search(r"no\s+es\s+(una\s+)?rese[ñn]a", low):
            offer.is_customer_review, offer.review_kind = False, None
            if offer.title.startswith("Reseña"):
                offer.title = "Promo especial"
            if not offer.promo_label and not offer.discount_percent:
                offer.promo_label = "PROMO"
            done.append("ya no es reseña")
            continue
        if low in ("rehacer", "rehazla", "otra vez", "repite"):
            done.append("rehacer")
            continue
        unknown.append(line)
    return done, unknown


async def process_commands(config: dict, commands: list[dict]) -> None:
    """Procesa los botones y respuestas recogidos en esta ejecución.
    Solo se aceptan del chat privado configurado."""
    # Importes aquí para evitar el ciclo scheduler <-> offer_editor.
    from bot import download_photo, edit_document, offer_keyboard
    from renderer import render_offer
    from scheduler import _fetch_offer_photo, _offer_caption, _reply, channel_ready

    owner = str(config.get("telegram_delivery_chat_id") or "")
    bot_token = config["telegram_bot_token"]
    render_config = config.get("render", {})
    photos_dir = Path(render_config.get("output_dir", "output")) / "tmp_photos"

    for cmd in commands:
        chat_id = cmd["chat_id"]
        if str(chat_id) != owner:
            logger.warning("Orden ignorada de un chat desconocido")
            continue
        offer_id = cmd["offer_id"]
        try:
            if cmd["kind"] == "quitar":
                result = await channel_delivery.remove_published(config, offer_id)
                await _reply(bot_token, chat_id, {
                    "borrada": "🗑 Quitada del canal de Muse.",
                    "no_estaba": "🗑 No estaba en el canal; ya no se publicará.",
                    "error": "⚠️ No he podido quitarla del canal (¿más de 48 h?). Bórrala a mano.",
                }[result])
                continue

            item = recall(config, offer_id)
            if item is None:
                await _reply(bot_token, chat_id, "⚠️ No encuentro los datos de esa oferta (es muy antigua).")
                continue
            offer = Offer(**item["offer"])
            manual_photo = item.get("foto_manual")
            notes: list[str] = []

            if cmd["kind"] == "corregir":
                if cmd.get("photo_file_id"):
                    manual_photo = cmd["photo_file_id"]
                    notes.append("foto nueva")
                text = (cmd.get("text") or "").strip()
                if re.fullmatch(r"(quitar|qu[ií]tala|borrar|b[oó]rrala)( del canal)?", text.lower()):
                    result = await channel_delivery.remove_published(config, offer_id)
                    await _reply(bot_token, chat_id, "🗑 Quitada del canal de Muse." if result != "error" else "⚠️ No he podido quitarla del canal.")
                    continue
                if text:
                    done, unknown = apply_corrections(offer, text)
                    notes += done
                    if unknown and not done and not cmd.get("photo_file_id"):
                        await _reply(bot_token, chat_id, "🤔 No te he entendido.\n\n" + HELP_TEXT)
                        continue
                    if unknown:
                        notes.append("no entendido: " + " | ".join(unknown)[:200])

            # Foto: la manual manda; si no, se vuelve a buscar.
            photo_path = None
            if manual_photo:
                try:
                    photo_path = await download_photo(bot_token, manual_photo, photos_dir / f"{offer_id}_manual.jpg")
                except Exception:
                    logger.exception("No se pudo descargar la foto manual")
            if photo_path is None:
                photo_path = await _fetch_offer_photo(offer, bot_token, photos_dir)

            image_path = render_offer(offer, render_config, photo_path=photo_path)
            caption = _offer_caption(offer)
            has_photo = photo_path is not None
            remember(config, offer, has_photo, manual_photo)

            private_caption = caption if has_photo else _no_photo_caption(caption)
            try:
                await edit_document(bot_token, chat_id, cmd["message_id"], image_path, private_caption, offer_keyboard(offer_id))
            except Exception:
                logger.exception("No se pudo editar el mensaje; envío uno nuevo")
                from bot import send_photo
                await send_photo(bot_token, chat_id, image_path, caption=private_caption, reply_markup=offer_keyboard(offer_id))

            channel_note = ""
            if channel_delivery.channel_id_from_config(config):
                if channel_delivery.is_published(config, offer_id):
                    if await channel_delivery.edit_published(config, offer_id, image_path, caption):
                        channel_note = "También cambiada en el canal de Muse."
                    else:
                        channel_note = "⚠️ En el canal de Muse no he podido cambiarla."
                elif has_photo and channel_ready(offer):
                    await channel_delivery.deliver(config, offer, image_path, caption)
                    channel_note = "Enviada al canal de Muse."
                elif not has_photo:
                    channel_note = "Sigue sin foto: respóndeme a la oferta con una foto del producto."

            summary = "✅ Rehecha" + (": " + ", ".join(notes) if notes else "") + "."
            if channel_note:
                summary += "\n" + channel_note
            await _reply(bot_token, chat_id, summary)
        except Exception:
            logger.exception("Error procesando la orden %s", cmd.get("kind"))
            try:
                await _reply(bot_token, chat_id, "⚠️ Algo ha fallado al rehacer esa oferta.")
            except Exception:
                pass


def _no_photo_caption(caption: str) -> str:
    return (
        "⚠️ SIN FOTO: no se ha enviado al canal de Muse. Pulsa 🔄 Rehacer o "
        "respóndeme a este mensaje con una foto del producto.\n\n" + caption
    )
