"""Client for the optional AI service (CLIP embeddings for smart search)."""
import logging

import httpx

from .config import settings

log = logging.getLogger("ai")


class AIClient:
    def __init__(self, url: str):
        self.url = url.rstrip("/")

    async def embed_image(self, path: str) -> list[float] | None:
        try:
            async with httpx.AsyncClient(timeout=60) as c:
                with open(path, "rb") as f:
                    r = await c.post(f"{self.url}/embed/image", files={"file": f})
                r.raise_for_status()
                return r.json()["vector"]
        except Exception as e:
            log.warning("embed_image failed: %s", e)
            return None

    async def embed_text(self, text: str) -> list[float] | None:
        try:
            async with httpx.AsyncClient(timeout=30) as c:
                r = await c.post(f"{self.url}/embed/text", json={"text": text})
                r.raise_for_status()
                return r.json()["vector"]
        except Exception as e:
            log.warning("embed_text failed: %s", e)
            return None


ai = AIClient(settings.ai_url) if settings.ai_url else None
