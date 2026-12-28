"""The demo swap rewrites Anthropic's retail fixtures. Checked with their own loader."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from airshelf_storefront_backend.demo_swap import (
    BACKUP_SUFFIX,
    apply_swap,
    collect,
    remap,
    restore,
)

FICTIONAL = {
    "store_name": "ACME Retail",
    "products": [
        {"product_id": "AR-1001", "title": "ACME Drip Coffee Maker", "price": 79.0,
         "in_stock": True, "category": "home-kitchen"},
        {"product_id": "AR-2102", "title": "ACME Wall Shelf", "price": 24.0,
         "in_stock": True, "category": "home-kitchen",
         "options": {"size": ["queen", "king"]},
         "variants": [
             {"product_id": "AR-2102-QUEEN", "title": "queen", "price": 24.0,
              "in_stock": True, "option_values": {"size": "queen"}, "variant_of": "AR-2102"},
             {"product_id": "AR-2102-KING", "title": "king", "price": 26.0,
              "in_stock": True, "option_values": {"size": "king"}, "variant_of": "AR-2102"},
         ]},
    ],
}
ORDERS = {"orders": [{"order_id": "O-1", "status": "delivered", "total": 103.0,
                      "placed_at": "2026-08-01T00:00:00Z",
                      "items": [{"product_id": "AR-1001", "title": "x", "quantity": 1, "price": 79.0},
                                {"product_id": "AR-2102-KING", "title": "y", "quantity": 1, "price": 26.0}]}]}
INVENTORY = {"default_stock": 40, "default_threshold": 8,
             "inventory": [{"product_id": "AR-2102-QUEEN", "stock": 3, "threshold": 12}]}
MESSAGES = {"dates_anchored_to": "2026-08-01",
            "issues": [{"issue_id": "I-1", "listing_id": "AR-1001", "kind": "content"},
                       {"issue_id": "I-2", "listing_id": None, "kind": "other"}]}


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    data = tmp_path / "examples" / "retail" / "data"
    data.mkdir(parents=True)
    (data / "catalog.json").write_text(json.dumps(FICTIONAL))
    (data / "orders.json").write_text(json.dumps(ORDERS))
    (data / "merchant_inventory.json").write_text(json.dumps(INVENTORY))
    (data / "merchant_messages.json").write_text(json.dumps(MESSAGES))
    return data


async def test_collect_skips_quote_only_rows(backend):
    products = await collect(backend, (("label printer", ""),), 10)
    assert [p["product_id"] for p in products] == ["zebra-zd621"]
    assert products[0]["title"] == "Zebra ZD621"
    assert products[0]["price"] == 649.0


async def test_collect_deduplicates_across_searches(backend):
    products = await collect(backend, (("label printer", ""), ("printer", "")), 10)
    assert len(products) == 1


def test_swap_repoints_orders_and_inventory(data_dir):
    real = [{"product_id": "zebra-zd621", "title": "Zebra ZD621", "price": 649.0,
             "in_stock": True, "category": "barcode-printer"}]
    result = apply_swap(data_dir, real, "AirShelf Catalog")

    catalog = json.loads((data_dir / "catalog.json").read_text())
    assert catalog["store_name"] == "AirShelf Catalog"
    assert [p["product_id"] for p in catalog["products"]] == ["zebra-zd621"]

    catalog_ids = {p["product_id"] for p in catalog["products"]}
    orders = json.loads((data_dir / "orders.json").read_text())
    items = [i for o in orders["orders"] for i in o["items"]]
    assert {i["product_id"] for i in items} <= catalog_ids, \
        "an order must never point at a product the catalog lost"
    # The line's title and price follow the id, or order history shows an ACME name
    # and an invented price against a real product.
    assert {(i["title"], i["price"]) for i in items} == {("Zebra ZD621", 649.0)}
    assert [o["total"] for o in orders["orders"]] == [1298.0], "the total must follow its lines"

    inventory = json.loads((data_dir / "merchant_inventory.json").read_text())
    assert {r["product_id"] for r in inventory["inventory"]} <= catalog_ids
    assert result == {
        "products": 1, "retired": 4,
        "orders.json": 2, "merchant_inventory.json": 1, "merchant_messages.json": 1,
    }


def test_cycling_does_not_leave_duplicate_inventory_rows(data_dir):
    """Two retired ids can land on one real product; the portal indexes by id."""
    inventory = json.loads((data_dir / "merchant_inventory.json").read_text())
    inventory["inventory"].append({"product_id": "AR-1001", "stock": 9, "threshold": 4})
    (data_dir / "merchant_inventory.json").write_text(json.dumps(inventory))

    apply_swap(data_dir, [{"product_id": "only-one", "title": "t", "price": 1.0,
                           "in_stock": True, "category": "c"}], "AirShelf")
    rows = json.loads((data_dir / "merchant_inventory.json").read_text())["inventory"]
    assert len(rows) == len({r["product_id"] for r in rows})


def test_overlay_stock_follows_the_catalog(data_dir):
    """Their retail API refuses to boot when the two disagree. A product with no overlay
    row counts as in stock, so an out-of-stock one needs a row."""
    inventory = {"default_stock": 40, "inventory": [
        {"product_id": "AR-1001", "stock": 27, "threshold": 8},
        {"product_id": "AR-2102", "stock": 0, "threshold": 8},
        {"product_id": "AR-2102-KING", "stock": 64, "threshold": 8, "status": "paused"},
    ]}
    (data_dir / "merchant_inventory.json").write_text(json.dumps(inventory))
    stocked = {"a": False, "b": True, "c": True, "d": True, "e": False}
    apply_swap(data_dir, [{"product_id": pid, "title": pid, "price": 1.0, "in_stock": stock,
                           "category": "c"} for pid, stock in stocked.items()], "AirShelf")

    rows = {r["product_id"]: r for r in
            json.loads((data_dir / "merchant_inventory.json").read_text())["inventory"]}
    sellable = {pid: rows.get(pid, {}).get("stock", 40) > 0
                and rows.get(pid, {}).get("status", "active") == "active" for pid in stocked}
    assert sellable == stocked
    assert all("stock" in row and "threshold" in row for row in rows.values()), \
        "their check.py refuses a row without both"


def test_originals_are_restored_exactly(data_dir):
    before = {name: (data_dir / name).read_text()
              for name in ("catalog.json", "orders.json", "merchant_inventory.json")}
    real = [{"product_id": "zebra-zd621", "title": "t", "price": 1.0,
             "in_stock": True, "category": "c"}]
    apply_swap(data_dir, real, "AirShelf")
    assert json.loads((data_dir / "catalog.json").read_text())["store_name"] == "AirShelf"

    assert sorted(restore(data_dir)) == [
        "catalog.json", "merchant_inventory.json", "merchant_messages.json", "orders.json",
    ]
    for name, text in before.items():
        assert json.loads((data_dir / name).read_text()) == json.loads(text)
    assert not list(data_dir.glob(f"*{BACKUP_SUFFIX}"))


def test_a_second_swap_keeps_the_pristine_backup(data_dir):
    real = [{"product_id": "a-1", "title": "t", "price": 1.0, "in_stock": True, "category": "c"}]
    apply_swap(data_dir, real, "AirShelf")
    apply_swap(data_dir, real, "AirShelf")
    backup = json.loads((data_dir / f"catalog.json{BACKUP_SUFFIX}").read_text())
    assert backup["store_name"] == "ACME Retail"


def test_remap_refuses_an_empty_catalog():
    with pytest.raises(SystemExit):
        remap(["AR-1001"], [])


def test_variant_ids_are_repointed_too(data_dir):
    """Orders reference variant ids, not just the family. Anthropic's check.py refuses a
    catalog whose orders point at a product it no longer holds."""
    real = [{"product_id": "zebra-zd621", "title": "t", "price": 1.0,
             "in_stock": True, "category": "c"}]
    apply_swap(data_dir, real, "AirShelf")
    orders = json.loads((data_dir / "orders.json").read_text())
    referenced = {i["product_id"] for o in orders["orders"] for i in o["items"]}
    assert referenced == {"zebra-zd621"}
    inventory = json.loads((data_dir / "merchant_inventory.json").read_text())
    assert {r["product_id"] for r in inventory["inventory"]} == {"zebra-zd621"}


def test_merchant_messages_listing_ids_are_repointed(data_dir):
    """merchant_messages.json keys its rows on listing_id, not product_id."""
    real = [{"product_id": "zebra-zd621", "title": "t", "price": 1.0,
             "in_stock": True, "category": "c"}]
    apply_swap(data_dir, real, "AirShelf")
    issues = json.loads((data_dir / "merchant_messages.json").read_text())["issues"]
    assert issues[0]["listing_id"] == "zebra-zd621"
    assert issues[1]["listing_id"] is None, "a null listing_id stays null"


def test_catalog_ids_include_nested_variants():
    from airshelf_storefront_backend.demo_swap import catalog_ids

    assert catalog_ids(FICTIONAL) == ["AR-1001", "AR-2102", "AR-2102-QUEEN", "AR-2102-KING"]


async def test_specs_reach_the_fixture_with_their_unverified_marks(backend):
    """The demo storefront should show which facts are unconfirmed. That is the point."""
    products = await collect(backend, (("label printer", ""),), 5)
    assert products[0]["specs"]["print_width_mm"] == "104 (unverified)"
    assert products[0]["specs"]["resolution_dpi"] == "300"
    assert "No wireless capability" in products[0]["long_description"]


async def test_cli_builds_the_backend_it_ships_with(monkeypatch, tmp_path):
    """The CLI constructed the backend with a keyword the class no longer took, and every
    test passed because none of them ran _run. This one does, with the constructor faked."""
    from airshelf_storefront_backend import demo_swap

    built = {}

    class Fake:
        def __init__(self, **kwargs):
            built.update(kwargs)

        async def aclose(self):
            pass

    async def no_products(backend, searches, per_search):
        return []

    monkeypatch.setattr(demo_swap, "AirShelfStorefrontBackend", Fake)
    monkeypatch.setattr(demo_swap, "collect", no_products)
    data = tmp_path / "examples" / "retail" / "data"
    data.mkdir(parents=True)
    (data / "catalog.json").write_text("{}")  # _data_dir refuses a dir without it
    args = demo_swap.main.__globals__["argparse"].Namespace(
        repo=str(tmp_path), restore=False, base_url="https://x.test", query=None,
        per_search=3, store_name="AirShelf",
    )
    assert await demo_swap._run(args) == 1  # no priced products: nothing written, exit 1
    assert built == {"base_url": "https://x.test"}
