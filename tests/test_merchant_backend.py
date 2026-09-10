"""What the per-merchant backend promises, checked against ACP-shaped fixture responses.

Fixtures mirror ``agents.airshelf.ai/v1/merchants/<slug>/{search,products/<id>}`` (the feed's
ACP item shape) and ``api.airshelf.ai/api/widget/site-search``. No network.
"""

from __future__ import annotations

import httpx
import pytest
from shopping_agent.types import SearchFilters

from airshelf_storefront_backend import AgentApiClient, MerchantStorefrontBackend

PRODUCT = {
    "id": "printer-1",
    "title": "BX410T Barcode Printer",
    "description": "Industrial label printer " + "x" * 300,
    "brand": "Toshiba",
    "price": "999 AUD",
    "price_type": "on_request",
    "availability": "unknown",
    "image_link": "https://toshiba.example/printer.jpg",
    "link": "https://toshiba.example/products/bx410t",
    "product_category": "Barcode printers",
    "sku": "BX410T",
    "gtin": "12345678",
    "mpn": "BX410T-GS02",
    "return_policy": "https://toshiba.example/returns",
    "seller_name": "Toshiba",
    "specs": {"speed": "14 ips", "resolution": 300, "size": {"width": "278 mm"}},
    # Shaped like the live route: sources cite a document and page, never a URL.
    "goldenRecord": {
        "fields": {
            "print_speed_ips": {
                "value": 14,
                "sources": [{"id": "brochure", "ref": "industrial_range.pdf", "page": 15}],
            },
            "print_width_mm": {"value": 104, "sources": []},
            "wireless": {"value": None, "sources": []},
        }
    },
}

PRICED = {
    **PRODUCT,
    "id": "printer-2",
    "title": "BV410D Desktop Printer",
    "price": "1299 AUD",
    "price_type": "fixed",
    "link": "https://toshiba.example/products/bv410d?ref=feed",
}


@pytest.fixture
def merchant_backend(captured: list[httpx.Request]) -> MerchantStorefrontBackend:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        path = request.url.path
        if request.url.host == "agents.test" and path.endswith("/search"):
            return httpx.Response(200, json={"products": [PRODUCT, PRICED]})
        if path.endswith("/products/printer-1"):
            return httpx.Response(200, json=PRODUCT)
        if path.endswith("/products/printer-2"):
            return httpx.Response(200, json=PRICED)
        if path.endswith("/site-search"):
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "title": "Returns",
                            "url": "https://toshiba.example/returns",
                            "snippet": "Returns are assessed by the merchant.",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    client = AgentApiClient(
        base="https://agents.test",
        widget_base="https://widget.test",
        transport=httpx.MockTransport(handler),
    )
    return MerchantStorefrontBackend(merchant="toshiba", client=client)


async def test_search_maps_b2b_product_to_quote_only(merchant_backend, session, captured):
    products = await merchant_backend.search_products(
        session,
        "label printer",
        SearchFilters(category="Barcode printers", attributes={"brand": "Toshiba"}),
        4,
    )
    assert [p.product_id for p in products] == ["printer-1", "printer-2"]
    first = products[0]
    assert first.price == 0.0
    assert first.currency == "AUD"
    assert "quote-only" in first.labels
    assert first.attributes["price_type"] == "on_request"
    assert first.attributes["sku"] == "BX410T"
    assert len(first.short_description) == 280
    assert products[1].price == 1299.0
    assert products[1].labels == []
    assert captured[0].url.path == "/v1/merchants/toshiba/search"
    assert captured[0].url.params["category"] == "Barcode printers"
    assert captured[0].url.params["brand"] == "Toshiba"
    assert "in_stock" not in captured[0].url.params


async def test_plain_mapping_filters_reach_the_merchant_search(merchant_backend, session, captured):
    await merchant_backend.search_products(session, "printer", {"in_stock": True, "max_price": 2000}, 4)
    assert captured[0].url.params["in_stock"] == "true"
    assert captured[0].url.params["max_price"] == "2000"


async def test_product_details_flattens_specs(merchant_backend, session):
    details = await merchant_backend.get_product_details(session, "printer-1")
    assert details is not None
    assert details.specs == {"speed": "14 ips", "resolution": "300", "size.width": "278 mm"}
    assert details.long_description == PRODUCT["description"]
    assert details.variants == []


async def test_unknown_product_is_none(merchant_backend, session):
    assert await merchant_backend.get_product_details(session, "nope") is None


async def test_policies_come_from_the_merchant_site(merchant_backend, session, captured):
    policies = await merchant_backend.search_policies(session, "returns")
    assert len(policies) == 1
    assert policies[0].policy_id == "https://toshiba.example/returns"
    assert policies[0].title == "Returns"
    assert policies[0].category == "site"
    assert policies[0].content == "Returns are assessed by the merchant."
    assert captured[0].url.host == "widget.test"
    assert captured[0].url.params["merchant"] == "toshiba"


async def test_disclosure_marks_each_golden_fact_with_or_without_a_receipt(
    merchant_backend, session
):
    disclosure = await merchant_backend.get_disclosure(session, "printer-1")
    assert disclosure is not None
    by_label = {row.label: row for row in disclosure.rows}
    assert by_label["Price"].value == "On request"
    assert by_label["SKU"].value == "BX410T"
    assert by_label["print_speed_ips"].note == "Receipt: industrial_range.pdf p.15"
    assert by_label["print_width_mm"].note.startswith("No receipt")
    assert "wireless" not in by_label  # a null value is not a fact to disclose
    assert disclosure.footnotes == [
        "1 of 3 facts carry a document receipt. Treat the rest as unconfirmed."
    ]


async def test_cart_round_trip_and_quantity_invariant(merchant_backend, session):
    cart = await merchant_backend.add_to_cart(session, "printer-2", 2)
    assert cart.items[0].product_id == "printer-2"
    assert cart.items[0].quantity == 2
    assert cart.items[0].price == 1299.0
    assert cart.currency == "AUD"
    cart = await merchant_backend.update_cart_item(session, "printer-2", 5)
    assert cart.items[0].quantity == 5
    with pytest.raises(ValueError):
        await merchant_backend.add_to_cart(session, "printer-2", 0)
    with pytest.raises(ValueError):
        await merchant_backend.update_cart_item(session, "printer-2", -1)
    cart = await merchant_backend.remove_from_cart(session, "printer-2")
    assert cart.items == []


async def test_cart_fetches_a_product_the_session_has_not_seen(merchant_backend, session):
    cart = await merchant_backend.add_to_cart(session, "printer-1")
    assert cart.items[0].title == "BX410T Barcode Printer"
    with pytest.raises(KeyError):
        await merchant_backend.add_to_cart(session, "not-a-product")


async def test_handoff_goes_to_the_merchant_page_tagged_as_an_agent_visit(
    merchant_backend, session
):
    cart = await merchant_backend.add_to_cart(session, "printer-1")
    handoffs = await merchant_backend.checkout_handoff(session, cart)
    assert len(handoffs) == 1
    assert handoffs[0].label == "Request a quote"
    assert handoffs[0].seller == "Toshiba"
    assert handoffs[0].url == "https://toshiba.example/products/bx410t?airshelf_src=agent"

    cart = await merchant_backend.add_to_cart(session, "printer-2")
    handoffs = await merchant_backend.checkout_handoff(session, cart)
    assert handoffs[0].label == "Request a quote"  # first line wins
    await merchant_backend.remove_from_cart(session, "printer-1")
    cart = await merchant_backend.get_cart(session)
    handoffs = await merchant_backend.checkout_handoff(session, cart)
    assert handoffs[0].label == "Continue on Toshiba"
    assert handoffs[0].url.endswith("?ref=feed&airshelf_src=agent")


async def test_what_the_merchant_api_does_not_hold_returns_empty(merchant_backend, session):
    assert await merchant_backend.get_orders(session) == []
    assert await merchant_backend.get_order(session, "o-1") is None
    assert await merchant_backend.get_fulfillment_options(session, ["printer-1"]) == []
    assert (await merchant_backend.get_preferences(session)).user_id == session.session_id
