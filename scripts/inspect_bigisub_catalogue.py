"""Inspect documented BigiSub catalogue GET endpoints without persisting data.

This utility prompts for a token privately and performs GET requests only. It
does not read or modify .env files, call purchase APIs, or print credentials.
"""
from __future__ import annotations

import argparse
from getpass import getpass
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.api.v1.routes.pricing import _discovered_products, _provider_items
from app.bigisub.client import BigisubClient
from app.core.config import settings


def main() -> int:
    parser = argparse.ArgumentParser(description="Read documented BigiSub catalogues without writing records.")
    parser.add_argument(
        "--use-existing-config", action="store_true",
        help="Use BIGISUB_BASE_URL/BIGISUB_API_KEY from the already configured backend settings.",
    )
    args = parser.parse_args()
    if args.use_existing_config:
        if not settings.BIGISUB_API_KEY:
            print("Existing BigiSub API configuration is empty. Nothing was requested.")
            return 2
        client = BigisubClient()
        print("Using existing backend BigiSub configuration. Credential value is not displayed.")
    else:
        token = getpass("BigiSub API token (input hidden, read-only catalogue GETs only): ").strip()
        if not token:
            print("No token entered. Nothing was requested.")
            return 2
        client = BigisubClient(api_key_override=token)
        del token
    calls = {
        "data": client.get_data_plans,
        "cable": client.get_cable_plans,
        "electricity": client.get_electricity_providers,
        "exam": client.get_result_checker_prices,
        "recharge": client.get_recharge_pin_plans,
        "smile": client.get_smile_plans,
        "betting": client.get_betting_billers,
    }
    all_ok = True
    print("BigiSub catalogue inspection. No catalogue or pricing records are written.\n")
    for service, discover in calls.items():
        try:
            if service == "data":
                rows = []
                network_catalogues = {1: "MTN", 2: "Glo", 3: "Airtel", 4: "9Mobile"}
                for network_id, network_name in network_catalogues.items():
                    network_rows = _provider_items("data", client.get_data_plans(network=network_id))
                    mismatched = [item for item in network_rows if item.get("network") != network_id]
                    if mismatched:
                        raise ValueError(f"Provider returned rows outside the requested {network_name} filter.")
                    rows.extend(network_rows)
                rows = list({(item.get("network"), item.get("id")): item for item in rows
                             if type(item.get("id")) is int and type(item.get("network")) is int}.values())
            else:
                response = discover()
                rows = _provider_items(service, response)
            products = [product for item in rows for product in _discovered_products(service, item)]
            print(f"{service}: response=success rows={len(rows)} mapped_products={len(products)}")
            if service == "data":
                names = {1: "MTN", 2: "Glo", 3: "Airtel", 4: "9Mobile"}
                for network, name in names.items():
                    network_rows = [row for row in rows if type(row.get("network")) is int and row["network"] == network]
                    mapped = [product for item in network_rows for product in _discovered_products("data", item)]
                    priced = sum(product["provider_cost_kobo"] is not None for product in mapped)
                    print(f"  {name}: provider_rows={len(network_rows)} mapped={len(mapped)} priced={priced}")
                print("  Data plan identifiers, size, plan type, validity and Naira amount are shown below.")
                for item in rows:
                    network_name = item.get("network_name", "network unavailable")
                    print("  " + " | ".join(str(value) for value in (
                        f"network={network_name}", f"id={item.get('id', 'missing')}",
                        f"type={item.get('plantype', 'missing')}",
                        f"size={item.get('size', 'missing')} {item.get('plan_volume', '')}".strip(),
                        f"validity={item.get('validity', 'missing')}",
                        f"amount_ngn={item.get('amount', 'missing')}",
                        f"disabled={item.get('plan_disabled', 'missing')}",
                    )))
        except (RuntimeError, ValueError, TypeError) as exc:
            all_ok = False
            print(f"{service}: unavailable ({str(exc)[:160]})")

    print("airtime: no documented read-only catalogue GET endpoint was found; no network or supplier rate was fabricated.")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
