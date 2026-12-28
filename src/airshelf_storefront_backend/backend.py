"""``AirShelfStorefrontBackend``: Anthropic's ``StorefrontBackend`` over the AirShelf catalog.

AirShelf is a cross-vendor catalog of verified product records. Every fact carries the
page it came from, so this backend fills Anthropic's optional ``get_disclosure`` hook with
a receipts box and marks any spec that has no claim-level receipt. What AirShelf does not
hold, this backend returns empty rather than inventing: orders, policy text, and shipping
options. Carts are held in memory for the session because AirShelf sells nothing itself;
``checkout_handoff`` sends the shopper to each seller's own product page.
"""

from __future__ import annotations

import json
from typing import Any

try:
    from shopping_agent.backend import NotOffered, StorefrontBackend, Unavailable
    from shopping_agent.types import (
        Cart,
        CartItem,
        CheckoutHandoff,
        Disclosure,
        DisclosureRow,
        FulfillmentOption,
        Order,
        Policy,
        Product,
        ProductDetails,
        SearchFilters,
        ShoppingSessionContext,
        UserPreferences,
    )
except ModuleNotFoundError as exc:  # pragma: no cover - import guard
    raise ModuleNotFoundError(
        "airshelf-storefront-backend needs Anthropic's commerce-agents packages, which are "
        "deliberately not published to PyPI. Clone https://github.com/anthropics/commerce-agents "
        "and run ./scripts/install.sh in the same virtualenv, then install this package."
    ) from exc

from .client import DEFAULT_BASE_URL, AirShelfClient

# A fact is verified when its golden-record entry carries a claim-level receipt.
# The other two values AirShelf emits, catalog-sourced and catalog-uncited, mean the
# claim has not been confirmed against a retrievable page.
VERIFIED_TRUST = frozenset({"vendor-stated", "catalog-verified"})

QUOTE_ONLY_LABEL = "quote-only"
UNVERIFIED_LABEL = "unverified-specs"
IDENTITY_UNCONFIRMED_LABEL = "identity-unconfirmed"
CURRENCY_UNSTATED_LABEL = "currency-unstated"

# ISO 4217's code for "no currency": a priced row whose source named none is served
# under it rather than under a guessed USD, and the cart refuses it.
NO_CURRENCY = "XXX"


def _spec_value(text: str) -> Any:
    """Their filter values are always strings, and the catalog drops a string sent for a
    number or a yes/no spec without an error. "600" becomes 600, "true" becomes True."""
    try:
        value = json.loads(text)
    except ValueError:
        return text
    return value if isinstance(value, (int, float)) else text


def _as_text(value: Any) -> str:
    """Their ``attributes`` and ``specs`` are ``dict[str, str]``; ours hold mixed JSON."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(_as_text(item) for item in value)
    return str(value)


def _golden_fields(record: dict[str, Any] | None) -> dict[str, Any]:
    fields = (record or {}).get("fields")
    return fields if isinstance(fields, dict) else {}


def _field_sources(field: dict[str, Any]) -> list[str]:
    """Every retrievable URL a projected golden-record field carries."""
    urls: list[str] = []
    for key in ("source_url", "url", "ref"):
        value = field.get(key)
        if isinstance(value, str) and value:
            urls.append(value)
    for key in ("source", "sources"):
        value = field.get(key)
        entries = value if isinstance(value, list) else [value]
        for entry in entries:
            if isinstance(entry, str) and entry:
                urls.append(entry)
            elif isinstance(entry, dict):
                # Catalog writers store claim receipts as {type, ref, quote}.
                url = entry.get("ref") or entry.get("url") or entry.get("source_url")
                if isinstance(url, str) and url:
                    urls.append(url)
    return urls


class AirShelfStorefrontBackend(StorefrontBackend):
    """Point a shopping agent at the AirShelf catalog.

    ``product_id`` is an AirShelf slug, ``<manufacturerSlug>-<modelSlug>``. Records are one
    machine to one row, so nothing here is a family and no result carries variants. That
    keeps every fenced result well inside ``max_fenced_chars``.
    """

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        client: AirShelfClient | None = None,
    ) -> None:
        """Searches every brand in the catalog; ``SearchFilters.attributes["brand"]`` narrows a
        query to one maker. A merchant's OWN storefront is a different substrate: use
        ``MerchantStorefrontBackend(merchant=<slug>)`` for that."""
        self._client = client or AirShelfClient(base_url)
        self._carts: dict[str, dict[str, CartItem]] = {}
        self._currencies: dict[str, str] = {}
        # product_id -> (manufacturer, its product page, retailer whose price was observed)
        self._pages: dict[str, tuple[str | None, str | None, str | None]] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- Catalog ------------------------------------------------------------------

    async def search_products(
        self,
        session: ShoppingSessionContext,
        query: str,
        filters: SearchFilters | None = None,
        limit: int = 8,
    ) -> list[Product]:
        """Ranked catalog rows. ``filters.attributes`` become AirShelf spec constraints, so
        "600 dpi" is filtered by the catalog rather than by the model. Price bounds and sort
        are applied here because the catalog endpoint does not take them. ``min_rating`` is
        ignored: AirShelf carries no ratings and every product returns ``rating`` unset."""
        del session
        filters = filters or SearchFilters()
        bounded = filters.min_price is not None or filters.max_price is not None
        # The blueprint's SearchFilters has no brand field; a maker arrives as an attribute.
        # The catalog's primary filter is `manufacturer`, so lift it out of the spec
        # constraints rather than let the model do the filtering.
        specs = {k: _spec_value(v) for k, v in (filters.attributes or {}).items()}
        manufacturer = specs.pop("brand", None) or specs.pop("manufacturer", None)
        fetch = limit * 3 if bounded else limit  # price bounds are applied here, so over-fetch
        maker = str(manufacturer) if manufacturer else None
        rows = await self._client.search(
            query, limit=fetch, category=filters.category, specs=specs or None, manufacturer=maker
        )
        if not rows and (filters.category or specs):
            # The model names categories and specs in its own words ("Printers & Scanners",
            # "dpi"); the catalog only knows its slugs and vocabulary. Seen live on 2026-09-06:
            # the agent told a shopper the catalog held no label printers while it held
            # thousands. A filtered miss is retried unfiltered, keeping only the maker scope,
            # so a guessed filter can hide a row but never the whole catalog.
            rows = await self._client.search(query, limit=fetch, manufacturer=maker)
        products = [self._to_product(row) for row in rows]
        products = [p for p in products if self._within_price(p, filters)]
        products = self._sorted(products, filters.sort)
        return products[:limit]

    async def get_product_details(
        self, session: ShoppingSessionContext, product_id: str
    ) -> ProductDetails | None:
        """The full golden record, or None when the slug is unknown. ``specs`` names any
        value that has no claim-level receipt inline, so the model can see which facts it
        may assert and which it must confirm."""
        del session
        record = await self._client.get_product(product_id)
        if record is None:
            return None
        product = self._to_product(record)
        # The route names the facets whose source field has no claim receipt. Facet and
        # field names differ (mfp `color` reads from `colour_modes`), so the mapping
        # stays server-side in lib/specs/vocabulary.json rather than being re-derived.
        unverified = set(record.get("unverified_specs") or [])
        specs: dict[str, str] = {}
        for name, value in (record.get("specs") or {}).items():
            text = _as_text(value)
            specs[name] = f"{text} (unverified)" if name in unverified else text
        return ProductDetails(
            **product.model_dump(),
            long_description=record.get("spec_absence_note"),
            specs=specs,
        )

    # -- Cart ---------------------------------------------------------------------

    async def get_cart(self, session: ShoppingSessionContext) -> Cart:
        items = list(self._carts.get(session.session_id, {}).values())
        currency = self._currencies.get(session.session_id, "USD")
        return Cart(items=items, currency=currency)

    async def add_to_cart(
        self, session: ShoppingSessionContext, product_id: str, quantity: int
    ) -> Cart:
        """AirShelf sells nothing itself, so the cart is a session-local list the shopper
        carries to each seller's own checkout. A record with no public price cannot go in
        it; those are quoted through the seller instead."""
        if quantity < 1:
            raise ValueError(f"quantity must be at least 1, got {quantity}")
        record = await self._client.get_product(product_id)
        if record is None:
            raise Unavailable(product_id)
        product = self._to_product(record)
        if QUOTE_ONLY_LABEL in product.labels:
            raise NotOffered(
                f"{product_id} has no public price and is sold by quote, not by cart."
            )
        if product.currency == NO_CURRENCY:
            raise NotOffered(f"{product_id} has a price but its source named no currency.")
        if not product.in_stock:
            raise Unavailable(product_id)
        held = self._currencies.get(session.session_id)
        if held and held != product.currency:
            raise NotOffered(
                f"{product_id} is priced in {product.currency}; this cart holds {held}."
            )
        self._currencies[session.session_id] = product.currency
        cart = self._carts.setdefault(session.session_id, {})
        existing = cart.get(product_id)
        cart[product_id] = CartItem(
            product_id=product_id,
            title=product.title,
            price=product.price,
            quantity=(existing.quantity if existing else 0) + quantity,
            image_url=product.image_url,
        )
        latest = record.get("latestPrice") or {}
        self._pages[product_id] = (
            product.brand, record.get("productPageUrl"), latest.get("retailer")
        )
        return await self.get_cart(session)

    async def update_cart_item(
        self, session: ShoppingSessionContext, product_id: str, quantity: int
    ) -> Cart:
        if quantity < 1:
            raise ValueError(f"quantity must be at least 1, got {quantity}")
        cart = self._carts.get(session.session_id, {})
        if product_id in cart:
            cart[product_id] = cart[product_id].model_copy(update={"quantity": quantity})
        return await self.get_cart(session)

    async def remove_from_cart(
        self, session: ShoppingSessionContext, product_id: str
    ) -> Cart:
        cart = self._carts.get(session.session_id, {})
        cart.pop(product_id, None)
        if not cart:
            self._currencies.pop(session.session_id, None)
        return await self.get_cart(session)

    async def checkout_handoff(
        self, session: ShoppingSessionContext, cart: Cart
    ) -> list[CheckoutHandoff]:
        """One entry per manufacturer, pointing at the first of its product pages in the
        cart. The label names the retailer whose price was observed, because that is the
        price the shopper saw, but the public catalog does not expose that retailer's own
        page, so the link is the manufacturer's. AirShelf holds no payment mandate and
        settles nothing."""
        del session
        handoffs: list[CheckoutHandoff] = []
        seen: set[str] = set()
        for item in cart.items:
            brand, url, retailer = self._pages.get(item.product_id, (None, None, None))
            if not url or not brand or brand in seen:
                continue
            seen.add(brand)
            label = f"View at {brand}"
            if retailer and retailer != brand:
                label += f" (price observed at {retailer})"
            handoffs.append(CheckoutHandoff(url=url, label=label, seller=brand))
        return handoffs

    # -- Customer context ---------------------------------------------------------

    async def get_preferences(self, session: ShoppingSessionContext) -> UserPreferences:
        """AirShelf holds no shopper profile, so every session is a guest."""
        return UserPreferences(user_id=session.user_id)

    # -- Orders and policies ------------------------------------------------------

    async def get_orders(self, session: ShoppingSessionContext, limit: int = 5) -> list[Order]:
        """Empty: AirShelf records no orders. Sellers own their own order history."""
        del session, limit
        return []

    async def get_order(
        self, session: ShoppingSessionContext, order_id: str
    ) -> Order | None:
        del session, order_id
        return None

    async def search_policies(
        self, session: ShoppingSessionContext, query: str
    ) -> list[Policy]:
        """Empty: AirShelf holds product facts, not each seller's returns or warranty text."""
        del session, query
        return []

    async def get_fulfillment_options(
        self, session: ShoppingSessionContext, product_ids: list[str]
    ) -> list[FulfillmentOption]:
        """Empty: delivery and pickup belong to the seller, and AirShelf does not hold them."""
        del session, product_ids
        return []

    # -- Disclosures --------------------------------------------------------------

    async def get_disclosure(
        self, session: ShoppingSessionContext, product_id: str
    ) -> Disclosure | None:
        """The receipts box: every golden-record fact with where it came from and whether
        it is confirmed. This is the reason to put AirShelf behind a shopping agent, so it
        needs ``ShoppingAgentConfig.enable_disclosures`` turned on."""
        del session
        record = await self._client.get_product(product_id)
        if record is None:
            return None
        fields = _golden_fields(record.get("goldenRecord"))
        rows: list[DisclosureRow] = []
        sources: list[str] = []
        verified = 0
        for name, field in fields.items():
            if not isinstance(field, dict) or field.get("value") is None:
                continue
            trust = field.get("trust")
            verified += trust in VERIFIED_TRUST
            note = field.get("confirm") or (f"{trust}." if trust else None)
            rows.append(
                DisclosureRow(label=name, value=_as_text(field["value"]), note=note)
            )
            sources.extend(_field_sources(field))
        if not rows:
            return None
        page_url = record.get("productPageUrl")
        if isinstance(page_url, str) and page_url:
            sources.append(page_url)
        footnotes = [
            text
            for text in (
                record.get("spec_absence_note"),
                record.get("identity_receipt_note"),
                # "observations, not reservations", and the >24h staleness caveat.
                (record.get("commercial_data") or {}).get("warning"),
            )
            if isinstance(text, str) and text
        ]
        footnotes.append(
            f"{verified} of {len(rows)} facts carry a claim-level receipt. "
            "Treat the rest as unconfirmed."
        )
        return Disclosure(
            title=f"Sources for {record.get('canonical_name') or product_id}",
            product_id=product_id,
            rows=rows,
            sources=list(dict.fromkeys(sources)),
            footnotes=footnotes,
        )

    # -- Projection ---------------------------------------------------------------

    def _to_product(self, row: dict[str, Any]) -> Product:
        """One AirShelf row as a Claude ``Product``. Never a family: AirShelf stores one
        machine as one row, so ``options`` and ``variants`` stay empty."""
        latest = row.get("latestPrice") or {}
        price = row.get("price", latest.get("price"))
        in_stock = row.get("inStock", latest.get("inStock"))
        currency = row.get("currency") or latest.get("currency")

        attributes = {
            name: _as_text(value)
            for name, value in (row.get("specs") or {}).items()
            if value is not None
        }
        labels: list[str] = []
        if price is None:
            labels.append(QUOTE_ONLY_LABEL)
            attributes["pricing"] = "No public price. Sold by quote."
        elif not currency:
            labels.append(CURRENCY_UNSTATED_LABEL)
            attributes["currency_note"] = "The source did not state a currency."
            currency = NO_CURRENCY
        unverified = row.get("unverified_specs")
        if isinstance(unverified, list) and unverified:
            labels.append(UNVERIFIED_LABEL)
            attributes["unverified_specs"] = ", ".join(_as_text(name) for name in unverified)
        if row.get("identity_receipt_confirmed") is False:
            labels.append(IDENTITY_UNCONFIRMED_LABEL)

        return Product(
            product_id=row.get("slug", ""),
            title=row.get("canonical_name") or row.get("modelName") or row.get("slug", ""),
            brand=row.get("manufacturer"),
            price=float(price) if price is not None else 0.0,
            currency=currency or "USD",
            image_url=row.get("image"),
            category=row.get("category"),
            labels=labels,
            attributes=attributes,
            in_stock=bool(in_stock) if in_stock is not None else True,
            short_description=row.get("spec_absence_note"),
        )

    @staticmethod
    def _within_price(product: Product, filters: SearchFilters) -> bool:
        if QUOTE_ONLY_LABEL in product.labels:
            return filters.min_price is None and filters.max_price is None
        if filters.min_price is not None and product.price < filters.min_price:
            return False
        if filters.max_price is not None and product.price > filters.max_price:
            return False
        return True

    @staticmethod
    def _sorted(products: list[Product], sort: str) -> list[Product]:
        if sort == "price_asc":
            return sorted(products, key=lambda p: p.price)
        if sort == "price_desc":
            return sorted(products, key=lambda p: p.price, reverse=True)
        return products  # relevance is the catalog's own ranking; rating is not carried
