"""What the adapter promises Anthropic's agent, checked against fixture responses."""

from __future__ import annotations

import pytest
from shopping_agent.backend import NotOffered, Unavailable
from shopping_agent.types import SearchFilters

from airshelf_storefront_backend import AirShelfClient, AirShelfStorefrontBackend
from airshelf_storefront_backend.backend import (
    CURRENCY_UNSTATED_LABEL,
    IDENTITY_UNCONFIRMED_LABEL,
    NO_CURRENCY,
    QUOTE_ONLY_LABEL,
    UNVERIFIED_LABEL,
)
from tests.conftest import specs_param


async def test_search_maps_specs_and_identity(backend, session):
    products = await backend.search_products(session, "label printer")
    zebra, toshiba = products
    assert zebra.product_id == "zebra-zd621"
    assert zebra.title == "Zebra ZD621"  # canonical_name, cited verbatim
    assert zebra.price == 649.0
    assert zebra.attributes["resolution_dpi"] == "300"
    assert zebra.attributes["unverified_specs"] == "print_width_mm"
    assert UNVERIFIED_LABEL in zebra.labels
    assert IDENTITY_UNCONFIRMED_LABEL in toshiba.labels
    assert toshiba.attributes["colour"] == "yes"  # bools read as words, not "True"


async def test_quote_only_row_is_labelled_not_priced_at_zero_silently(backend, session):
    products = await backend.search_products(session, "label printer")
    toshiba = products[1]
    assert QUOTE_ONLY_LABEL in toshiba.labels
    assert toshiba.attributes["pricing"] == "No public price. Sold by quote."


async def test_quote_only_cannot_be_added_to_cart(backend, session):
    with pytest.raises(NotOffered):
        await backend.add_to_cart(session, "toshiba-e-studio331ac", 1)


async def test_search_passes_attribute_filters_to_the_catalog(backend, session, captured):
    await backend.search_products(
        session,
        "label printer",
        SearchFilters(attributes={"resolution_dpi": "600", "color": "true", "form_factor": "desktop"}),
    )
    assert specs_param(captured[-1]) == {
        "resolution_dpi": 600, "color": True, "form_factor": "desktop",
    }, "the catalog ignores a number or a yes/no sent as a string"


async def test_price_bounds_exclude_quote_only_rows(backend, session):
    products = await backend.search_products(
        session, "label printer", SearchFilters(max_price=700)
    )
    assert [p.product_id for p in products] == ["zebra-zd621"]


async def test_sort_by_price_descending(backend, session):
    products = await backend.search_products(
        session, "label printer", SearchFilters(sort="price_desc")
    )
    assert products[0].product_id == "zebra-zd621"


async def test_details_flag_specs_without_a_receipt(backend, session):
    """The route's unverified_specs decides, not a name match: resolution_dpi is
    backed by a field called print_resolution_dpi and must NOT read as unverified."""
    details = await backend.get_product_details(session, "zebra-zd621")
    assert details.specs["resolution_dpi"] == "300"
    assert details.specs["print_width_mm"] == "104 (unverified)"
    assert details.price == 649.0  # read from latestPrice, the only place it lives
    assert details.variants == []  # one machine, one row: never a family


async def test_unknown_slug_is_none_not_an_error(backend, session):
    assert await backend.get_product_details(session, "nope-nope") is None
    assert await backend.get_disclosure(session, "nope-nope") is None


async def test_disclosure_carries_receipts_and_counts_the_confirmed(backend, session):
    disclosure = await backend.get_disclosure(session, "zebra-zd621")
    rows = {row.label: row for row in disclosure.rows}
    assert rows["print_resolution_dpi"].value == "300"
    assert rows["print_resolution_dpi"].note == "vendor-stated."
    assert "wireless" not in rows  # null value: not a fact, not a row
    assert "confirm in the bid response" in rows["print_width_mm"].note
    # Receipts are stored as {type, ref, quote}; ref is the URL.
    assert "https://www.zebra.com/zd621-spec-sheet.pdf" in disclosure.sources
    assert "https://www.zebra.com/zd621.html" in disclosure.sources
    # The null-valued `wireless` field is not a row, so it must not be counted either.
    assert "1 of 2 facts carry a claim-level receipt." in disclosure.footnotes[-1]
    assert "No wireless capability is recorded" in disclosure.footnotes[0]
    assert "observations, not reservations" in " ".join(disclosure.footnotes)


async def test_cart_round_trip_and_per_seller_handoff(backend, session):
    cart = await backend.add_to_cart(session, "zebra-zd621", 2)
    assert cart.item_count == 2
    assert cart.subtotal == 1298.0

    cart = await backend.update_cart_item(session, "zebra-zd621", 1)
    assert cart.item_count == 1

    assert cart.currency == "USD"
    handoffs = await backend.checkout_handoff(session, cart)
    # The public catalog exposes the manufacturer page, not the retailer's, so the
    # handoff says so rather than claiming to be where the price was read.
    assert [(h.seller, h.label, h.url) for h in handoffs] == [
        ("Zebra", "View at Zebra (price observed at BarcodesInc)",
         "https://www.zebra.com/zd621.html")
    ]

    cart = await backend.remove_from_cart(session, "zebra-zd621")
    assert cart.items == []


async def test_carts_do_not_leak_between_sessions(backend, session):
    from shopping_agent.types import ShoppingSessionContext

    await backend.add_to_cart(session, "zebra-zd621", 1)
    other = ShoppingSessionContext(session_id="s-2", user_id="u-2")
    assert (await backend.get_cart(other)).items == []


async def test_missing_product_is_unavailable(backend, session):
    with pytest.raises(Unavailable):
        await backend.add_to_cart(session, "nope-nope", 1)


async def test_what_airshelf_does_not_hold_returns_empty(backend, session):
    assert await backend.get_orders(session) == []
    assert await backend.get_order(session, "o-1") is None
    assert await backend.search_policies(session, "returns") == []
    assert await backend.get_fulfillment_options(session, ["zebra-zd621"]) == []
    assert (await backend.get_preferences(session)).user_id == "u-1"


async def test_priced_row_with_no_currency_is_not_served_as_usd(backend, session):
    details = await backend.get_product_details(session, "toshiba-e-studio2528a")
    assert details.price == 2999.0
    assert details.currency == NO_CURRENCY
    assert CURRENCY_UNSTATED_LABEL in details.labels
    with pytest.raises(NotOffered):
        await backend.add_to_cart(session, "toshiba-e-studio2528a", 1)


async def test_cart_takes_its_currency_from_its_items_and_refuses_a_mix(backend, session):
    cart = await backend.add_to_cart(session, "toshiba-e-studio3025ac", 1)
    assert cart.currency == "AUD"
    with pytest.raises(NotOffered):
        await backend.add_to_cart(session, "zebra-zd621", 1)
    cart = await backend.remove_from_cart(session, "toshiba-e-studio3025ac")
    assert cart.items == []
    # An emptied cart may take a new currency.
    assert (await backend.add_to_cart(session, "zebra-zd621", 1)).currency == "USD"


async def test_price_bound_of_zero_still_widens_the_fetch(backend, session, captured):
    await backend.search_products(session, "label printer", SearchFilters(min_price=0.0), limit=4)
    assert captured[-1].url.params.get("limit") == "12"


async def test_brand_attribute_reaches_the_catalog_manufacturer_filter(backend, session, captured):
    """The blueprint's SearchFilters has no brand field, so a maker arrives inside
    `attributes`. It must become the catalog's primary `manufacturer` filter, not a spec
    constraint the catalog cannot match, or a brand-narrowed query searches every vendor."""
    await backend.search_products(
        session, "printer", SearchFilters(attributes={"brand": "toshiba", "resolution_dpi": "600"})
    )
    params = captured[-1].url.params
    assert params.get("manufacturer") == "toshiba"
    assert specs_param(captured[-1]) == {"resolution_dpi": 600}
    assert "merchant" not in params


async def test_cart_refuses_non_positive_quantities(backend, session):
    with pytest.raises(ValueError):
        await backend.add_to_cart(session, "zebra-zd621", 0)
    await backend.add_to_cart(session, "zebra-zd621", 1)
    with pytest.raises(ValueError):
        await backend.update_cart_item(session, "zebra-zd621", -2)
    assert (await backend.get_cart(session)).item_count == 1


async def test_one_handoff_per_manufacturer(backend, session):
    """Two Toshiba products with different pages produce ONE Toshiba handoff."""
    await backend.add_to_cart(session, "toshiba-e-studio3025ac", 1)
    cart = await backend.add_to_cart(session, "toshiba-e-studio4525ac", 1)
    assert cart.item_count == 2
    handoffs = await backend.checkout_handoff(session, cart)
    assert [(h.seller, h.url) for h in handoffs] == [
        ("Toshiba", "https://www.toshiba-business.com.au/e-studio3025ac")
    ]


async def test_a_guessed_category_cannot_hide_the_catalog(session, captured):
    """The model wrote category="Printers & Scanners" and the catalog answered nothing, so
    the agent told the shopper there were no label printers (live, 2026-09-06). A filtered
    miss is retried without the guessed filters; the maker scope survives."""
    import httpx
    from tests.conftest import PRICED_ROW

    def handler(request):
        captured.append(request)
        params = request.url.params
        rows = [] if ("category" in params or "specs" in params) else [PRICED_ROW]
        return httpx.Response(200, json={"query": params.get("q"), "count": len(rows), "results": rows})

    backend = AirShelfStorefrontBackend(
        client=AirShelfClient("https://dashboard.airshelf.ai", transport=httpx.MockTransport(handler))
    )
    products = await backend.search_products(
        session, "industrial label printer",
        SearchFilters(category="Printers & Scanners", attributes={"dpi": "600", "brand": "zebra"}),
    )
    assert [p.product_id for p in products] == ["zebra-zd621"]
    assert len(captured) == 2
    assert "category" in captured[0].url.params and "specs" in captured[0].url.params
    assert "category" not in captured[1].url.params and "specs" not in captured[1].url.params
    assert captured[1].url.params["manufacturer"] == "zebra"
