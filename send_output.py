"""Envía puntualmente todas las imágenes que haya ahora mismo en output/ al
chat privado configurado (telegram_delivery_chat_id), con una pequeña pausa
entre envíos para no disparar los límites de flood de Telegram."""
from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from bot import send_photo
from scheduler import load_config

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("send_output")


def _captions_from_enlaces(links_path: Path) -> dict[str, str]:
    """Mapea nombre de fichero -> "Título (-NN%) enlace" leído de enlaces.txt."""
    captions: dict[str, str] = {}
    if not links_path.exists():
        return captions
    line_pattern = re.compile(r"^\[.*?\]\s+(\S+\.png)\s+—\s+(.*)$")
    for line in links_path.read_text(encoding="utf-8").splitlines():
        match = line_pattern.match(line.strip())
        if match:
            captions[match.group(1)] = match.group(2)
    return captions


async def main() -> None:
    config = load_config()
    bot_token = config["telegram_bot_token"]
    delivery_chat_id = config.get("telegram_delivery_chat_id")
    if not delivery_chat_id:
        logger.error("telegram_delivery_chat_id no configurado.")
        return

    output_dir = Path(config.get("render", {}).get("output_dir", "output"))
    captions = _captions_from_enlaces(output_dir / "enlaces.txt")
    images = sorted(output_dir.glob("*.png"))
    logger.info("Enviando %d imagen(es) a %s...", len(images), delivery_chat_id)

    for i, image_path in enumerate(images, start=1):
        caption = captions.get(image_path.name, image_path.name)
        try:
            await send_photo(bot_token, delivery_chat_id, image_path, caption=caption)
            logger.info("[%d/%d] Enviada: %s", i, len(images), image_path.name)
        except Exception:
            logger.exception("[%d/%d] Fallo al enviar %s", i, len(images), image_path.name)
        await asyncio.sleep(1.2)

    logger.info("Listo.")


if __name__ == "__main__":
    asyncio.run(main())
