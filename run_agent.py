"""Drive Anthropic's shopping agent (messages-API runtime) over an AirShelf backend against
production, printing every tool call and the assistant's text. This is the check smoke.py cannot
do: the MODEL chooses the filters, and on 2026-09-06 it chose category="Printers & Scanners",
which emptied the catalog until search_products learned to retry a filtered miss.

    python run_agent.py "600 dpi industrial label printer for a warehouse" "compare the top two"
    python run_agent.py --merchant toshiba "which label printer does 5000 labels a day"

Needs the blueprint clone (--blueprint or COMMERCE_AGENTS_DIR) for its skills directory, and a
/v1/messages endpoint at --base-url: api.anthropic.com with ANTHROPIC_API_KEY, or any shim that
speaks the Messages API (a LiteLLM proxy onto Azure OpenAI works; pass thinking off for Azure,
its chat/completions refuses tools together with reasoning_effort).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

from anthropic import AsyncAnthropic
from shopping_agent import ShoppingAgentConfig
from shopping_agent.types import ShoppingSessionContext, ShoppingSessionState
from shopping_agent_runtime import ShoppingAgent

from airshelf_storefront_backend import AirShelfStorefrontBackend, MerchantStorefrontBackend

DEFAULT_BLUEPRINT = os.environ.get("COMMERCE_AGENTS_DIR", "../../../commerce-agents")


async def run(args: argparse.Namespace) -> int:
    backend = (
        MerchantStorefrontBackend(merchant=args.merchant)
        if args.merchant
        else AirShelfStorefrontBackend()
    )
    config = ShoppingAgentConfig(
        brand_name="AirShelf" if not args.merchant else args.merchant,
        enable_disclosures=True,
        enable_memory=False,
        thinking_effort=None if args.no_thinking else "low",
    )
    agent = ShoppingAgent(
        backend=backend,
        skills_dir=Path(args.blueprint).expanduser() / "shopping-agent" / "skills",
        config=config,
        client=AsyncAnthropic(base_url=args.base_url, api_key=args.api_key, max_retries=1),
    )
    session = ShoppingSessionContext(session_id="prod-test", user_id="prod-test")
    state = ShoppingSessionState()
    messages: list[dict] = []
    failures = 0
    for turn in args.query:
        print(f"\n=== USER: {turn}")
        messages.append({"role": "user", "content": turn})
        text_parts: list[str] = []
        try:
            async for event in agent.stream_turn(messages, session, state):
                kind = event.type
                data = event.data if isinstance(event.data, dict) else {}
                if kind in ("text", "text_delta", "delta"):
                    text_parts.append(str(data.get("text") or data.get("delta") or ""))
                elif kind == "error":
                    failures += 1
                    print(f"  [error] {json.dumps(data)[:400]}")
                elif "tool" in kind:
                    name = data.get("name") or data.get("tool") or ""
                    arg = data.get("input") or data.get("arguments") or data.get("args")
                    res = data.get("result") or data.get("output")
                    line = f"  [{kind}] {name}"
                    if arg:
                        line += f" {json.dumps(arg)[:160]}"
                    if res is not None:
                        line += f" -> {str(res)[:160]}"
                    print(line)
                elif kind in ("done", "end", "message_end"):
                    pass
                else:
                    print(f"  [{kind}] {json.dumps(data, default=str)[:200]}")
        except Exception as exc:  # noqa: BLE001 - report and continue to the next turn
            failures += 1
            print(f"  [exception] {type(exc).__name__}: {str(exc)[:400]}")
        answer = "".join(text_parts).strip()
        print(f"--- ASSISTANT:\n{answer if answer else '(no text)'}")
        messages.append({"role": "assistant", "content": answer or "(no text)"})
    await backend.aclose()
    return 1 if failures else 0


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--merchant", help="AirShelf merchant slug; drives MerchantStorefrontBackend")
    p.add_argument("--blueprint", default=DEFAULT_BLUEPRINT, help="clone of anthropics/commerce-agents")
    p.add_argument("--base-url", default=os.environ.get("ANTHROPIC_BASE_URL") or None)
    p.add_argument("--api-key", default=os.environ.get("ANTHROPIC_API_KEY") or "shim")
    p.add_argument("--no-thinking", action="store_true", help="disable thinking (needed behind an Azure shim)")
    p.add_argument("query", nargs="+")
    raise SystemExit(asyncio.run(run(p.parse_args())))
