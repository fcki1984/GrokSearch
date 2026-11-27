import logging
from logging.handlers import TimedRotatingFileHandler
from .config import config

logger = logging.getLogger("grok_search")
logger.setLevel(getattr(logging, config.log_level, logging.INFO))

_formatter = logging.Formatter(
    "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

if not logger.handlers:
    try:
        log_dir = config.log_dir
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "grok_search.log"

        file_handler = TimedRotatingFileHandler(
            log_file,
            when="midnight",
            interval=1,
            backupCount=14,
            encoding="utf-8",
        )
        file_handler.suffix = "%Y%m%d"
        file_handler.setLevel(getattr(logging, config.log_level, logging.INFO))
        file_handler.setFormatter(_formatter)
        logger.addHandler(file_handler)
    except OSError:
        logger.addHandler(logging.NullHandler())


async def log_info(ctx, message: str, is_debug: bool = False):
    if is_debug:
        logger.info(message)

    if ctx:
        await ctx.info(message)


def log_debug(message: str) -> None:
    if config.debug_enabled:
        logger.debug(message)
