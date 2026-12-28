# airshelf-storefront-backend

**Real products for [Anthropic's Claude commerce agents](https://github.com/anthropics/commerce-agents).** The cross-vendor catalog marks every spec that has no source, and it needs no account and no API key.

```bash
git clone https://github.com/anthropics/commerce-agents ~/commerce-agents
cd ~/commerce-agents
python3 -m venv .venv && source .venv/bin/activate
./scripts/install.sh
pip install "airshelf-storefront-backend @ git+https://github.com/airshelf/claude-commerce-catalog.git"

airshelf-demo-swap .
python scripts/run_demo.py retail
```

The last two commands put real products in Anthropic's retail demo and start it on
http://localhost:3000. You need Python 3.11 or newer, and Node.js. You can browse the demo without a
key, and its chat needs an `ANTHROPIC_API_KEY`.

Neither Anthropic's packages nor this one is on PyPI, so install both from GitHub as above, into
the same virtualenv.

Anthropic's blueprint ships the agent and leaves the catalog to you. `StorefrontBackend` is the
interface, and their retail example fills it with 87 fictional products. This package puts a real
catalog behind it, across vendors.

## Use

Two backends, one interface. Pick by whose storefront the agent is.

```python
from airshelf_storefront_backend import AirShelfStorefrontBackend, MerchantStorefrontBackend

backend = AirShelfStorefrontBackend()                        # the cross-vendor catalog, every brand
backend = MerchantStorefrontBackend(merchant="toshiba")      # one merchant's own storefront
```

`AirShelfStorefrontBackend` reads the shared catalog: `SearchFilters.attributes` become spec
constraints the catalog applies itself (a `brand` attribute becomes the catalog's manufacturer
filter). When nothing matches, it searches again without the category and the specs.
`get_disclosure` returns the receipts box. Policies, orders and delivery return empty, because
the catalog is product truth, not a store.

`MerchantStorefrontBackend` reads one AirShelf merchant's own data: their product rows on the
per-merchant agent API and their indexed site pages, so `search_policies` answers "can I return
it" from the merchant's terms page and `checkout_handoff` sends the shopper to the merchant's
product page tagged `?airshelf_src=agent`. No public price means `quote-only` and a
"Request a quote" handoff.

Pass it as the `backend` of Anthropic's `ShoppingAgent`. [`run_agent.py`](run_agent.py) is a working
example. Turn on `ShoppingAgentConfig.enable_disclosures` to get the receipts box, which is the point
of using this backend at all. Anthropic's retail storefront has no component that draws the box, so
your own page has to.

Check it against production before you trust it. `smoke.py` and `run_agent.py` are in this repo, so
clone it and run them in the same virtualenv:

```bash
git clone https://github.com/airshelf/claude-commerce-catalog ~/claude-commerce-catalog
cd ~/claude-commerce-catalog
python smoke.py "600 dpi industrial label printer"
python smoke.py --merchant toshiba "industrial label printer"
```

The first checks the cross-vendor catalog, the second one merchant's storefront.

## Run their agent over it

`smoke.py` calls the backend the way a test does. `run_agent.py` calls it the way Anthropic's
agent does, with the MODEL choosing the filters, and prints every tool call and the answer:

```bash
export COMMERCE_AGENTS_DIR=~/commerce-agents
python run_agent.py \
  "600 dpi industrial label printer for a warehouse" "compare the top two on print width"
python run_agent.py --merchant toshiba "which label printer does 5000 labels a day" "warranty?"
```

`COMMERCE_AGENTS_DIR` is your clone of their repo. The script needs an `ANTHROPIC_API_KEY`, or
`--base-url` pointing at another endpoint that speaks the Messages API.

## Put real products in their demo

One command replaces the 87 fictional products in Anthropic's retail example:

```bash
airshelf-demo-swap ~/commerce-agents
cd ~/commerce-agents
python scripts/check.py
python scripts/run_demo.py retail
```

`check.py` is Anthropic's own check of the demo data.

On 2026-12-28 this put in 49 real products, 25 keyboards and 24 label printers. The number moves
with the catalog. Products with no public price are skipped rather than shown at `$0.00`.

Each product page marks the specs that carry no source receipt. The priced products carry few
specs so far:

```json
{
  "product_id": "jadens-11prt115",
  "specs": { "product_class": "label-printer (unverified)" }
}
```

It rewrites `catalog.json` and repoints the product ids in `orders.json`,
`merchant_inventory.json` and `merchant_messages.json`, including the variant ids nested
under a family, so order history and the merchant portal keep working. Order totals are
recalculated. Whether a product is in stock follows the real catalog, but the unit counts in the
merchant portal are still made up. Originals are copied to `*.airshelf-backup` first, and `--restore` puts
them back exactly.

## What the agent gets back from the cross-vendor catalog

| Their field | What AirShelf puts in it |
|---|---|
| `Product.product_id` | The AirShelf slug, `<manufacturer>-<model>` |
| `Product.title` | `canonical_name`, the exact string to cite. Do not paraphrase it |
| `Product.attributes` | Normalized specs, plus `unverified_specs` naming the ones with no receipt |
| `Product.labels` | `quote-only`, `unverified-specs`, `identity-unconfirmed`, `currency-unstated` |
| `ProductDetails.specs` | Each value marked `(unverified)` unless a claim receipt backs it |
| `Disclosure` | One row per fact with its trust level or a note to confirm it, plus the source URLs |

Records are one machine to one row, so nothing is a family and no result carries variants. That
keeps every fenced result well inside `max_fenced_chars`, where a large variant matrix would not
fit.

## What it deliberately does not do

The cross-vendor catalog holds product truth, not a store. These return empty instead of inventing an answer (the per-merchant backend answers `search_policies` from the merchant's own pages; the rest stay empty there too):

| Method | Why |
|---|---|
| `get_orders`, `get_order` | AirShelf records no orders |
| `search_policies` | Returns and warranty text belong to each seller |
| `get_fulfillment_options` | Delivery and pickup belong to each seller |
| `get_preferences` | Every session is a guest; there is no shopper profile |

Carts are held in memory for the session, because AirShelf sells nothing itself. The rest of this
section is about the cross-vendor backend. Its cart holds one currency. `checkout_handoff` returns
one link per manufacturer, pointing at its own product page. The retailer whose price is in the cart
is named in the record, but the public catalog does not expose that retailer's page, so this does
not claim to send the shopper there.
Nothing settles here and no payment mandate is held.

A record with no public price is labelled `quote-only` and refused by the cart, rather than
entering it at a silent `0.00`. A priced record whose source named no currency is served under
ISO 4217's `XXX` and labelled `currency-unstated`, rather than under a guessed `USD`; the cart
refuses it too.

The per-merchant backend works differently here. It puts a quote-only product in the cart at `0.00`,
because the handoff is a "Request a quote" link, and it assumes `USD` when a merchant names no currency.

`SearchFilters.min_rating` is ignored. AirShelf carries no ratings, and every product returns
`rating` unset, so the agent has nothing to misreport.

## Licence

MIT. Anthropic's blueprint is Apache-2.0 and is not redistributed here.
