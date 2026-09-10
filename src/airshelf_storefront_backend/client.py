"""Thin async HTTP client for the public AirShelf Catalog API.

Read-only and unauthenticated. The contract this mirrors is served live at
``/api/catalog/openapi`` and defined in ``app/api/catalog/openapi/route.ts``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

import httpx

DEFAULT_BASE_URL = "https://dashboard.airshelf.ai"
DEFAULT_TIMEOUT = 30.0


class AirShelfClient:
    """Calls the AirShelf catalog endpoints. One instance per backend."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            transport=transport,
            headers={"User-Agent": "airshelf-storefront-backend"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def search(
        self,
        query: str,
        *,
        limit: int,
        category: str | None = None,
        manufacturer: str | None = None,
        specs: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Ranked catalog rows for ``query``. An empty list when nothing matches."""
        params: dict[str, str] = {"q": query, "limit": str(limit)}
        if category:
            params["category"] = category
        if manufacturer:
            params["manufacturer"] = manufacturer
        if specs:
            params["specs"] = json.dumps(specs)
        response = await self._client.get("/api/catalog/search", params=params)
        response.raise_for_status()
        results = response.json().get("results")
        return results if isinstance(results, list) else []

    async def get_product(self, slug: str) -> dict[str, Any] | None:
        """One golden record by ``<manufacturerSlug>-<modelSlug>``, or None when unknown."""
        response = await self._client.get(f"/api/catalog/{slug}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        body = response.json()
        return body if isinstance(body, dict) else None


DEFAULT_AGENT_API_BASE = "https://agents.airshelf.ai"
DEFAULT_WIDGET_API_BASE = "https://api.airshelf.ai"


class AirShelfUnavailable(RuntimeError):
    """Raised when an AirShelf per-merchant endpoint cannot serve a request."""


class AgentApiClient:
    """One merchant's own storefront: the per-merchant agent API plus its site knowledge base.

    Search and product-by-id live on ``agents.airshelf.ai`` (ACP item shape); policy text is
    the merchant's indexed site pages behind the widget service's public site search.
    """

    def __init__(
        self,
        base: str = DEFAULT_AGENT_API_BASE,
        widget_base: str = DEFAULT_WIDGET_API_BASE,
        timeout: float = DEFAULT_TIMEOUT,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base = base.rstrip("/")
        self.widget_base = widget_base.rstrip("/")
        self._http = httpx.AsyncClient(
            timeout=timeout,
            transport=transport,
            headers={"User-Agent": "airshelf-storefront-backend"},
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def search(
        self,
        slug: str,
        q: str,
        filters: Mapping[str, Any] | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"q": q, "limit": limit}
        for name in ("category", "brand", "min_price", "max_price", "in_stock"):
            value = (filters or {}).get(name)
            if value is not None:
                params[name] = str(value).lower() if isinstance(value, bool) else value
        payload = await self._get(
            f"{self.base}/v1/merchants/{quote(slug, safe='')}/search", params=params
        )
        if payload is None:
            return []
        return list(payload.get("products", []))

    async def product(self, slug: str, product_id: str) -> dict[str, Any] | None:
        return await self._get(
            f"{self.base}/v1/merchants/{quote(slug, safe='')}/products/"
            f"{quote(product_id, safe='')}"
        )

    async def site_search(self, merchant: str, q: str, limit: int) -> list[dict[str, Any]]:
        payload = await self._get(
            f"{self.widget_base}/api/widget/site-search",
            params={"merchant": merchant, "q": q, "limit": limit},
        )
        if payload is None:
            return []
        return list(payload.get("hits", []))

    async def _get(
        self, url: str, *, params: Mapping[str, Any] | None = None
    ) -> dict[str, Any] | None:
        try:
            response = await self._http.get(url, params=params)
        except httpx.HTTPError as error:
            raise AirShelfUnavailable(f"AirShelf request failed: {error}") from error
        if response.status_code == 404:
            return None
        if not response.is_success:
            raise AirShelfUnavailable(
                f"AirShelf returned HTTP {response.status_code} for {response.request.url}"
            )
        body = response.json()
        return body if isinstance(body, dict) else None
