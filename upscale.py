"""Ampliación con inteligencia artificial (Real-ESRGAN x4, en CPU) de las
fotos de producto pequeñas, p.ej. las de 500 px que da la API oficial de
Amazon Afiliados. Tarda ~2 s por foto y no necesita tarjeta gráfica."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

MODEL_PATH = Path(__file__).parent / "models" / "realesr-general-x4v3.onnx"
MAX_INPUT_PX = 700      # por encima ya se considera foto buena
MIN_INPUT_PX = 200      # por debajo no hay de dónde sacar detalle
TARGET_MAX_PX = 2000    # tamaño final (lado mayor)
_SESSION = None


def _session():
    global _SESSION
    if _SESSION is None:
        import onnxruntime as ort

        _SESSION = ort.InferenceSession(str(MODEL_PATH), providers=["CPUExecutionProvider"])
    return _SESSION


def upscale_photo(src: Path) -> Optional[Path]:
    """Devuelve la ruta de la foto ampliada (sufijo _ia.jpg) o None si no
    hace falta o no se puede."""
    try:
        import numpy as np
        from PIL import Image

        im = Image.open(src).convert("RGB")
        side = max(im.size)
        if side >= MAX_INPUT_PX or side < MIN_INPUT_PX or not MODEL_PATH.exists():
            return None
        sess = _session()
        x = np.asarray(im, dtype=np.float32).transpose(2, 0, 1)[None] / 255.0
        y = sess.run(None, {sess.get_inputs()[0].name: x})[0][0]
        y = (np.clip(y, 0, 1).transpose(1, 2, 0) * 255).round().astype(np.uint8)
        out = Image.fromarray(y)
        if max(out.size) > TARGET_MAX_PX:
            ratio = TARGET_MAX_PX / max(out.size)
            out = out.resize((round(out.width * ratio), round(out.height * ratio)), Image.LANCZOS)
        dest = src.with_name(src.stem + "_ia.jpg")
        out.save(dest, quality=95)
        logger.info("Foto ampliada con IA: %s -> %s", im.size, out.size)
        return dest
    except Exception:
        logger.exception("No se pudo ampliar la foto %s", src)
        return None


def is_ai_upscaled(path: Optional[Path]) -> bool:
    return bool(path) and Path(path).stem.endswith("_ia")
