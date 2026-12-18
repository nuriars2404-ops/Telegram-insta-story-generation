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


def _sync_with_remote() -> None:
    """GitHub Actions descarga el repo tal como estaba al LANZAR la
    ejecución. Si otra revisión terminó mientras esta esperaba en cola,
    su state.json (lo ya enviado) no estaría aquí y se repetirían
    ofertas. Por eso se trae lo último del repo antes de empezar."""
    import subprocess

    try:
        subprocess.run(["git", "fetch", "-q", "origin", "main"], check=True, timeout=60)
        if subprocess.run(["git", "merge", "-q", "--ff-only", "origin/main"], timeout=60).returncode != 0:
            subprocess.run(["git", "reset", "-q", "--hard", "origin/main"], check=True, timeout=60)
        print("Estado sincronizado con lo último del repo.")
    except Exception as exc:  # noqa: BLE001
        print(f"Aviso: no se pudo sincronizar con el repo ({exc}).")


def main() -> None:
    _sync_with_remote()
    config = load_config()
    count = asyncio.run(run_pipeline_oneoff_async(config))
    print(f"Ofertas nuevas generadas y enviadas: {count}")


if __name__ == "__main__":
    main()
