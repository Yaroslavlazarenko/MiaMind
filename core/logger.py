import logging
import os
from logging.handlers import RotatingFileHandler

# Mounted from the host, so logs survive recreating the container
LOG_DIR = os.getenv("LOG_DIR", "/app/data/logs")

def setup_logging(quiet: bool = False):
    # Create a logger
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)

    # These write every address they call, and an address can contain a key
    for name in ("httpx", "httpx2", "websockets"):
        logging.getLogger(name).setLevel(logging.WARNING)

    # Create formatters
    console_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(name)s - %(message)s')

    # Create console handler
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.ERROR if quiet else logging.INFO)
    console_handler.setFormatter(console_formatter)

    # Clear existing handlers if any, to avoid duplicates
    if logger.hasHandlers():
        logger.handlers.clear()

    # Add handler to logger
    logger.addHandler(console_handler)

    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        file_handler = RotatingFileHandler(
            os.path.join(LOG_DIR, "mia.log"), maxBytes=5_000_000, backupCount=5, encoding="utf-8"
        )
        file_handler.setFormatter(console_formatter)
        logger.addHandler(file_handler)
    except OSError as e:
        logger.warning(f"File log is off: {e}")

    return logger
