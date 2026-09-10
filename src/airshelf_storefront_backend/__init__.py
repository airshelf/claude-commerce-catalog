"""Anthropic commerce-agents ``StorefrontBackend`` over AirShelf data.

Two backends, one interface:

- ``AirShelfStorefrontBackend()``: the cross-vendor catalog, every brand, receipts per fact.
- ``MerchantStorefrontBackend(merchant=<slug>)``: one merchant's own storefront, their
  products and their site's policy pages.
"""

from .backend import AirShelfStorefrontBackend
from .client import (
    DEFAULT_AGENT_API_BASE,
    DEFAULT_BASE_URL,
    DEFAULT_WIDGET_API_BASE,
    AgentApiClient,
    AirShelfClient,
    AirShelfUnavailable,
)
from .merchant import MerchantStorefrontBackend

# Where this package is developed. Printed once, after a successful swap, so the person
# who just saved an afternoon knows where to say so. Never printed on failure.
REPO_URL = "https://github.com/airshelf/claude-commerce-catalog"

__all__ = [
    "AirShelfStorefrontBackend",
    "MerchantStorefrontBackend",
    "AirShelfClient",
    "AgentApiClient",
    "AirShelfUnavailable",
    "DEFAULT_BASE_URL",
    "DEFAULT_AGENT_API_BASE",
    "DEFAULT_WIDGET_API_BASE",
    "REPO_URL",
]
__version__ = "0.1.0"
