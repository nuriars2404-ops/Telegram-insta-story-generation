"""Segunda entrega de cada oferta: una copia idéntica (mismo PNG como
documento, mismo texto con el enlace) en un canal privado de Telegram,
del que otro bot lector (distinto de este) recoge las ofertas para
publicarlas como historia en Instagram.

Reglas:
- Se activa solo si `telegram_offers_channel_id` está configurado en
  config.yaml.example (o en la variable de entorno
  TELEGRAM_OFFERS_CHANNEL_ID, que tiene prioridad). Vacío = apagado.
- Nunca lanza excepciones hacia fuera: un fallo del canal no puede
  afectar al envío a tu chat privado.
- Sin duplicados: cada oferta se identifica por el message_id del mensaje
  original del canal de ofertas, y se apunta en state.json (clave "canal",
  que el workflow ya guarda en el repo) en cuanto Telegram confirma el envío.
- Reintentos seguros: dentro de la misma ejecución solo se reintenta
  cuando hay certeza de que el mensaje NO llegó (límite de flood o error
  de conexión antes de enviar). Si Telegram tarda en responder (timeout),
  el mensaje puede haber llegado igualmente, así que NO se reintenta y se
  da por enviado, para no publicar la misma oferta dos veces. Los fallos
  seguros que persisten se guardan como pendientes y se reintentan en las
  siguientes ejecuciones (cada ~20 min), hasta un máximo de intentos.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from pathlib import Path
from typing import Optional

from telegram import Bot
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut

logger = logging.getLogger("channel_delivery")

# Reintentos dentro de una misma ejecución (solo errores seguros).
_MAX_IN_RUN_ATTEMPTS = 3
# Ejecuciones siguientes en las que se reintenta una oferta pendiente
# (6 ejecuciones ≈ 2 horas) antes de descartarla definitivamente.
_MAX_PENDING_RUNS = 6
# Cuántos ids enviados se recuerdan (de sobra para el ritmo del canal).
_SENT_IDS_KEEP = 2000


def channel_id_from_config(config: dict) -> Optional[str]:
    import os
    raw = os.environ.get("TELEGRAM_OFFERS_CHANNEL_ID") or config.get("telegram_offers_channel_id")
    if raw is None:
        return None
    value = str(raw).strip()
    # Sin secret, os.path.expandvars deja el texto "${...}" tal cual.
    if not value or value.startswith("${"):
        return None
    return value


def state_path(config: dict) -> Path:
    # Se guarda dentro de state.json (clave "canal"), que el workflow ya
    # sube al repo tras cada ejecución.
    return Path(config.get("state", {}).get("file", "state.json"))


def load_state(path: Path) -> dict:
    full = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data = full.get("canal") or {}
    data.setdefault("enviadas", [])
    data.setdefault("pendientes", [])
    data.setdefault("mensajes", {})  # id de oferta -> message_id en el canal
    data.setdefault("documentos", {})  # id de oferta -> message_id del PNG original
    # Enlaces publicados en las últimas horas: {"url": ..., "t": epoch}.
    # Solo evitan repetir el MISMO anuncio el mismo día; si el canal
    # original vuelve a sacar el producto otro día, se publica de nuevo.
    now = time.time()
    data["urls"] = [
        u for u in (
            {"url": x, "t": now} if isinstance(x, str) else x for x in data.get("urls", [])
        )
        if now - u.get("t", 0) < _URL_WINDOW_S
    ]
    return data


def save_state(path: Path, state: dict) -> None:
    state["enviadas"] = state["enviadas"][-_SENT_IDS_KEEP:]
    state["urls"] = [u for u in state.get("urls", []) if time.time() - u.get("t", 0) < _URL_WINDOW_S]
    msgs = state.get("mensajes", {})
    if len(msgs) > 500:
        state["mensajes"] = dict(list(msgs.items())[-500:])
    full = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    full["canal"] = state
    path.write_text(json.dumps(full, indent=2, ensure_ascii=False), encoding="utf-8")


_LAST_SENT_ID: dict = {}
_URL_WINDOW_S = 12 * 3600  # 12 h


async def _send_once(bot_token: str, channel_id: str, image_path: Path, caption: str) -> None:
    bot = Bot(token=bot_token)
    async with bot:
        with open(image_path, "rb") as f:
            # Como foto (no como archivo): así el bot lector de Muse la
            # recibe en message.photo y la descarga directamente.
            msg = await bot.send_photo(
                chat_id=channel_id,
                photo=f,
                caption=caption[:1024],
            )
        _LAST_SENT_ID["id"] = msg.message_id
        _LAST_SENT_ID.pop("doc", None)
        # La vista pública del canal reduce las fotos a 450x800 y Telegram
        # las comprime: justo debajo va el PNG original 1080x1920, con el
        # mismo texto. (Telegram no deja juntar foto y archivo en un mismo
        # grupo.) Si falla, la foto ya está publicada y no se repite.
        try:
            with open(image_path, "rb") as f:
                doc = await bot.send_document(
                    chat_id=channel_id,
                    document=f,
                    filename=Path(image_path).name,
                    caption=caption[:1024],
                    reply_to_message_id=msg.message_id,
                    disable_content_type_detection=True,
                )
            _LAST_SENT_ID["doc"] = doc.message_id
        except Exception:
            logger.exception("Canal: la foto se publicó pero el PNG original no")


async def _send_with_retries(bot_token: str, channel_id: str, image_path: Path, caption: str, key: int) -> str:
    """Devuelve "enviada", "dudosa" (timeout: puede haber llegado) o
    "fallida" (seguro que no llegó)."""
    for attempt in range(1, _MAX_IN_RUN_ATTEMPTS + 1):
        try:
            await _send_once(bot_token, channel_id, image_path, caption)
            return "enviada"
        except RetryAfter as e:
            wait = getattr(e, "retry_after", 5) or 5
            wait = wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait)
            logger.warning("Canal: límite de Telegram con la oferta %s, espero %ss (intento %d)", key, wait, attempt)
            await asyncio.sleep(min(wait + 1, 60))
        except TimedOut:
            # Puede haberse publicado aunque no llegara la respuesta.
            logger.warning(
                "Canal: timeout enviando la oferta %s; NO se reintenta para no duplicarla "
                "(revisa el canal si falta)", key,
            )
            return "dudosa"
        except (BadRequest, Forbidden) as e:
            # Configuración: id del canal mal puesto o bot sin permisos.
            logger.error("Canal: Telegram rechazó la oferta %s: %s", key, e)
            return "fallida"
        except NetworkError as e:
            logger.warning("Canal: error de red con la oferta %s (intento %d): %s", key, attempt, e)
            await asyncio.sleep(3 * attempt)
        except Exception:
            logger.exception("Canal: error inesperado con la oferta %s", key)
            return "fallida"
    return "fallida"


async def deliver(config: dict, offer, image_path: Path, caption: str) -> None:
    """Publica en el canal la oferta ya generada (mismo PNG y mismo texto
    que el chat privado). No lanza nunca excepciones."""
    try:
        channel_id = channel_id_from_config(config)
        if not channel_id:
            return
        path = state_path(config)
        state = load_state(path)
        key = int(offer.message_id)
        if key in state["enviadas"]:
            logger.info("Canal: la oferta %s ya estaba publicada, no se repite", key)
            return
        url = getattr(offer, "affiliate_url", None)
        if url and any(u["url"] == url for u in state["urls"]):
            logger.info("Canal: el enlace de la oferta %s ya se publicó con otra oferta, no se repite", key)
            state["enviadas"].append(key)
            save_state(path, state)
            return

        result = await _send_with_retries(config["telegram_bot_token"], channel_id, image_path, caption, key)
        state = load_state(path)
        if result in ("enviada", "dudosa"):
            state["enviadas"].append(key)
            if url:
                state["urls"].append({"url": url, "t": time.time()})
            if result == "enviada" and _LAST_SENT_ID.get("id"):
                state["mensajes"][str(key)] = _LAST_SENT_ID["id"]
                if _LAST_SENT_ID.get("doc"):
                    state["documentos"][str(key)] = _LAST_SENT_ID["doc"]
            state["pendientes"] = [p for p in state["pendientes"] if p["key"] != key]
            logger.info("Canal: oferta %s %s", key, "publicada" if result == "enviada" else "marcada como enviada (timeout)")
        elif not any(p["key"] == key for p in state["pendientes"]):
            state["pendientes"].append(
                {"key": key, "offer": dataclasses.asdict(offer), "caption": caption, "runs": 0}
            )
            logger.warning("Canal: oferta %s queda pendiente para la siguiente ejecución", key)
        save_state(path, state)
    except Exception:
        logger.exception("Canal: fallo inesperado; el envío al chat privado no se ve afectado")


async def retry_pending(config: dict, render_pending) -> None:
    """Reintenta las ofertas que no pudieron publicarse en el canal en
    ejecuciones anteriores. `render_pending(offer_dict)` debe devolver la
    ruta del PNG regenerado (las imágenes no se guardan entre ejecuciones
    de GitHub Actions)."""
    try:
        channel_id = channel_id_from_config(config)
        if not channel_id:
            return
        path = state_path(config)
        state = load_state(path)
        if not state["pendientes"]:
            return

        remaining = []
        for item in state["pendientes"]:
            key = item["key"]
            if key in state["enviadas"]:
                continue
            try:
                image_path = await render_pending(item["offer"])
            except Exception:
                logger.exception("Canal: no se pudo regenerar la imagen de la oferta pendiente %s", key)
                image_path = None
            result = "fallida"
            if image_path is not None:
                result = await _send_with_retries(config["telegram_bot_token"], channel_id, image_path, item["caption"], key)
            if result in ("enviada", "dudosa"):
                state["enviadas"].append(key)
                if result == "enviada" and _LAST_SENT_ID.get("id"):
                    state["mensajes"][str(key)] = _LAST_SENT_ID["id"]
                logger.info("Canal: oferta pendiente %s publicada", key)
                continue
            item["runs"] = item.get("runs", 0) + 1
            if item["runs"] < _MAX_PENDING_RUNS:
                remaining.append(item)
            else:
                logger.error("Canal: oferta %s descartada tras %d ejecuciones fallidas", key, item["runs"])
        state["pendientes"] = remaining
        save_state(path, state)
    except Exception:
        logger.exception("Canal: fallo reintentando pendientes; el chat privado no se ve afectado")


def is_published(config: dict, key: int) -> bool:
    return int(key) in load_state(state_path(config))["enviadas"]


async def edit_published(config: dict, key: int, image_path: Path, caption: str) -> bool:
    """Sustituye la imagen y el texto de una oferta ya publicada en el
    canal. Devuelve False si no se sabe qué mensaje es o Telegram lo rechaza."""
    channel_id = channel_id_from_config(config)
    msg_id = load_state(state_path(config))["mensajes"].get(str(int(key)))
    if not channel_id or not msg_id:
        return False
    try:
        from bot import edit_document

        await edit_document(config["telegram_bot_token"], channel_id, msg_id, image_path, caption, as_photo=True)
        doc_id = load_state(state_path(config))["documentos"].get(str(int(key)))
        if doc_id:
            try:
                await edit_document(config["telegram_bot_token"], channel_id, doc_id, image_path, caption)
            except Exception:
                logger.exception("Canal: no se pudo cambiar el PNG original de la oferta %s", key)
        return True
    except Exception:
        logger.exception("Canal: no se pudo editar la oferta %s", key)
        return False


async def remove_published(config: dict, key: int) -> str:
    """Borra del canal una oferta publicada y la marca para no volver a
    mandarla. Devuelve "borrada", "no_estaba" o "error"."""
    channel_id = channel_id_from_config(config)
    path = state_path(config)
    state = load_state(path)
    key = int(key)
    msg_id = state["mensajes"].get(str(key))
    state["pendientes"] = [p for p in state["pendientes"] if p["key"] != key]
    if key not in state["enviadas"]:
        state["enviadas"].append(key)  # así no se publica más tarde
        save_state(path, state)
        return "no_estaba"
    if not channel_id or not msg_id:
        save_state(path, state)
        return "error"
    try:
        bot = Bot(token=config["telegram_bot_token"])
        async with bot:
            await bot.delete_message(chat_id=channel_id, message_id=msg_id)
            doc_id = state["documentos"].get(str(key))
            if doc_id:
                try:
                    await bot.delete_message(chat_id=channel_id, message_id=doc_id)
                except Exception:
                    logger.exception("Canal: no se pudo borrar el PNG original de la oferta %s", key)
        state["mensajes"].pop(str(key), None)
        state["documentos"].pop(str(key), None)
        save_state(path, state)
        return "borrada"
    except Exception:
        logger.exception("Canal: no se pudo borrar la oferta %s", key)
        save_state(path, state)
        return "error"
