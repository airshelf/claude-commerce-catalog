"""``MerchantStorefrontBackend``: one merchant's own storefront behind Anthropic's agent.

The cross-vendor ``AirShelfStorefrontBackend`` reads the shared catalog. This one reads a
single merchant's data: their product rows on the per-merchant agent API (the same ACP item
shape their feed serves) and their indexed site pages for policy questions. It is what the
``/d/<domain>/claimed`` Install section hands a merchant who deploys the blueprint for their
own store. Carts stay in memory; nothing settles here. ``checkout_handoff`` sends the shopper
to the merchant's product page with ``?airshelf_src=agent`` so the visit is attributed to
the agent.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

# One import guard for the package: backend.py raises the install hint when Anthropic's
# packages are missing, so the blueprint types are taken from there.
from .backend import (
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
    StorefrontBackend,
    UserPreferences,
)
from .client import AgentApiClient


class MerchantStorefrontBackend(StorefrontBackend):
    def __init__(self, merchant: str, client: AgentApiClient | None = None) -> None:
        """``merchant`` is the AirShelf slug (or CUID) of the store whose data this serves."""
        self.merchant = merchant
        self.client = client or AgentApiClient()
        self._carts: dict[str, dict[str, dict[str, Any]]] = {}
        self._products: dict[str, dict[str, dict[str, Any]]] = {}

    async def aclose(self) -> None:
        await self.client.aclose()

    # -- Catalog ------------------------------------------------------------------

    async def search_products(
        self, session: Any, query: str, filters: Any = None, limit: int = 10
    ) -> list[Product]:
        items = await self.client.search(
            self.merchant, query, _search_filter_values(filters), limit
        )
        self._remember_products(session, items)
        return [_product_from_item(item) for item in items]

    async def get_product_details(self, session: Any, product_id: str) -> ProductDetails | None:
        item = await self.client.product(self.merchant, product_id)
        if item is None:
            return None
        self._remember_products(session, [item])
        return ProductDetails(
            **_product_values(item),
            long_description=str(item.get("description") or ""),
            specs=_flatten_specs(item.get("specs")),
            variants=[],
        )

    async def search_policies(self, session: Any, query: str) -> list[Policy]:
        """The merchant's own pages: terms, returns, warranty, support hours."""
        del session
        hits = await self.client.site_search(self.merchant, query, 6)
        return [
            Policy(
                policy_id=str(hit["url"]),
                title=str(hit.get("title") or hit["url"]),
                category="site",
                content=str(hit.get("snippet") or ""),
            )
            for hit in hits
        ]

    async def get_disclosure(self, session: Any, product_id: str) -> Disclosure | None:
        """Identity rows, then one row per golden-record fact naming its receipt or its
        absence. The merchant's golden record cites a document and page, not a URL."""
        item = await self.client.product(self.merchant, product_id)
        if item is None:
            return None
        self._remember_products(session, [item])

        rows: list[DisclosureRow] = []
        for key, label in (
            ("brand", "Brand"),
            ("sku", "SKU"),
            ("gtin", "GTIN"),
            ("mpn", "MPN"),
            ("availability", "Availability"),
            ("return_policy", "Return policy"),
            ("seller_name", "Seller"),
        ):
            value = item.get(key)
            if value not in (None, ""):
                rows.append(DisclosureRow(label=label, value=str(value), note=None))
        if item.get("price_type") == "on_request":
            rows.append(
                DisclosureRow(
                    label="Price",
                    value="On request",
                    note="The merchant quotes this product; ask for a quote.",
                )
            )

        receipted = 0
        fields = (item.get("goldenRecord") or {}).get("fields") or {}
        for name, field in fields.items():
            if not isinstance(field, Mapping) or field.get("value") in (None, ""):
                continue
            sources = [s for s in field.get("sources") or [] if isinstance(s, Mapping)]
            if sources:
                receipted += 1
                note = "Receipt: " + "; ".join(_source_ref(s) for s in sources)
            else:
                note = "No receipt. Confirm with the merchant before stating it."
            rows.append(DisclosureRow(label=str(name), value=_as_text(field["value"]), note=note))

        footnotes = []
        if fields:
            footnotes.append(
                f"{receipted} of {len(fields)} facts carry a document receipt. "
                "Treat the rest as unconfirmed."
            )
        return Disclosure(
            title=str(item.get("title") or product_id),
            product_id=product_id,
            rows=rows,
            footnotes=footnotes,
        )

    async def get_fulfillment_options(
        self, session: Any, product_ids: list[str]
    ) -> list[FulfillmentOption]:
        """None: ACP items do not expose fulfillment options today."""
        del session, product_ids
        return []

    # -- Cart ---------------------------------------------------------------------

    async def get_cart(self, session: Any) -> Cart:
        return self._cart(session)

    async def add_to_cart(
        self,
        session: Any,
        product_id: str,
        quantity: int = 1,
        option_values: dict[str, str] | None = None,
    ) -> Cart:
        if quantity < 1:
            raise ValueError(f"quantity must be at least 1, got {quantity}")
        session_id = _session_id(session)
        item = self._products.get(session_id, {}).get(product_id)
        if item is None:
            item = await self.client.product(self.merchant, product_id)
            if item is None:
                raise KeyError(f"Product {product_id!r} is not in this merchant's catalog")
            self._remember_products(session, [item])
        lines = self._carts.setdefault(session_id, {})
        old_quantity = int(lines.get(product_id, {}).get("quantity", 0))
        lines[product_id] = {
            "product": item,
            "quantity": old_quantity + quantity,
            "option_values": dict(option_values or {}),
        }
        return self._cart(session)

    async def update_cart_item(self, session: Any, product_id: str, quantity: int) -> Cart:
        if quantity < 1:
            raise ValueError(f"quantity must be at least 1, got {quantity}")
        lines = self._carts.setdefault(_session_id(session), {})
        if product_id in lines:
            lines[product_id]["quantity"] = quantity
        return self._cart(session)

    async def remove_from_cart(self, session: Any, product_id: str) -> Cart:
        self._carts.setdefault(_session_id(session), {}).pop(product_id, None)
        return self._cart(session)

    async def checkout_handoff(self, session: Any, cart: Cart) -> list[CheckoutHandoff]:
        """One link: the merchant's own product page for the first line, tagged as an
        agent visit. The merchant runs checkout; AirShelf holds no payment mandate."""
        if not cart.items:
            return []
        first = cart.items[0]
        item = self._products.get(_session_id(session), {}).get(first.product_id)
        if item is None or not item.get("link"):
            return []
        seller = str(item.get("seller_name") or self.merchant)
        label = (
            "Request a quote"
            if item.get("price_type") == "on_request"
            else f"Continue on {seller}"
        )
        link = str(item["link"])
        separator = "&" if "?" in link else "?"
        return [
            CheckoutHandoff(url=f"{link}{separator}airshelf_src=agent", label=label, seller=seller)
        ]

    # -- Customer context ---------------------------------------------------------

    async def get_preferences(self, session: Any) -> UserPreferences:
        return UserPreferences(user_id=_session_id(session))

    async def get_orders(self, session: Any, limit: int = 5) -> list[Order]:
        del session, limit
        return []

    async def get_order(self, session: Any, order_id: str) -> Order | None:
        del session, order_id
        return None

    # -- Internals ----------------------------------------------------------------

    def _remember_products(self, session: Any, items: list[dict[str, Any]]) -> None:
        seen = self._products.setdefault(_session_id(session), {})
        for item in items:
            seen[str(item["id"])] = item

    def _cart(self, session: Any) -> Cart:
        lines = self._carts.get(_session_id(session), {})
        items = []
        currencies = []
        for product_id, line in lines.items():
            item = line["product"]
            price, currency = _price(item)
            currencies.append(currency)
            items.append(
                CartItem(
                    product_id=product_id,
                    title=str(item.get("title") or product_id),
                    price=price,
                    quantity=int(line["quantity"]),
                    image_url=item.get("image_link"),
                    option_values=line["option_values"],
                    variant_of=None,
                )
            )
        return Cart(items=items, currency=currencies[0] if currencies else "USD")


def _session_id(session: Any) -> str:
    return str(session.session_id)


def _as_text(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _source_ref(source: Mapping[str, Any]) -> str:
    ref = str(source.get("ref") or source.get("url") or source.get("id") or "source")
    page = source.get("page")
    return f"{ref} p.{page}" if page is not None else ref


_SEARCH_PARAMS = ("category", "brand", "min_price", "max_price", "in_stock")


def _search_filter_values(filters: Any) -> dict[str, Any]:
    """The per-merchant search takes category, brand, min_price, max_price, in_stock. The
    blueprint's ``SearchFilters`` carries the first three directly and a maker inside
    ``attributes``; a plain mapping may name any of the five."""
    if filters is None:
        return {}
    if isinstance(filters, Mapping):
        values: dict[str, Any] = dict(filters)
    elif hasattr(filters, "model_dump"):
        values = filters.model_dump()
    else:
        values = {name: getattr(filters, name, None) for name in _SEARCH_PARAMS}
    attributes = values.get("attributes") or {}
    if isinstance(attributes, Mapping) and values.get("brand") is None:
        values["brand"] = attributes.get("brand") or attributes.get("manufacturer")
    return {name: values[name] for name in _SEARCH_PARAMS if values.get(name) is not None}


def _price(item: Mapping[str, Any]) -> tuple[float, str]:
    """ACP items carry ``"999 AUD"``; on-request rows carry no usable amount."""
    parts = str(item.get("price") or "0 USD").split()
    try:
        amount = float(parts[0].replace(",", ""))
    except (IndexError, ValueError):
        amount = 0.0
    currency = parts[1] if len(parts) > 1 else "USD"
    if item.get("price_type") == "on_request":
        amount = 0.0
    return amount, currency


def _product_values(item: Mapping[str, Any]) -> dict[str, Any]:
    price, currency = _price(item)
    attributes = {
        name: str(item[name])
        for name in ("sku", "gtin", "mpn", "seller_name")
        if item.get(name) not in (None, "")
    }
    labels: list[str] = []
    if item.get("price_type") == "on_request":
        attributes["price_type"] = "on_request"
        attributes["pricing"] = "No public price. Sold by quote."
        labels.append("quote-only")
    product_id = str(item["id"])
    description = str(item.get("description") or "")
    return {
        "product_id": product_id,
        "title": str(item.get("title") or product_id),
        "brand": item.get("brand"),
        "price": price,
        "currency": currency,
        "image_url": item.get("image_link"),
        "category": item.get("product_category"),
        "labels": labels,
        "attributes": attributes,
        "in_stock": item.get("availability") != "out_of_stock",
        "short_description": description[:280],
        "options": {},
        "option_values": {},
        "variant_of": None,
    }


def _product_from_item(item: Mapping[str, Any]) -> Product:
    return Product(**_product_values(item))


def _flatten_specs(value: Any, prefix: str = "") -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    flattened: dict[str, str] = {}
    for key, item in value.items():
        name = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(item, Mapping):
            flattened.update(_flatten_specs(item, name))
        elif isinstance(item, list):
            flattened[name] = ", ".join(
                str(entry) if not isinstance(entry, (dict, list)) else json.dumps(entry)
                for entry in item
            )
        elif item is not None:
            flattened[name] = str(item)
    return flattened
