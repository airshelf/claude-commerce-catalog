"""Replace the commerce-agents retail demo's 87 fictional products with real ones.

    airshelf-demo-swap ~/code/commerce-agents
    airshelf-demo-swap ~/code/commerce-agents --restore

Anthropic's retail example ships an invented catalog, so every demo of a Claude
shopping agent runs on products that do not exist. This rewrites the fixtures in
``examples/retail/data`` in place, keeping their format, so ``python scripts/run_demo.py
retail`` boots their own storefront on the AirShelf catalog.

The originals are copied to ``<name>.airshelf-backup`` before anything is written, and
``--restore`` puts them back. Run their ``python scripts/check.py`` afterwards: it
validates the fixtures we rewrote, including that every order still references a product
the catalog holds.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from shopping_agent.types import ShoppingSessionContext

from .backend import QUOTE_ONLY_LABEL, AirShelfStorefrontBackend

# Queries chosen to fill a storefront: consumer goods first, then the B2B hardware that
# is most of the catalog. Category names come from lib/specs/vocabulary.json.
DEFAULT_SEARCHES: tuple[tuple[str, str], ...] = (
    ("mechanical keyboard", "mechanical-keyboards"),
    ("label printer", "barcode-printer"),
    ("laser printer", "laser-printer"),
    ("multifunction printer", "mfp"),
)

CATALOG = "catalog.json"
ORDERS = "orders.json"
INVENTORY = "merchant_inventory.json"
MESSAGES = "merchant_messages.json"
BACKUP_SUFFIX = ".airshelf-backup"

# Every other fixture that names a product id, where its rows live, and which key holds
# the id. Rewriting the catalog alone would leave order
# history and the merchant portal pointing at products that are gone, which is exactly
# what Anthropic's own scripts/check.py refuses.
ID_REFERENCES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (ORDERS, ("orders", "items"), "product_id"),
    (INVENTORY, ("inventory",), "product_id"),
    (MESSAGES, ("issues",), "listing_id"),
)

FIXTURE_KEYS = (
    "product_id", "title", "brand", "price", "currency", "image_url", "category",
    "labels", "attributes", "in_stock", "short_description",
)

# Detail fetches run concurrently but politely; this is a one-off command against a
# public API, not a crawl.
DETAIL_CONCURRENCY = 8


def _data_dir(repo_root: Path) -> Path:
    data = repo_root / "examples" / "retail" / "data"
    if not (data / CATALOG).is_file():
        raise SystemExit(
            f"{repo_root} does not look like a commerce-agents checkout: "
            f"expected {data / CATALOG}"
        )
    return data


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _back_up(path: Path) -> None:
    """Copy once. A second swap must not overwrite the pristine original."""
    backup = path.with_name(path.name + BACKUP_SUFFIX)
    if not backup.exists():
        shutil.copy2(path, backup)


async def collect(
    backend: AirShelfStorefrontBackend,
    searches: tuple[tuple[str, str], ...],
    per_search: int,
) -> list[dict[str, Any]]:
    """Real catalog rows as retail-fixture dicts, deduplicated, priced ones only.

    A record with no public price is skipped rather than shown at $0.00: it is sold by
    quote, and the demo storefront has nowhere to say so.
    """
    from shopping_agent.types import SearchFilters

    session = ShoppingSessionContext(session_id="demo-swap", user_id="demo-swap")
    seen: set[str] = set()
    products: list[dict[str, Any]] = []
    for query, category in searches:
        found = await backend.search_products(
            session, query, SearchFilters(category=category), limit=per_search
        )
        for product in found:
            if product.product_id in seen or QUOTE_ONLY_LABEL in product.labels:
                continue
            seen.add(product.product_id)
            row = product.model_dump()
            products.append({key: row[key] for key in FIXTURE_KEYS if key in row})

    await _add_specs(backend, session, products)
    return products


async def _add_specs(
    backend: AirShelfStorefrontBackend,
    session: ShoppingSessionContext,
    products: list[dict[str, Any]],
) -> None:
    """Fill each fixture row's ``specs`` from the golden record, in place.

    Search returns a summary; the detail call is what carries the receipts. Its specs
    already mark every value with no claim receipt as ``(unverified)``, and showing that
    in the demo storefront is the point of swapping the catalog at all.
    """
    limit = asyncio.Semaphore(DETAIL_CONCURRENCY)

    async def one(row: dict[str, Any]) -> None:
        async with limit:
            details = await backend.get_product_details(session, row["product_id"])
        if details is None:
            return
        if details.specs:
            row["specs"] = details.specs
        if details.long_description:
            row["long_description"] = details.long_description

    await asyncio.gather(*(one(row) for row in products))


def remap(old_ids: list[str], new_ids: list[str]) -> dict[str, str]:
    """Every retired id onto a real one, cycling when there are fewer real products."""
    if not new_ids:
        raise SystemExit("no products to swap in; the catalog search returned nothing")
    return dict(zip(sorted(old_ids), itertools.cycle(new_ids)))


def _rows(payload: Any, path: tuple[str, ...]) -> list[dict[str, Any]]:
    """Every dict at the end of ``path``, descending through lists."""
    nodes: list[Any] = [payload]
    for key in path:
        nodes = [
            row
            for node in nodes
            if isinstance(value := node.get(key), list)
            for row in value
            if isinstance(row, dict)
        ]
    return nodes


def _repoint(
    rows: list[dict[str, Any]],
    key: str,
    mapping: dict[str, str],
    products: dict[str, dict[str, Any]] | None = None,
) -> int:
    """Point each row's id at a real product. An order line also carries the retired
    product's title and price, so those follow the id or the order history would show
    an ACME name and an invented price against a real product."""
    changed = 0
    for row in rows:
        old = row.get(key)
        if old not in mapping:
            continue
        row[key] = mapping[old]
        if products is not None:
            product = products[row[key]]
            for field in ("title", "price"):
                if field in row and field in product:
                    row[field] = product[field]
        changed += 1
    return changed


def _match_stock(payload: dict[str, Any], products: list[dict[str, Any]]) -> None:
    """Make the merchant overlay agree with the catalog on what is in stock, one row per
    product. Their retail API compares the two at boot and refuses to start on the first
    mismatch. The catalog holds the real answer, so the overlay follows it."""
    rows = {row["product_id"]: row for row in payload["inventory"]}
    for product in products:
        row = rows.get(product["product_id"], {"product_id": product["product_id"]})
        sellable = row.get("stock", 1) > 0 and row.get("status", "active") == "active"
        if sellable == product["in_stock"]:
            continue
        row.pop("status", None)
        row["stock"] = payload.get("default_stock", 40) if product["in_stock"] else 0
        row.setdefault("threshold", payload.get("default_threshold", 8))
        rows[product["product_id"]] = row
    payload["inventory"] = list(rows.values())


def catalog_ids(catalog: dict[str, Any]) -> list[str]:
    """Top-level ids and the variant ids nested under them. Orders reference both, so a
    swap that collects only the top level leaves variant references dangling."""
    ids: list[str] = []
    for product in catalog["products"]:
        ids.append(product["product_id"])
        ids.extend(v["product_id"] for v in product.get("variants", []))
    return ids


def apply_swap(data_dir: Path, products: list[dict[str, Any]], store_name: str) -> dict[str, int]:
    """Write the fixtures. Returns what changed, for the caller to print."""
    catalog_path = data_dir / CATALOG
    old_ids = catalog_ids(_read(catalog_path))
    by_id = {p["product_id"]: p for p in products}
    mapping = remap(old_ids, list(by_id))

    _back_up(catalog_path)
    _write(catalog_path, {"store_name": store_name, "products": products})

    changed = {"products": len(products), "retired": len(old_ids)}
    for name, path, key in ID_REFERENCES:
        target = data_dir / name
        if not target.is_file():
            continue
        _back_up(target)
        payload = _read(target)
        changed[name] = _repoint(
            _rows(payload, path), key, mapping, by_id if name == ORDERS else None
        )
        if name == INVENTORY:
            _match_stock(payload, products)
        if name == ORDERS:
            for order in payload["orders"]:
                order["total"] = round(sum(i["quantity"] * i["price"] for i in order["items"]), 2)
        _write(target, payload)
    return changed


def restore(data_dir: Path) -> list[str]:
    restored = []
    for name in (CATALOG, *(ref[0] for ref in ID_REFERENCES)):
        backup = data_dir / (name + BACKUP_SUFFIX)
        if backup.exists():
            shutil.move(str(backup), str(data_dir / name))
            restored.append(name)
    return restored


async def _run(args: argparse.Namespace) -> int:
    data_dir = _data_dir(Path(args.repo).expanduser().resolve())

    if args.restore:
        restored = restore(data_dir)
        print("restored: " + (", ".join(restored) if restored else "nothing to restore"))
        return 0

    backend = AirShelfStorefrontBackend(base_url=args.base_url)
    try:
        searches = tuple((q, "") for q in args.query) if args.query else DEFAULT_SEARCHES
        products = await collect(backend, searches, args.per_search)
    finally:
        await backend.aclose()

    if not products:
        print("the catalog returned no priced products; nothing was written", file=sys.stderr)
        return 1

    result = apply_swap(data_dir, products, args.store_name)
    print(
        f"swapped {result['retired']} fictional ids for {result['products']} real products\n"
        + "".join(
            f"  repointed {result[name]} references in {name}\n"
            for name, *_ in ID_REFERENCES
            if name in result
        )
        + f"  originals saved as *{BACKUP_SUFFIX}\n\n"
        + "next:\n"
        + f"  cd {Path(args.repo).expanduser()} && python scripts/check.py\n"
        + "  python scripts/run_demo.py retail\n\n"
        + share_line(result["retired"], result["products"])
    )
    return 0


def share_line(retired: int, real: int) -> str:
    """One copyable sentence for the person who just got real data into the demo. It
    states what happened and where the code lives, and nothing else."""
    from . import REPO_URL

    return (
        f"Swapped {retired} fictional ids for {real} real products in Anthropic's "
        f"commerce-agents demo. No account needed: {REPO_URL}\n"
        f"If this saved you an afternoon, a star helps the next person find it."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="airshelf-demo-swap",
        description="Put real products in the commerce-agents retail demo.",
    )
    parser.add_argument("repo", help="path to a commerce-agents checkout")
    parser.add_argument("--restore", action="store_true", help="put the originals back")
    parser.add_argument("--query", action="append", default=[], help="search instead of the defaults")
    parser.add_argument("--per-search", type=int, default=25, help="products per search")
    parser.add_argument("--store-name", default="AirShelf Catalog")
    parser.add_argument("--base-url", default=None, help="override the catalog API host")
    args = parser.parse_args(argv)
    if args.base_url is None:
        from .client import DEFAULT_BASE_URL

        args.base_url = DEFAULT_BASE_URL
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
