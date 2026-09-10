#!/usr/bin/env python
"""Live check against production AirShelf. Run this before publishing.

    python smoke.py "600 dpi industrial label printer"            # cross-vendor catalog
    python smoke.py --merchant toshiba "industrial label printer"  # one merchant's storefront

Needs network access to dashboard.airshelf.ai (cross-vendor) or agents.airshelf.ai +
api.airshelf.ai (per-merchant). Exits 1 on the first broken promise, naming what failed,
so it can be wired to CI later.
"""

from __future__ import annotations

import argparse
import asyncio

from shopping_agent.types import ShoppingSessionContext

from airshelf_storefront_backend import AirShelfStorefrontBackend, MerchantStorefrontBackend

FAILURES: list[str] = []


def check(condition: bool, label: str) -> None:
    print(f"  {'ok  ' if condition else 'FAIL'}  {label}")
    if not condition:
        FAILURES.append(label)


async def cross_vendor(query: str) -> int:
    backend = AirShelfStorefrontBackend()
    session = ShoppingSessionContext(session_id="smoke", user_id="smoke")
    try:
        print(f"search: {query!r}")
        products = await backend.search_products(session, query, limit=5)
        check(bool(products), "search returns at least one product")
        if not products:
            return 1
        for product in products:
            print(f"    {product.product_id}  {product.currency} {product.price}  {product.labels}")

        first = products[0]
        check(bool(first.product_id and first.title), "the top result has an id and a title")

        print(f"\ndetails: {first.product_id}")
        details = await backend.get_product_details(session, first.product_id)
        check(details is not None, "the top search result resolves through get_product_details")
        if details is None:
            return 1
        check(details.variants == [], "no result is a family, so nothing can overflow the fence")
        print(f"    {len(details.specs)} specs, "
              f"{sum('(unverified)' in v for v in details.specs.values())} unverified")

        print(f"\ndisclosure: {first.product_id}")
        disclosure = await backend.get_disclosure(session, first.product_id)
        check(disclosure is not None, "the product carries a receipts box")
        if disclosure is not None:
            check(bool(disclosure.sources), "the receipts box names at least one source URL")
            print(f"    {len(disclosure.rows)} facts, {len(disclosure.sources)} sources")
            print(f"    {disclosure.footnotes[-1]}")
    finally:
        await backend.aclose()
    return 0


async def per_merchant(merchant: str, query: str) -> int:
    backend = MerchantStorefrontBackend(merchant=merchant)
    session = ShoppingSessionContext(session_id="smoke", user_id="smoke")
    try:
        print(f"merchant {merchant!r} search: {query!r}")
        products = await backend.search_products(session, query, limit=5)
        check(bool(products), "search returns at least one product")
        if not products:
            return 1
        for product in products:
            print(f"    {product.product_id}  {product.title}  {product.currency} {product.price}  {product.labels}")
        first = products[0]

        print(f"\ndetails: {first.product_id}")
        details = await backend.get_product_details(session, first.product_id)
        check(details is not None, "the top search result resolves through get_product_details")
        if details is None:
            return 1
        check(bool(details.specs), "the product carries specs")
        print(f"    {len(details.specs)} specs")

        print("\npolicies: 'warranty'")
        policies = await backend.search_policies(session, "warranty")
        check(bool(policies), "the merchant's site answers a policy question")
        for policy in policies[:2]:
            print(f"    {policy.title}  {policy.policy_id}")

        print(f"\ndisclosure: {first.product_id}")
        disclosure = await backend.get_disclosure(session, first.product_id)
        check(disclosure is not None, "the product carries a disclosure")
        if disclosure is not None:
            receipted = sum(1 for r in disclosure.rows if (r.note or "").startswith("Receipt:"))
            check(receipted > 0, "at least one fact names a document receipt")
            print(f"    {len(disclosure.rows)} rows, {receipted} with a receipt")
            if disclosure.footnotes:
                print(f"    {disclosure.footnotes[-1]}")

        print("\ncart + handoff")
        cart = await backend.add_to_cart(session, first.product_id, 1)
        check(cart.item_count == 1, "the product enters the session cart")
        handoffs = await backend.checkout_handoff(session, cart)
        check(len(handoffs) == 1, "checkout hands off to exactly one merchant page")
        if handoffs:
            check("airshelf_src=agent" in handoffs[0].url, "the handoff URL is tagged as an agent visit")
            print(f"    {handoffs[0].label}: {handoffs[0].url}")
    finally:
        await backend.aclose()
    return 0


async def main(args: argparse.Namespace) -> int:
    if args.merchant:
        await per_merchant(args.merchant, args.query)
    else:
        await cross_vendor(args.query)
    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): " + "; ".join(FAILURES))
        return 1
    print("All smoke checks passed.")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("query", nargs="?", default="600 dpi industrial label printer")
    parser.add_argument("--merchant", help="AirShelf merchant slug; checks MerchantStorefrontBackend instead")
    raise SystemExit(asyncio.run(main(parser.parse_args())))
