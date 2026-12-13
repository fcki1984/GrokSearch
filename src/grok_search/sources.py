import asyncio
import uuid
import weakref
from collections import OrderedDict


def new_session_id() -> str:
    return uuid.uuid4().hex[:12]


class SourcesCache:
    def __init__(self, max_size: int = 256):
        self._max_size = max_size
        self._locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
            weakref.WeakKeyDictionary()
        )
        self._cache: OrderedDict[str, list[dict]] = OrderedDict()

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[loop] = lock
        return lock

    async def set(self, session_id: str, sources: list[dict]) -> None:
        async with self._get_lock():
            self._cache[session_id] = sources
            self._cache.move_to_end(session_id)
            while len(self._cache) > self._max_size:
                self._cache.popitem(last=False)

    async def get(self, session_id: str) -> list[dict] | None:
        async with self._get_lock():
            sources = self._cache.get(session_id)
            if sources is None:
                return None
            self._cache.move_to_end(session_id)
            return sources


def merge_sources(*source_lists: list[dict]) -> list[dict]:
    by_url: dict[str, dict] = {}
    merged: list[dict] = []
    for sources in source_lists:
        for item in sources or []:
            if not isinstance(item, dict):
                continue
            url = item.get("url")
            if not isinstance(url, str) or not url.strip():
                continue
            cleaned_url = url.strip()
            existing = by_url.get(cleaned_url)
            if existing is None:
                entry = dict(item)
                entry["url"] = cleaned_url
                by_url[cleaned_url] = entry
                merged.append(entry)
            else:
                if not existing.get("published_date") and item.get("published_date"):
                    existing["published_date"] = item["published_date"]
                    if "published_date_raw" in item:
                        existing["published_date_raw"] = item["published_date_raw"]
                for field in ("title", "description", "favicon"):
                    if not existing.get(field) and item.get(field):
                        existing[field] = item[field]
                if "score" not in existing and "score" in item:
                    existing["score"] = item["score"]
    return merged
