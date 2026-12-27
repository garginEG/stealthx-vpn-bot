"""Dedicated entry point: only an explicit family-specific config file is loaded."""
from __future__ import annotations

import os
from pathlib import Path
from dotenv import dotenv_values


def configure() -> None:
    path = Path(__file__).resolve().with_name('.env.family')
    if path.is_file():
        values = dotenv_values(path, interpolate=False)
        for k, v in values.items():
            if k.startswith('FAMILY_') and v is not None:
                os.environ.setdefault(k, v)


if __name__ == '__main__':
    configure()
    from family.bot import cli
    cli()
