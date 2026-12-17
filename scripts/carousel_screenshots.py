"""Capture LinkedIn-carousel screenshots of the model-identity traces and the GPU VRAM graph.

Headless Chromium (Playwright), dark theme, 1600x1000 viewport, 2x device scale. Logs in to the
LOCAL Langfuse and Grafana with the credentials in .env; never prints them. Every image is
cropped to its subject, so the sidebar (account name), the top bar and the browser URL are
never in the picture. Output (git-ignored): docs/assets/carousel/

    uv run --with playwright==1.66.0 python scripts/carousel_screenshots.py --vram-jump

--vram-jump first unloads Qwen from the GPU, waits for a Prometheus baseline, makes ONE reader
call (local, free) and waits for the next scrapes, so the jump shows on the graph. No
OpenRouter requests: the planner and fallback traces must already exist
(scripts/check_trace_fields.py finds them).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
import urllib.parse
from pathlib import Path

import httpx
from check_trace_fields import recent_generations
from playwright.sync_api import Locator, Page, sync_playwright
from smoke import LANGFUSE_URL, LITELLM_URL, OLLAMA_URL, read_env

OUT_DIR = Path(__file__).resolve().parent.parent / "docs" / "assets" / "carousel"
GRAFANA_URL = "http://127.0.0.1:3002"
PROJECT = "warden-dev"
VIEWPORT = {"width": 1600, "height": 1000}
# Columns for the filtered list: Name, Type and Trace Name are always on in Langfuse.
LIST_COLUMNS = {"Start Time", "Provided Model Name", "Latency (s)", "Total Tokens", "Trace Tags"}
FALLBACK_FILTER = (
    "name;stringOptions;;any of;litellm_request,traceTags;arrayOptions;;any of;fallback%3Atrue"
)


def latest_traces(env: dict[str, str]) -> dict[str, dict]:
    """Newest normal-planner and fallback litellm_request observations (read-only API)."""
    auth = (env["LANGFUSE_PUBLIC_KEY"], env["LANGFUSE_SECRET_KEY"])
    with httpx.Client(base_url=LANGFUSE_URL, auth=auth, timeout=30) as client:
        gens = recent_generations(client)

    def pick(match) -> dict:
        found = next((g for g in gens if match(g["metadata"])), None)
        if found is None:
            raise SystemExit("trace not found: run tests/integration/test_trace_fields_live.py")
        return found

    return {
        "planner": pick(lambda m: m.get("model_alias") == "planner" and not m["fallback_used"]),
        "fallback": pick(lambda m: m.get("fallback_used") is True),
    }


def langfuse_login(page: Page, env: dict[str, str]) -> None:
    page.goto(f"{LANGFUSE_URL}/auth/sign-in")
    page.wait_for_load_state("networkidle")
    page.locator("input[type=email], input[name=email]").first.fill(env["LANGFUSE_INIT_USER_EMAIL"])
    page.locator("input[type=password]").first.fill(env["LANGFUSE_INIT_USER_PASSWORD"])
    page.locator("button[type=submit]").first.click()
    page.wait_for_url("**/organization/**", timeout=30_000)


def box_union(*locators: Locator) -> dict[str, float]:
    boxes = [loc.bounding_box() for loc in locators]
    boxes = [b for b in boxes if b]
    x0 = min(b["x"] for b in boxes)
    y0 = min(b["y"] for b in boxes)
    x1 = max(b["x"] + b["width"] for b in boxes)
    y1 = max(b["y"] + b["height"] for b in boxes)
    return {"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0}


def trace_shot(page: Page, gen: dict, path: Path) -> None:
    """The trace side panel, litellm_request selected, Metadata tab, cut after model_alias."""
    obs, trace = gen["id"], gen["traceId"]
    page.goto(
        f"{LANGFUSE_URL}/project/{PROJECT}/traces?peek={obs}&observation={obs}"
        f"&traceId={trace}&traceTab=attributes"
    )
    page.get_by_text("Custom Metadata").first.wait_for(timeout=30_000)
    page.get_by_role("tab", name="Metadata").first.click()
    page.wait_for_timeout(1500)
    panel_left = page.get_by_role("tab", name="Messages").first.bounding_box()["x"] - 70
    last_row = page.get_by_text("model_alias", exact=True).first.bounding_box()
    top = 0
    bottom = last_row["y"] + last_row["height"] + 6
    page.screenshot(
        path=str(path),
        clip={"x": panel_left, "y": top, "width": VIEWPORT["width"] - panel_left, "height": bottom},
    )


def set_columns(page: Page, wanted: set[str]) -> None:
    """Show exactly `wanted` (plus Langfuse's always-on columns) via the Columns picker."""
    page.get_by_role("button", name="Columns").first.click()
    dialog = page.get_by_role("dialog").last
    dialog.wait_for()
    for label in dialog.locator("label").all():
        name = (label.text_content() or "").strip()
        box = label.locator("xpath=preceding-sibling::button[@role='checkbox'][1]")
        if not name or box.count() == 0 or box.is_disabled():
            continue
        checked = box.get_attribute("aria-checked") == "true"
        if checked != (name in wanted):
            box.click()
    for name in wanted:  # columns below the fold of the picker: search for them
        search = dialog.get_by_placeholder("Search columns")
        search.fill(name)
        page.wait_for_timeout(400)
        box = dialog.locator(f"label:text-is('{name}')").locator(
            "xpath=preceding-sibling::button[@role='checkbox'][1]"
        )
        if box.count() and box.first.get_attribute("aria-checked") != "true":
            box.first.click()
        search.fill("")
    page.keyboard.press("Escape")
    page.wait_for_timeout(1000)


def list_shot(page: Page, path: Path) -> None:
    page.goto(f"{LANGFUSE_URL}/project/{PROJECT}/traces?filter={FALLBACK_FILTER}")
    page.get_by_role("button", name="Columns").first.wait_for(timeout=30_000)
    page.wait_for_timeout(3000)
    set_columns(page, LIST_COLUMNS)
    search_bar = page.get_by_text("name:=litellm_request").first
    header = page.get_by_role("columnheader", name="Start Time").first
    rows = page.get_by_role("row")
    clip = box_union(search_bar, header, rows.last)
    left = page.get_by_text("Tracing", exact=True).first.bounding_box()["x"] - 12
    page.screenshot(
        path=str(path),
        clip={
            "x": left,
            "y": clip["y"] - 12,
            "width": VIEWPORT["width"] - left - 8,
            "height": clip["height"] + 40,
        },
    )


def vram_jump(env: dict[str, str]) -> None:
    """Unload Qwen, record a baseline, make one local reader call, let Prometheus scrape it."""
    subprocess.run(["ollama", "stop", "qwen3:8b"], check=False, capture_output=True)
    for _ in range(30):
        if not httpx.get(f"{OLLAMA_URL}/api/ps", timeout=5).json().get("models"):
            break
        time.sleep(2)
    print("Qwen unloaded; recording a 90 s baseline ...")
    time.sleep(90)
    r = httpx.post(
        f"{LITELLM_URL}/v1/chat/completions",
        headers={"Authorization": f"Bearer {env['LITELLM_MASTER_KEY']}"},
        json={"model": "reader", "messages": [{"role": "user", "content": "Reply: ready"}]},
        timeout=180,
    )
    print(f"reader call: HTTP {r.status_code}; waiting 60 s for Prometheus scrapes ...")
    time.sleep(60)


def grafana_shot(page: Page, env: dict[str, str], path: Path) -> None:
    page.goto(f"{GRAFANA_URL}/login")
    page.locator("input[name=user]").fill("admin")
    page.locator("input[name=password]").fill(env["GRAFANA_ADMIN_PASSWORD"])
    page.locator("button[type=submit]").click()
    page.wait_for_url(lambda url: "/login" not in url, timeout=30_000)
    ds = {"type": "prometheus", "uid": "prometheus"}
    panes = {
        "vram": {
            "datasource": "prometheus",
            "queries": [
                {
                    "refId": "A",
                    "datasource": ds,
                    "expr": "nvidia_smi_memory_used_bytes / 1024^3",
                    "legendFormat": "used (GiB)",
                },
                {
                    "refId": "B",
                    "datasource": ds,
                    "expr": "nvidia_smi_memory_total_bytes / 1024^3",
                    "legendFormat": "total (GiB)",
                },
            ],
            "range": {"from": "now-15m", "to": "now"},
        }
    }
    query = urllib.parse.urlencode(
        {"schemaVersion": "1", "orgId": "1", "theme": "dark", "panes": json.dumps(panes)}
    )
    page.goto(f"{GRAFANA_URL}/explore?{query}")
    # The Explore graph panel: header, plot and legend (Grafana 13 test id).
    graph = page.locator("[data-testid='data-testid Panel header Graph']")
    graph.first.wait_for(timeout=30_000)
    page.wait_for_timeout(4000)
    graph.first.screenshot(path=str(path))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--vram-jump", action="store_true", help="unload Qwen, then 1 reader call")
    parser.add_argument(
        "--only", nargs="*", default=None, help="subset of: fallback planner list grafana"
    )
    args = parser.parse_args()
    env = read_env(
        (
            "LANGFUSE_PUBLIC_KEY",
            "LANGFUSE_SECRET_KEY",
            "LANGFUSE_INIT_USER_EMAIL",
            "LANGFUSE_INIT_USER_PASSWORD",
            "GRAFANA_ADMIN_PASSWORD",
            "LITELLM_MASTER_KEY",
        )
    )
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    traces = latest_traces(env)
    if args.vram_jump:
        vram_jump(env)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport=VIEWPORT, device_scale_factor=2, color_scheme="dark")
        page = ctx.new_page()
        langfuse_login(page, env)
        shots = {
            "langfuse-fallback.png": lambda path: trace_shot(page, traces["fallback"], path),
            "langfuse-planner.png": lambda path: trace_shot(page, traces["planner"], path),
            "langfuse-filtered-list.png": lambda path: list_shot(page, path),
            "grafana-vram.png": lambda path: grafana_shot(ctx.new_page(), env, path),
        }
        for name, shoot in shots.items():
            if args.only and not any(key in name for key in args.only):
                continue
            shoot(OUT_DIR / name)
            print(f"saved docs/assets/carousel/{name}")
        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
