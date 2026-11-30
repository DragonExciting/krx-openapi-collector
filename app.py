"""
KRX Open API → PostgreSQL 수집기 진입점 (run.bat 또는 python app.py).
"""
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path


def _setup_logging():
    log_dir = Path(__file__).with_name("logs")
    log_dir.mkdir(exist_ok=True)
    handler = RotatingFileHandler(log_dir / "krx_collector.log", maxBytes=5_000_000, backupCount=5,
                                  encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(threadName)s: %(message)s"))
    logger = logging.getLogger("krx")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)


def main():
    _setup_logging()
    import gui

    gui.main()


if __name__ == "__main__":
    main()
