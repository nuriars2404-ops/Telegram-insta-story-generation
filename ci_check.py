"""Punto de entrada para una revisión puntual sin estado continuo —
pensado para un cron externo como GitHub Actions, que arranca un proceso
Python nuevo cada vez (sin `poll_updates_loop` corriendo).

Consulta Bot API (get_updates) + barrido web de respaldo, genera y envía
por Telegram las ofertas nuevas que encuentre. NO lo ejecutes a la vez
que `python scheduler.py` esté corriendo en otro sitio (p.ej. tu Mac):
ambos competirían por el mismo get_updates y se robarían mensajes entre
sí (ver docstring de run_pipeline_oneoff_async en scheduler.py)."""
import asyncio

from scheduler import load_config, run_pipeline_oneoff_async


def main() -> None:
    config = load_config()
    count = asyncio.run(run_pipeline_oneoff_async(config))
    print(f"Ofertas nuevas generadas y enviadas: {count}")


if __name__ == "__main__":
    main()
