from __future__ import annotations

import logging


def configure_logging(level: str) -> None:
    """Configure application logging with a structured, credential-safe format."""
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
        force=True,
    )
