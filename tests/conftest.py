"""Fixtures shaped like real /api/catalog responses. No network."""

from __future__ import annotations

import json

import httpx
import pytest

from airshelf_storefront_backend import AirShelfClient, AirShelfStorefrontBackend

# A priced row with one receipted spec and one that has no claim receipt.
PRICED_ROW = {
    "slug": "zebra-zd621",
    "canonical_name": "Zebra ZD621",
    "category": "barcode-printer",
    "manufacturer": "Zebra",
    "manufacturerSlug": "zebra",
    "modelName": "Zebra ZD621",
    "modelSlug": "zd621",
    "price": 649.0,
    "currency": "USD",
    "retailer": "BarcodesInc",
    "productPageUrl": "https://www.barcodesinc.com/zebra/zd621.htm",
    "image": "https://cdn.example/zd621.jpg",
    "inStock": True,
    "qualityScore": 88,
    "cited_field_count": 2,
    "specs": {"resolution_dpi": 300, "print_width_mm": 104},
    "unverified_specs": ["print_width_mm"],
    "identity_receipt_confirmed": True,
}

# No public price: B2B, sold by quote.
QUOTE_ONLY_ROW = {
    "slug": "toshiba-e-studio331ac",
    "canonical_name": "Toshiba e-STUDIO331AC",
    "category": "mfp",
    "manufacturer": "Toshiba",
    "manufacturerSlug": "toshiba",
    "modelName": "Toshiba e-STUDIO331AC",
    "modelSlug": "e-studio331ac",
    "price": None,
    "currency": None,
    "retailer": None,
    "productPageUrl": "https://www.toshiba-business.com.au/e-studio331ac",
    "image": None,
    "inStock": None,
    "qualityScore": 80,
    "specs": {"ppm": 33, "colour": True},
    "unverified_specs": [],
    "identity_receipt_confirmed": False,
    "identity_receipt_note": "Identity is not confirmed by a claim receipt.",
}

# Shaped like app/api/catalog/[slug]/route.ts: price, currency, retailer and stock live
# ONLY under latestPrice, receipts are {type, ref, quote} entries, and the commercial
# caveat is commercial_data.warning. Fixture keys the route never emits hide bugs.
PRICED_DETAIL = {
    "slug": "zebra-zd621",
    "canonical_name": "Zebra ZD621",
    "category": "barcode-printer",
    "manufacturer": "Zebra",
    "manufacturerSlug": "zebra",
    "modelName": "Zebra ZD621",
    "modelSlug": "zd621",
    "productPageUrl": "https://www.zebra.com/zd621.html",
    "lifecycle_status": "current",
    "image": "https://cdn.example/zd621.jpg",
    "pdfFilenames": [],
    "qualityScore": 88,
    "specs": {"resolution_dpi": 300, "print_width_mm": 104},
    "goldenRecord": {
        "fields": {
            "print_resolution_dpi": {
                "value": 300,
                "trust": "vendor-stated",
                "sources": [{"type": "product_page",
                             "ref": "https://www.zebra.com/zd621-spec-sheet.pdf",
                             "quote": "300 dpi"}],
            },
            "print_width_mm": {
                "value": 104,
                "trust": "catalog-uncited",
                "confirm": "Catalog entry carries no source; confirm in the bid response",
            },
            "wireless": {"value": None, "trust": "vendor-stated"},
        }
    },
    "sources": {"product_page": "https://www.zebra.com/zd621.html"},
    "spec_absence_note": "No wireless capability is recorded for this model.",
    "unverified_specs": ["print_width_mm"],
    "identity_receipt_confirmed": True,
    "commercial_data": {
        "status": "current", "actionable": True, "max_age_hours": 24,
        "last_observed": None,
        "warning": "Price and stock are observations, not reservations.",
    },
    "latestPrice": {
        "price": 649.0, "currency": "USD", "retailer": "BarcodesInc",
        "inStock": True, "capturedAt": "2026-09-01T00:00:00.000Z",
    },
    "related_products": [],
    "updatedAt": "2026-09-01T00:00:00.000Z",
}

# A priced row whose observation named no currency (the Product-substrate fallback in
# the [slug] route hardcodes latestPrice.currency: null).
NO_CURRENCY_DETAIL = {
    **PRICED_DETAIL,
    "slug": "toshiba-e-studio2528a",
    "canonical_name": "Toshiba e-STUDIO2528A",
    "manufacturer": "Toshiba",
    "manufacturerSlug": "toshiba",
    "productPageUrl": "https://www.toshiba-business.com.au/e-studio2528a",
    "unverified_specs": [],
    "latestPrice": {"price": 2999.0, "currency": None, "retailer": None,
                    "inStock": True, "capturedAt": "2026-09-01T00:00:00.000Z"},
}

# Same machine, priced in AUD, to prove a cart refuses to mix currencies.
AUD_DETAIL = {
    **NO_CURRENCY_DETAIL,
    "slug": "toshiba-e-studio3025ac",
    "canonical_name": "Toshiba e-STUDIO3025AC",
    "productPageUrl": "https://www.toshiba-business.com.au/e-studio3025ac",
    "latestPrice": {"price": 4999.0, "currency": "AUD", "retailer": "Toshiba AU",
                    "inStock": True, "capturedAt": "2026-09-01T00:00:00.000Z"},
}

# A second Toshiba machine in AUD with its own page, for the one-handoff-per-brand rule.
AUD_DETAIL_2 = {
    **AUD_DETAIL,
    "slug": "toshiba-e-studio4525ac",
    "canonical_name": "Toshiba e-STUDIO4525AC",
    "productPageUrl": "https://www.toshiba-business.com.au/e-studio4525ac",
}


def _handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/api/catalog/search":
        query = request.url.params.get("q", "")
        rows = [PRICED_ROW, QUOTE_ONLY_ROW] if "printer" in query else []
        return httpx.Response(200, json={"query": query, "count": len(rows), "results": rows})
    if path == "/api/catalog/zebra-zd621":
        return httpx.Response(200, json=PRICED_DETAIL)
    if path == "/api/catalog/toshiba-e-studio2528a":
        return httpx.Response(200, json=NO_CURRENCY_DETAIL)
    if path == "/api/catalog/toshiba-e-studio3025ac":
        return httpx.Response(200, json=AUD_DETAIL)
    if path == "/api/catalog/toshiba-e-studio4525ac":
        return httpx.Response(200, json=AUD_DETAIL_2)
    if path == "/api/catalog/toshiba-e-studio331ac":
        return httpx.Response(200, json={**QUOTE_ONLY_ROW, "latestPrice": None, "goldenRecord": None})
    return httpx.Response(404, json={"error": "not_found", "slug": path.rsplit("/", 1)[-1]})


@pytest.fixture
def captured() -> list[httpx.Request]:
    return []


@pytest.fixture
def backend(captured: list[httpx.Request]) -> AirShelfStorefrontBackend:
    def record(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return _handler(request)

    return AirShelfStorefrontBackend(
        client=AirShelfClient("https://dashboard.airshelf.ai", transport=httpx.MockTransport(record))
    )


@pytest.fixture
def session():
    from shopping_agent.types import ShoppingSessionContext

    return ShoppingSessionContext(session_id="s-1", user_id="u-1")


def specs_param(request: httpx.Request) -> dict:
    raw = request.url.params.get("specs")
    return json.loads(raw) if raw else {}
