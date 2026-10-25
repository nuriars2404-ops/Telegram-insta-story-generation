"""Genera config.yaml a partir de config.yaml.example sustituyendo las
variables ${...} por el entorno (secrets del repo en GitHub Actions).
Solo se usa en CI; en local, config.yaml ya existe con los valores reales
y no se toca."""
import os
from pathlib import Path

TEMPLATE = Path(__file__).parent / "config.yaml.example"
OUTPUT = Path(__file__).parent / "config.yaml"


def main() -> None:
    content = TEMPLATE.read_text(encoding="utf-8")
    content = os.path.expandvars(content)
    OUTPUT.write_text(content, encoding="utf-8")


if __name__ == "__main__":
    main()
