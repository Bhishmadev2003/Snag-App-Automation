#!/usr/bin/env python3
"""
Config-driven snag data migration between an old snag website and a new web app.

The script uses Playwright with a persistent Chrome profile. Run once with
--login, sign in to both sites manually, then reuse the saved browser profile
for migration runs.
"""

from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import re
import sys
import time
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WORK_DIR = ROOT / "work" / "snag_migration"
PlaywrightTimeoutError = TimeoutError


class ConfigError(RuntimeError):
    pass


def require_playwright() -> Any:
    global PlaywrightTimeoutError
    try:
        from playwright.sync_api import TimeoutError as ImportedTimeoutError
        from playwright.sync_api import sync_playwright
    except ModuleNotFoundError as exc:
        raise ConfigError(
            "Playwright is not installed. Run: "
            "python -m pip install -r requirements.txt && python -m playwright install chromium"
        ) from exc
    PlaywrightTimeoutError = ImportedTimeoutError
    return sync_playwright


def wait_on_scope(scope: Any, timeout_ms: int) -> None:
    if hasattr(scope, "goto") and hasattr(scope, "wait_for_timeout"):
        scope.wait_for_timeout(timeout_ms)
    elif hasattr(scope, "page"):
        scope.page.wait_for_timeout(timeout_ms)
    else:
        time.sleep(timeout_ms / 1000)


def load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def cache_path(config: dict[str, Any]) -> Path:
    return work_dir(config) / "old-data-cache.json"


def load_old_cache(config: dict[str, Any]) -> dict[str, Any]:
    path = cache_path(config)
    if not path.exists():
        return {}
    data = load_json(path)
    return data if isinstance(data, dict) else {}


def save_old_cache(config: dict[str, Any], flat_id: Any, records: list[dict[str, Any]]) -> None:
    cache = load_old_cache(config)
    cache[flat_key(flat_id)] = {
        "flat_context": flat_template_context(flat_id),
        "records": records,
        "cached_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_json(cache_path(config), cache)


def get_cached_records(config: dict[str, Any], flat_id: Any) -> list[dict[str, Any]] | None:
    item = load_old_cache(config).get(flat_key(flat_id))
    if not isinstance(item, dict):
        return None
    records = item.get("records")
    return records if isinstance(records, list) else None


def safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value).strip())
    return cleaned.strip("._") or "item"


def truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "yes", "true", "y", "checked", "done"}


def normalized_label(value: Any) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip().lower()
    return re.sub(r"[^a-z0-9]+", "", text)


def find_header_index(headers: list[str], header_name: str) -> int | None:
    wanted = normalized_label(header_name)
    if not wanted:
        return None
    normalized_headers = [normalized_label(header) for header in headers]
    if wanted in normalized_headers:
        return normalized_headers.index(wanted)
    for i, header in enumerate(normalized_headers):
        if wanted in header or header in wanted:
            return i
    return None


def as_selector_spec(spec: Any) -> dict[str, Any]:
    if isinstance(spec, str):
        return {"selector": spec}
    if isinstance(spec, dict) and "selector" in spec:
        return spec
    raise ConfigError(f"Invalid selector spec: {spec!r}")


def app_config(config: dict[str, Any], name: str) -> dict[str, Any]:
    app = config.get(f"{name}_app")
    if not isinstance(app, dict):
        raise ConfigError(f"Missing '{name}_app' section in config")
    return app


def selectors(app: dict[str, Any]) -> dict[str, Any]:
    value = app.get("selectors", {})
    if not isinstance(value, dict):
        raise ConfigError("'selectors' must be an object")
    return value


def work_dir(config: dict[str, Any]) -> Path:
    raw = config.get("work_dir")
    if raw:
        path = Path(raw)
        return path if path.is_absolute() else (ROOT / path)
    return DEFAULT_WORK_DIR


def launch_context(playwright: Any, config: dict[str, Any]) -> BrowserContext:
    wd = work_dir(config)
    profile_dir = Path(config.get("chrome_profile_dir", wd / "chrome-profile"))
    if not profile_dir.is_absolute():
        profile_dir = ROOT / profile_dir
    profile_dir.mkdir(parents=True, exist_ok=True)

    browser_channel = config.get("browser_channel", "chrome")
    launch_args = {
        "user_data_dir": str(profile_dir),
        "headless": bool(config.get("headless", False)),
        "accept_downloads": True,
        "viewport": config.get("viewport", {"width": 1440, "height": 950}),
    }
    if browser_channel:
        launch_args["channel"] = browser_channel

    try:
        context = playwright.chromium.launch_persistent_context(**launch_args)
    except Exception:
        if browser_channel:
            print(f"Could not launch Chrome channel '{browser_channel}'. Falling back to bundled Chromium.")
            launch_args.pop("channel", None)
            context = playwright.chromium.launch_persistent_context(**launch_args)
        else:
            raise

    context.set_default_timeout(int(config.get("default_timeout_ms", 15000)))
    return context


def wait_for_manual_login(context: BrowserContext, config: dict[str, Any]) -> tuple[Any, Any]:
    old = app_config(config, "old")
    new = app_config(config, "new")
    old_page = context.new_page()
    new_page = context.new_page()
    goto(old_page, old.get("login_url") or old.get("base_url") or old.get("start_url"), "old app")
    goto(new_page, new.get("login_url") or new.get("base_url") or new.get("start_url"), "new app")
    print()
    print("Sign in to both sites in the opened Chrome windows.")
    input("When both sites are logged in and usable, press Enter here to continue...")
    return old_page, new_page


def goto(page: Page, url: str, label: str) -> None:
    if not url:
        raise ConfigError(f"Missing URL for {label}")
    print(f"Opening {label}: {url}")
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_timeout(1000)
    try:
        body_text = (page.locator("body").first.text_content(timeout=3000) or "").strip()
    except Exception:
        body_text = ""
    if not body_text:
        print(f"  {label} looked blank. Reloading once...")
        page.reload(wait_until="domcontentloaded")
        page.wait_for_timeout(2000)


def do_login(config: dict[str, Any]) -> None:
    sync_playwright = require_playwright()
    with sync_playwright() as p:
        context = launch_context(p, config)
        wait_for_manual_login(context, config)
        context.close()
    print("Login session saved.")


def load_flat_ids(config: dict[str, Any], cli_flat_ids: list[str]) -> list[Any]:
    if cli_flat_ids:
        return cli_flat_ids

    flat_ids = config.get("flat_ids", [])
    if isinstance(flat_ids, list) and flat_ids:
        return [v for v in flat_ids if (isinstance(v, dict) or str(v).strip())]

    if config.get("auto_detect_flat_ids", False):
        return []

    flat_file = config.get("flat_ids_file")
    if flat_file:
        path = Path(flat_file)
        if not path.is_absolute():
            path = ROOT / path
        lines = [line.strip() for line in path.read_text(encoding="utf-8-sig").splitlines()]
        values: list[Any] = []
        data_lines = [line for line in lines if line and not line.startswith("#")]
        if not data_lines:
            return values
        header = [part.strip() for part in data_lines[0].split(",")]
        has_header = any(name in {"flat_id", "flat", "tower", "floor", "unit"} for name in header)
        source_lines = data_lines[1:] if has_header else data_lines
        for line in source_lines:
            line = line.strip()
            parts = [part.strip() for part in line.split(",")]
            if has_header:
                row = {header[i]: parts[i] if i < len(parts) else "" for i in range(len(header))}
                values.append(row)
            else:
                values.append(parts[0])
        return values

    raise ConfigError("Provide flat IDs with --flat, config.flat_ids, config.flat_ids_file, or set auto_detect_flat_ids=true")


def flat_key(flat_id: Any) -> str:
    if isinstance(flat_id, dict):
        return str(flat_id.get("flat_id") or flat_id.get("flat") or flat_id.get("unit") or "").strip()
    return str(flat_id).strip()


def flat_template_context(flat_id: Any) -> dict[str, Any]:
    if isinstance(flat_id, dict):
        ctx = dict(flat_id)
        ctx.setdefault("flat_id", flat_key(flat_id))
        ctx.setdefault("flat", flat_key(flat_id))
        ctx.setdefault("flat_chip", f"{ctx.get('flat_id', flat_key(flat_id))} · {ctx.get('tower', '')}".strip())
        return ctx
    return {"flat_id": str(flat_id), "flat": str(flat_id), "flat_chip": str(flat_id)}


def format_template(value: str, flat_id: Any) -> str:
    return value.format(**flat_template_context(flat_id))


def filter_start_from_flat(flat_ids: list[Any], config: dict[str, Any]) -> list[Any]:
    start_from = str(config.get("start_from_flat") or "").strip()
    if not start_from:
        return flat_ids
    start_norm = normalized_label(start_from)
    for i, flat_id in enumerate(flat_ids):
        ctx = flat_template_context(flat_id)
        candidates = [
            ctx.get("flat_id"),
            ctx.get("flat"),
            ctx.get("flat_chip"),
            f"{ctx.get('flat', '')} {ctx.get('tower', '')}",
        ]
        if any(normalized_label(value) == start_norm for value in candidates):
            skipped = i
            kept = flat_ids[i:]
            print(f"Starting from flat {flat_key(flat_id)}; skipped {skipped} earlier flats")
            return kept
    raise ConfigError(f"start_from_flat '{start_from}' was not found in detected flat list")


def click_first_visible(scope: Any, selector: str, timeout_ms: int = 20000, force_fallback: bool = True) -> None:
    deadline = time.time() + (timeout_ms / 1000)
    last_error: Exception | None = None
    while time.time() < deadline:
        loc = scope.locator(selector)
        count = loc.count()
        for i in range(count):
            item = loc.nth(i)
            try:
                if item.is_visible(timeout=500):
                    item.click()
                    return
            except Exception as exc:
                last_error = exc
        wait_on_scope(scope, 250)

    if force_fallback:
        loc = scope.locator(selector)
        try:
            loc.first.click(force=True, timeout=2000)
            return
        except Exception as exc:
            last_error = exc
    raise ConfigError(f"Could not click a visible element for selector: {selector}") from last_error


def parse_flat_chip_text(text: str) -> dict[str, str] | None:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned or "add flat" in cleaned.lower():
        return None

    parts = [part.strip() for part in re.split(r"\s*[·•|-]\s*", cleaned) if part.strip()]
    if len(parts) >= 2:
        flat = re.sub(r"[^A-Za-z0-9_-]+", "", parts[0])
        tower = re.sub(r"\s*(edit|✎|✏|🖉)\s*$", "", parts[1], flags=re.I).strip()
    else:
        match = re.match(r"(?P<flat>[A-Za-z0-9_-]+)\s+(?P<tower>.+)$", cleaned)
        if not match:
            return None
        flat = re.sub(r"[^A-Za-z0-9_-]+", "", match.group("flat").strip())
        tower = re.sub(r"\s*(edit|✎|✏|🖉)\s*$", "", match.group("tower").strip(), flags=re.I).strip()

    floor_match = re.match(r"(\d+)", flat)
    floor = floor_match.group(1) if floor_match else ""
    if not flat or not tower:
        return None
    return {"tower": tower, "floor": floor, "flat": flat, "flat_id": flat}


def auto_detect_flat_ids(context: BrowserContext, config: dict[str, Any], page: Any | None = None) -> list[dict[str, str]]:
    old = app_config(config, "old")
    old_sel = selectors(old)
    chip_selector = old_sel.get("auto_flat_selector", ".flat-chip")
    should_close_page = page is None
    if page is None:
        page = context.new_page()
        goto(page, old.get("start_url") or old.get("base_url") or old.get("login_url"), "old app")
    scope = app_scope(page, old)

    prepare_clicks = old_sel.get("auto_flat_prepare_clicks", [])
    if isinstance(prepare_clicks, list):
        for step in prepare_clicks:
            selector = step.get("selector") if isinstance(step, dict) else str(step)
            if not selector:
                continue
            try:
                target = scope.locator(selector).first
                target.wait_for(state=step.get("state", "visible") if isinstance(step, dict) else "visible", timeout=5000)
                target.click()
                page.wait_for_timeout(int(step.get("wait_ms", 1000)) if isinstance(step, dict) else 1000)
            except Exception:
                if not (isinstance(step, dict) and step.get("optional", True)):
                    raise

    chips = scope.locator(chip_selector)
    try:
        chips.first.wait_for(state="attached", timeout=int(config.get("default_timeout_ms", 20000)))
    except Exception as exc:
        raise ConfigError(
            f"Could not auto-detect flats using selector '{chip_selector}'. "
            "Make sure you are logged into the old app and the Inspection/Snag List flat chips are visible."
        ) from exc

    flats: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for i in range(chips.count()):
        parsed = parse_flat_chip_text(chips.nth(i).text_content() or "")
        if not parsed:
            continue
        key = (parsed["tower"], parsed["flat"])
        if key in seen:
            continue
        seen.add(key)
        flats.append(parsed)
    if should_close_page:
        page.close()

    if not flats:
        raise ConfigError(f"No flats found from old app selector '{chip_selector}'")

    print(f"Auto-detected {len(flats)} flats from old app")
    return flats


def run_selection_steps(page: Page, scope: Any, steps: list[dict[str, Any]], flat_id: Any) -> None:
    for step in steps:
        selector = step.get("selector")
        if not selector:
            raise ConfigError("Each selection step needs a selector")
        action = step.get("action", step.get("type", "select"))
        loc = scope.locator(selector).first
        loc.wait_for(state=step.get("state", "visible"))
        value = format_template(str(step.get("value", "{flat_id}")), flat_id)
        if action == "click":
            loc.click()
        elif action == "fill":
            loc.fill(value)
        elif action == "press":
            loc.press(value)
        else:
            try:
                loc.select_option(value)
            except Exception:
                loc.select_option(label=value)
        wait_ms = int(step.get("wait_ms", 500))
        if wait_ms:
            page.wait_for_timeout(wait_ms)


def app_scope(page: Page, app: dict[str, Any]) -> Any:
    frame_selectors = app.get("frame_selectors")
    if isinstance(frame_selectors, str):
        frame_selectors = [part.strip() for part in frame_selectors.split(">>") if part.strip()]

    if frame_selectors:
        scope: Any = page
        for selector in frame_selectors:
            scope = scope.frame_locator(selector)
        return scope

    frame_selector = app.get("frame_selector")
    if frame_selector:
        return page.frame_locator(frame_selector)

    return page


def navigate_to_flat(page: Page, app: dict[str, Any], flat_id: str, label: str) -> None:
    sel = selectors(app)
    template = app.get("flat_url_template")
    if template:
        goto(page, format_template(template, flat_id), f"{label} flat {flat_id}")
        scope = app_scope(page, app)
    else:
        start_url = app.get("start_url") or app.get("base_url")
        reuse_current = bool(sel.get("reuse_current_page", False))
        if start_url and not reuse_current:
            goto(page, start_url, label)
        scope = app_scope(page, app)

    post_nav_wait = int(sel.get("post_navigation_wait_ms", 0))
    if post_nav_wait:
        page.wait_for_timeout(post_nav_wait)

    selection_steps = sel.get("flat_selection_steps")
    if isinstance(selection_steps, list) and selection_steps:
        run_selection_steps(page, scope, selection_steps, flat_id)
        return

    search_selector = sel.get("flat_search_input")
    if not search_selector:
        result_selector = sel.get("flat_search_result")
        if result_selector:
            click_first_visible(scope, format_template(result_selector, flat_id), int(sel.get("flat_click_timeout_ms", 20000)))
            page.wait_for_timeout(int(sel.get("after_search_wait_ms", 1500)))
            return
        if template:
            return
        raise ConfigError(f"{label} needs either flat_url_template or selectors.flat_search_input")

    search = scope.locator(search_selector).first
    search.wait_for(state="visible")
    search.fill(flat_id)
    search.press(sel.get("flat_search_key", "Enter"))

    wait_selector = sel.get("after_search_wait_selector")
    if wait_selector:
        scope.locator(format_template(wait_selector, flat_id)).first.wait_for(state="visible")
    else:
        page.wait_for_timeout(int(sel.get("after_search_wait_ms", 1500)))

    result_selector = sel.get("flat_search_result")
    if result_selector:
        click_first_visible(scope, format_template(result_selector, flat_id), int(sel.get("flat_click_timeout_ms", 20000)))
        page.wait_for_load_state("domcontentloaded")


def locator_from_scope(scope: Page | Locator, spec: Any) -> Locator:
    selector = as_selector_spec(spec)["selector"]
    return scope.locator(selector).first


def read_field(scope: Page | Locator, spec: Any) -> Any:
    cfg = as_selector_spec(spec)
    loc = scope.locator(cfg["selector"]).first
    loc.wait_for(state=cfg.get("state", "attached"))

    attr = cfg.get("attribute")
    if attr:
        return (loc.get_attribute(attr) or "").strip()

    mode = cfg.get("read_as")
    if mode == "checked":
        return loc.is_checked()
    if mode == "html":
        return loc.inner_html().strip()
    if mode == "text":
        return (loc.text_content() or "").strip()

    tag = loc.evaluate("(el) => el.tagName.toLowerCase()")
    input_type = loc.evaluate("(el) => (el.getAttribute('type') || '').toLowerCase()")
    if tag in {"input", "textarea", "select"} and input_type not in {"checkbox", "radio"}:
        return loc.input_value().strip()
    if input_type in {"checkbox", "radio"}:
        return loc.is_checked()
    return (loc.text_content() or "").strip()


def collect_fields(scope: Page | Locator, field_specs: dict[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for name, spec in field_specs.items():
        try:
            data[name] = read_field(scope, spec)
        except PlaywrightTimeoutError:
            data[name] = None
            print(f"  Missing old field selector for '{name}'")
    return data


def extension_from_response(url: str, content_type: str | None, fallback_index: int) -> str:
    parsed = urlparse(url)
    suffix = Path(parsed.path).suffix
    if suffix and len(suffix) <= 8:
        return suffix
    if content_type:
        ext = mimetypes.guess_extension(content_type.split(";")[0].strip())
        if ext:
            return ext
    return f"_{fallback_index}.jpg"


def write_data_url(dest: Path, data_url: str, fallback_index: int) -> Path:
    match = re.match(r"data:(?P<mime>[^;]+);base64,(?P<data>.+)$", data_url, re.S)
    if not match:
        raise ConfigError("Unsupported data URL format")
    ext = mimetypes.guess_extension(match.group("mime")) or f"_{fallback_index}.jpg"
    target = dest / f"photo_{fallback_index:03d}{ext}"
    target.write_bytes(base64.b64decode(match.group("data")))
    return target


def download_url(context: BrowserContext, page_url: str, url: str, dest: Path, index: int) -> Path | None:
    if not url:
        return None
    dest.mkdir(parents=True, exist_ok=True)
    if url.startswith("data:"):
        return write_data_url(dest, url, index)

    absolute = urljoin(page_url, url)
    response = context.request.get(absolute, timeout=30000)
    if not response.ok:
        print(f"  Photo download failed [{response.status}]: {absolute}")
        return None

    content_type = response.headers.get("content-type")
    ext = extension_from_response(absolute, content_type, index)
    target = dest / f"photo_{index:03d}{ext}"
    target.write_bytes(response.body())
    return target


def collect_photo_urls(scope: Page | Locator, selector: str, attr: str) -> list[str]:
    loc = scope.locator(selector)
    urls = []
    for i in range(loc.count()):
        value = loc.nth(i).get_attribute(attr)
        if value:
            urls.append(value)
    return urls


def download_photos(
    context: BrowserContext,
    page: Page,
    scope: Page | Locator,
    old_selectors: dict[str, Any],
    dest: Path,
) -> list[str]:
    saved: list[str] = []
    seen: set[str] = set()

    photo_links = old_selectors.get("photo_links")
    if photo_links:
        for url in collect_photo_urls(scope, photo_links, "href"):
            if url in seen:
                continue
            seen.add(url)
            target = download_url(context, page.url, url, dest, len(saved) + 1)
            if target:
                saved.append(str(target))

    photo_images = old_selectors.get("photo_images")
    if photo_images:
        for url in collect_photo_urls(scope, photo_images, "src"):
            if url in seen:
                continue
            seen.add(url)
            target = download_url(context, page.url, url, dest, len(saved) + 1)
            if target:
                saved.append(str(target))

    download_buttons = old_selectors.get("photo_download_buttons")
    if download_buttons:
        buttons = scope.locator(download_buttons)
        for i in range(buttons.count()):
            try:
                with page.expect_download(timeout=30000) as download_info:
                    buttons.nth(i).click()
                download = download_info.value
                suggested = safe_name(download.suggested_filename or f"photo_{i + 1:03d}.jpg")
                target = dest / suggested
                dest.mkdir(parents=True, exist_ok=True)
                download.save_as(str(target))
                saved.append(str(target))
            except PlaywrightTimeoutError:
                print(f"  Photo button {i + 1} did not start a download")

    return saved


def extract_table_headers(table_scope: Any, old_selectors: dict[str, Any]) -> list[str]:
    header_selector = old_selectors.get("table_header_cells", "thead th")
    headers = []
    cells = table_scope.locator(header_selector)
    try:
        cells.first.wait_for(state="attached", timeout=int(old_selectors.get("header_wait_ms", 10000)))
    except Exception:
        fallback_selector = old_selectors.get("table_header_fallback_cells", "thead th")
        if fallback_selector == header_selector:
            return headers
        cells = table_scope.locator(fallback_selector)
        try:
            cells.first.wait_for(state="attached", timeout=int(old_selectors.get("header_wait_ms", 10000)))
        except Exception:
            return headers
    for i in range(cells.count()):
        text = (cells.nth(i).text_content() or "").strip()
        headers.append(re.sub(r"\s+", " ", text).lower())
    return headers


def collect_table_row_fields(row_scope: Any, headers: list[str], column_map: dict[str, str]) -> dict[str, Any]:
    cell_selector = "td"
    cells = row_scope.locator(cell_selector)
    data: dict[str, Any] = {}
    for old_name, header_name in column_map.items():
        index = find_header_index(headers, header_name)
        if index is None:
            data[old_name] = None
            continue
        if index >= cells.count():
            data[old_name] = None
            continue
        cell = cells.nth(index)
        input_value = ""
        inputs = cell.locator("input, textarea, select")
        if inputs.count():
            try:
                input_value = read_field(cell, "input, textarea, select")
            except Exception:
                input_value = ""
        text = input_value or (cell.text_content() or "").strip()
        data[old_name] = re.sub(r"\s+", " ", text).strip()
    return data


def collect_old_table_records(
    context: BrowserContext,
    old_page: Page,
    old: dict[str, Any],
    old_sel: dict[str, Any],
    flat_id: str,
    photos_root: Path,
) -> list[dict[str, Any]]:
    scope = app_scope(old_page, old)
    table_selector = old_sel.get("table_selector")
    if table_selector:
        table_scope = scope.locator(table_selector).first
    else:
        table_scope = scope

    row_selector = old_sel.get("table_row_selector", "tbody tr")
    headers = extract_table_headers(table_scope, old_sel)
    if not headers:
        raise ConfigError("Could not read old table headers. Configure old_app.selectors.table_header_cells.")

    column_map = old_sel.get("table_columns", {})
    if not isinstance(column_map, dict) or not column_map:
        raise ConfigError("old_app.selectors.table_columns must map output field names to table header names")

    rows = table_scope.locator(row_selector)
    records: list[dict[str, Any]] = []
    count = rows.count()
    carry_forward_fields = old_sel.get("carry_forward_fields", [])
    if isinstance(carry_forward_fields, str):
        carry_forward_fields = [carry_forward_fields]
    last_values: dict[str, Any] = {}
    print(f"  Found {count} old table rows")
    for i in range(count):
        row = rows.nth(i)
        data = collect_table_row_fields(row, headers, column_map)
        for field_name in carry_forward_fields:
            value = data.get(field_name)
            if value is None or str(value).strip() == "":
                if field_name in last_values:
                    data[field_name] = last_values[field_name]
            else:
                last_values[field_name] = value
        if old_sel.get("skip_rows_without_photos", False):
            photo_probe = old_sel.get("photo_images") or old_sel.get("photo_links") or old_sel.get("photo_download_buttons")
            if photo_probe and row.locator(photo_probe).count() == 0:
                continue
        if old_sel.get("skip_empty_rows", True) and not any(str(v or "").strip() for v in data.values()):
            continue
        record_dir = photos_root / f"record_{i + 1:03d}"
        photos = download_photos(context, old_page, row, old_sel, record_dir)
        records.append({"index": i + 1, "fields": data, "photos": photos})
    return records


def collect_old_records(
    context: BrowserContext,
    old_page: Page,
    config: dict[str, Any],
    flat_id: str,
) -> list[dict[str, Any]]:
    old = app_config(config, "old")
    old_sel = selectors(old)
    navigate_to_flat(old_page, old, flat_id, "old app")
    scope = app_scope(old_page, old)
    before_collect_click = old_sel.get("before_collect_click")
    if before_collect_click:
        try:
            click_first_visible(
                scope,
                before_collect_click,
                int(old_sel.get("before_collect_click_timeout_ms", 3000)),
                force_fallback=False,
            )
            old_page.wait_for_timeout(int(old_sel.get("after_before_collect_click_wait_ms", 1000)))
        except ConfigError:
            if not old_sel.get("before_collect_click_optional", True):
                raise
            print(f"  Skipping hidden before_collect_click selector: {before_collect_click}")

    photos_root = work_dir(config) / "photos" / safe_name(flat_key(flat_id))
    if old_sel.get("table_row_selector") or old_sel.get("table_selector"):
        return collect_old_table_records(context, old_page, old, old_sel, flat_id, photos_root)

    fields = old_sel.get("fields", {})
    if not isinstance(fields, dict):
        raise ConfigError("old_app.selectors.fields must be an object")

    record_selector = old_sel.get("record_container")
    records: list[dict[str, Any]] = []

    if record_selector:
        containers = scope.locator(record_selector)
        count = containers.count()
        print(f"  Found {count} old snag records")
        for i in range(count):
            scope = containers.nth(i)
            record_dir = photos_root / f"record_{i + 1:03d}"
            data = collect_fields(scope, fields)
            photos = download_photos(context, old_page, scope, old_sel, record_dir)
            records.append({"index": i + 1, "fields": data, "photos": photos})
    else:
        data = collect_fields(scope, fields)
        photos = download_photos(context, old_page, scope, old_sel, photos_root)
        records.append({"index": 1, "fields": data, "photos": photos})

    return records


def iter_field_map(config: dict[str, Any]) -> Iterable[dict[str, Any]]:
    raw = config.get("field_map", {})
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict) or "old" not in item or "new" not in item:
                raise ConfigError("Each field_map list item must include old and new")
            yield item
        return

    if isinstance(raw, dict):
        for old_name, new_value in raw.items():
            if isinstance(new_value, str):
                yield {"old": old_name, "new": new_value}
            elif isinstance(new_value, dict):
                item = dict(new_value)
                item["old"] = old_name
                if "new" not in item:
                    raise ConfigError(f"field_map.{old_name} is missing 'new'")
                yield item
            else:
                raise ConfigError(f"Invalid field_map value for {old_name}")
        return

    raise ConfigError("field_map must be an object or a list")


def fill_field(scope: Page | Locator, spec: Any, value: Any, field_type: str | None = None) -> None:
    if value is None:
        return

    cfg = as_selector_spec(spec)
    loc = scope.locator(cfg["selector"]).first
    loc.wait_for(state=cfg.get("state", "visible"))
    value_text = str(value)
    kind = field_type or cfg.get("type") or "auto"

    if kind in {"checkbox", "toggle"}:
        loc.set_checked(truthy(value))
    elif kind == "select":
        try:
            loc.select_option(value_text)
        except Exception:
            loc.select_option(label=value_text)
    elif kind == "radio":
        loc.check()
    elif kind == "click":
        if truthy(value):
            loc.click()
    else:
        try:
            loc.fill(value_text)
        except Exception:
            loc.evaluate(
                """(el, value) => {
                    el.value = value;
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                }""",
                value_text,
            )

    press_after = cfg.get("press_after")
    if press_after:
        loc.press(press_after)


def cell_by_header(row_scope: Any, headers: list[str], header_name: str) -> Any | None:
    index = find_header_index(headers, header_name)
    if index is None:
        return None
    cells = row_scope.locator("td")
    if index >= cells.count():
        return None
    return cells.nth(index)


def row_matches(row_scope: Any, headers: list[str], record_fields: dict[str, Any], match_columns: dict[str, str]) -> bool:
    for old_field, header_name in match_columns.items():
        expected = str(record_fields.get(old_field) or "").strip().lower()
        if not expected:
            return False
        cell = cell_by_header(row_scope, headers, header_name)
        if cell is None:
            return False
        actual = re.sub(r"\s+", " ", (cell.text_content() or "")).strip().lower()
        if expected not in actual and actual not in expected:
            return False
    return True


def cell_visible_text(cell: Any) -> str:
    return re.sub(r"\s+", " ", (cell.text_content() or "")).strip()


def is_placeholder_cell_text(text: str, placeholders: list[str]) -> bool:
    normalized = normalized_label(text)
    if not normalized:
        return True
    return any(normalized_label(placeholder) in normalized for placeholder in placeholders)


def has_existing_cell_value(cell: Any, new_selectors: dict[str, Any]) -> bool:
    placeholders = new_selectors.get(
        "empty_value_placeholders",
        ["tap to add", "add remark", "add note", "upload", "pending", "n/a", "na"],
    )
    if isinstance(placeholders, str):
        placeholders = [placeholders]
    text = cell_visible_text(cell)
    inputs = cell.locator("input, textarea, select")
    for i in range(inputs.count()):
        try:
            value = (read_field(cell, "input, textarea, select") or "").strip()
            if value and not is_placeholder_cell_text(value, placeholders):
                return True
        except Exception:
            pass
    return bool(text and not is_placeholder_cell_text(text, placeholders))


def has_existing_photos(cell: Any, new_selectors: dict[str, Any]) -> bool:
    if cell.locator("img").count() > 0:
        return True
    text = cell_visible_text(cell)
    markers = new_selectors.get("existing_photo_markers", ["pic", "add more", "view", "open"])
    if isinstance(markers, str):
        markers = [markers]
    text_norm = normalized_label(text)
    return any(normalized_label(marker) in text_norm for marker in markers)


def find_matching_grid_row(table_scope: Any, headers: list[str], new_selectors: dict[str, Any], record: dict[str, Any]) -> Any | None:
    row_selector = new_selectors.get("grid_row_selector", "tbody tr")
    match_columns = new_selectors.get("grid_match_columns", {"location": "Location", "asset": "Asset"})
    if not isinstance(match_columns, dict) or not match_columns:
        raise ConfigError("new_app.selectors.grid_match_columns must map old fields to new table headers")
    rows = table_scope.locator(row_selector)
    for i in range(rows.count()):
        row = rows.nth(i)
        if row_matches(row, headers, record["fields"], match_columns):
            return row
    return None


def set_grid_cell_value(new_page: Page, scope: Any, cell: Any, new_selectors: dict[str, Any], value: Any) -> None:
    if value is None:
        return
    value_text = str(value).strip()
    if not value_text:
        return

    if new_selectors.get("skip_existing_values", False) and has_existing_cell_value(cell, new_selectors):
        return

    buttons = cell.locator("button")
    for i in range(buttons.count()):
        button = buttons.nth(i)
        text = re.sub(r"\s+", " ", (button.text_content() or "")).strip().lower()
        if text == value_text.lower():
            button.click()
            new_page.wait_for_timeout(int(new_selectors.get("after_cell_update_wait_ms", 500)))
            return

    direct_input = cell.locator("input, textarea, select")
    if direct_input.count():
        fill_field(cell, "input, textarea, select", value_text)
        return

    cell.click()
    modal_input = new_selectors.get("cell_modal_input")
    modal_save = new_selectors.get("cell_modal_save_button")
    if modal_input:
        loc = scope.locator(modal_input).first
        loc.wait_for(state="visible")
        loc.fill(value_text)
        if modal_save:
            scope.locator(modal_save).first.click()
        new_page.wait_for_timeout(int(new_selectors.get("after_cell_update_wait_ms", 800)))


def upload_grid_photos(new_page: Page, scope: Any, row_scope: Any, headers: list[str], new_selectors: dict[str, Any], photos: list[str]) -> None:
    if not photos:
        return
    photo_column = new_selectors.get("photo_column")
    if photo_column:
        cell = cell_by_header(row_scope, headers, photo_column)
        if cell is not None:
            if new_selectors.get("skip_existing_photos", False) and has_existing_photos(cell, new_selectors):
                return
            photo_button = new_selectors.get("photo_button_selector")
            if photo_button and cell.locator(photo_button).count():
                cell.locator(photo_button).first.click()
            else:
                cell.click()
            new_page.wait_for_timeout(int(new_selectors.get("after_photo_cell_click_wait_ms", 500)))
    upload_photos(scope, new_selectors, photos)


def fill_new_grid_record(new_page: Page, config: dict[str, Any], record: dict[str, Any]) -> None:
    new = app_config(config, "new")
    new_sel = selectors(new)
    scope = app_scope(new_page, new)
    table_selector = new_sel.get("grid_table_selector") or new_sel.get("table_selector")
    table_scope = scope.locator(table_selector).first if table_selector else scope
    if table_selector:
        try:
            table_scope.wait_for(state="attached", timeout=int(new_sel.get("grid_wait_ms", 20000)))
        except Exception as exc:
            raise ConfigError(
                f"New grid table was not found using selector '{table_selector}'. "
                "Make sure the new app selected the tower/floor/flat and the inspection grid is visible."
            ) from exc
    headers = extract_table_headers(table_scope, {
        "table_header_cells": new_sel.get("grid_header_cells", "thead th"),
        "table_header_fallback_cells": "thead th",
        "header_wait_ms": new_sel.get("grid_wait_ms", 20000),
    })
    if not headers:
        raise ConfigError(
            "Could not read new grid headers. Make sure the new app grid is visible after "
            "tower/floor/flat selection, or adjust new_app.selectors.grid_header_cells."
        )
    row = find_matching_grid_row(table_scope, headers, new_sel, record)
    if row is None:
        print(f"  No matching new row for {record['fields']}")
        return

    grid_columns = new_sel.get("grid_columns", {})
    if not isinstance(grid_columns, dict):
        raise ConfigError("new_app.selectors.grid_columns must be an object")

    for item in iter_field_map(config):
        old_name = item["old"]
        new_name = item.get("new") or item.get("new_column")
        if not new_name or old_name not in record["fields"] or new_name not in grid_columns:
            continue
        value = record["fields"].get(old_name)
        if config.get("skip_empty_fields", True) and (value is None or str(value).strip() == ""):
            continue
        cell = cell_by_header(row, headers, grid_columns[new_name])
        if cell is not None:
            set_grid_cell_value(new_page, scope, cell, new_sel, value)

    upload_grid_photos(new_page, scope, row, headers, new_sel, record.get("photos", []))


def upload_photos(scope: Page | Locator, new_selectors: dict[str, Any], photos: list[str]) -> None:
    if not photos:
        return
    upload_spec = new_selectors.get("photo_upload_input")
    if not upload_spec:
        print("  Photos downloaded, but new_app.selectors.photo_upload_input is not configured")
        return

    upload = locator_from_scope(scope, upload_spec)
    upload.set_input_files(photos)

    wait_selector = new_selectors.get("after_photo_upload_wait_selector")
    if wait_selector:
        scope.locator(wait_selector).first.wait_for(state="visible")
    else:
        timeout = int(new_selectors.get("after_photo_upload_wait_ms", 1000))
        wait_on_scope(scope, timeout)


def choose_new_record_scope(new_page: Page, new: dict[str, Any], new_selectors: dict[str, Any]) -> Any:
    scope = app_scope(new_page, new)
    add_button = new_selectors.get("add_record_button")
    if add_button:
        scope.locator(add_button).first.click()
        new_page.wait_for_timeout(int(new_selectors.get("after_add_record_wait_ms", 500)))

    record_selector = new_selectors.get("record_container")
    if record_selector:
        return scope.locator(record_selector).last
    return scope


def fill_new_record(
    new_page: Page,
    config: dict[str, Any],
    record: dict[str, Any],
) -> None:
    new = app_config(config, "new")
    new_sel = selectors(new)
    if new_sel.get("grid_row_selector") or new_sel.get("grid_table_selector"):
        fill_new_grid_record(new_page, config, record)
        return

    new_fields = new_sel.get("fields", {})
    if not isinstance(new_fields, dict):
        raise ConfigError("new_app.selectors.fields must be an object")

    scope = choose_new_record_scope(new_page, new, new_sel)
    old_fields = record["fields"]

    for item in iter_field_map(config):
        old_name = item["old"]
        new_name = item["new"]
        if old_name not in old_fields:
            print(f"  Old field '{old_name}' was not collected")
            continue
        if new_name not in new_fields:
            print(f"  New field selector '{new_name}' is not configured")
            continue
        value = old_fields[old_name]
        if config.get("skip_empty_fields", True) and (value is None or str(value).strip() == ""):
            continue
        fill_field(scope, new_fields[new_name], value, item.get("type"))

    upload_photos(scope, new_sel, record.get("photos", []))

    save_record = new_sel.get("save_record_button")
    if save_record:
        scope.locator(save_record).first.click()
        wait_on_scope(scope, int(new_sel.get("after_save_record_wait_ms", 1000)))


def submit_new_flat(new_page: Page, config: dict[str, Any]) -> None:
    new = app_config(config, "new")
    new_sel = selectors(new)
    scope = app_scope(new_page, new)
    submit = new_sel.get("submit_button")
    if submit:
        scope.locator(submit).first.click()
        new_page.wait_for_timeout(int(new_sel.get("after_submit_wait_ms", 2000)))


def migrate_flat(
    context: BrowserContext,
    old_page: Page,
    new_page: Page,
    config: dict[str, Any],
    flat_id: str,
    dry_run: bool,
    use_cache: bool = False,
) -> dict[str, Any]:
    print(f"\nFlat {flat_key(flat_id)}")
    started = time.time()
    result: dict[str, Any] = {"flat_id": flat_key(flat_id), "flat_context": flat_template_context(flat_id), "status": "started", "records": []}

    records = get_cached_records(config, flat_id) if use_cache else None
    if records is not None:
        print(f"  Using cached old data/photos for {flat_key(flat_id)}")
    else:
        print("  Collecting old data/photos...")
        records = collect_old_records(context, old_page, config, flat_id)
        save_old_cache(config, flat_id, records)
    result["records"] = records
    print(f"  Old records: {len(records)} | photos: {sum(len(r.get('photos', [])) for r in records)}")

    if dry_run:
        result["status"] = "dry_run_collected"
        result["seconds"] = round(time.time() - started, 2)
        return result

    new = app_config(config, "new")
    print("  Writing into new app...")
    navigate_to_flat(new_page, new, flat_id, "new app")
    for record in records:
        fill_new_record(new_page, config, record)
    submit_new_flat(new_page, config)

    result["status"] = "migrated"
    result["seconds"] = round(time.time() - started, 2)
    return result


def migrate_in_context(
    context: BrowserContext,
    config: dict[str, Any],
    flat_ids: list[Any],
    dry_run: bool,
    limit: int | None,
    old_page: Any | None = None,
    new_page: Any | None = None,
    use_cache: bool = False,
) -> None:
    old_page = old_page or context.new_page()
    new_page = new_page or context.new_page()

    if not flat_ids and config.get("auto_detect_flat_ids", False):
        flat_ids = auto_detect_flat_ids(context, config, old_page)

    flat_ids = filter_start_from_flat(flat_ids, config)

    if limit is not None:
        flat_ids = flat_ids[:limit]
    if not flat_ids:
        raise ConfigError("No flat IDs to migrate")

    results: list[dict[str, Any]] = []
    wd = work_dir(config)
    wd.mkdir(parents=True, exist_ok=True)

    for flat_id in flat_ids:
        try:
            result = migrate_flat(context, old_page, new_page, config, flat_id, dry_run, use_cache=use_cache)
        except Exception as exc:
            result = {"flat_id": flat_key(flat_id), "flat_context": flat_template_context(flat_id), "status": "failed", "error": repr(exc)}
            print(f"  FAILED: {exc}")
        results.append(result)
        save_json(wd / "migration-results.json", results)

    print()
    print(f"Results written to {wd / 'migration-results.json'}")


def migrate(config: dict[str, Any], flat_ids: list[str], dry_run: bool, limit: int | None, use_cache: bool = False) -> None:
    sync_playwright = require_playwright()
    with sync_playwright() as p:
        context = launch_context(p, config)
        try:
            migrate_in_context(context, config, flat_ids, dry_run, limit, use_cache=use_cache)
        finally:
            context.close()


def login_then_migrate(config: dict[str, Any], flat_ids: list[str], dry_run: bool, limit: int | None, use_cache: bool = False) -> None:
    sync_playwright = require_playwright()
    with sync_playwright() as p:
        context = launch_context(p, config)
        try:
            old_page, new_page = wait_for_manual_login(context, config)
            migrate_in_context(context, config, flat_ids, dry_run, limit, old_page=old_page, new_page=new_page, use_cache=use_cache)
        finally:
            context.close()


def inspect_candidates(scope: Any) -> list[dict[str, Any]]:
    script = """(root) => {
            function cssPath(el) {
                if (el.id) return '#' + CSS.escape(el.id);
                const testAttrs = ['name', 'data-testid', 'data-test', 'aria-label', 'placeholder'];
                for (const attr of testAttrs) {
                    const val = el.getAttribute(attr);
                    if (val) return `${el.tagName.toLowerCase()}[${attr}="${CSS.escape(val)}"]`;
                }
                const parts = [];
                let node = el;
                while (node && node.nodeType === Node.ELEMENT_NODE && parts.length < 5) {
                    let part = node.tagName.toLowerCase();
                    const parent = node.parentElement;
                    if (parent) {
                        const same = Array.from(parent.children).filter(x => x.tagName === node.tagName);
                        if (same.length > 1) part += `:nth-of-type(${same.indexOf(node) + 1})`;
                    }
                    parts.unshift(part);
                    node = parent;
                }
                return parts.join(' > ');
            }
            function labelFor(el) {
                if (el.id) {
                    const label = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                    if (label) return label.innerText.trim();
                }
                const aria = el.getAttribute('aria-label');
                if (aria) return aria;
                const placeholder = el.getAttribute('placeholder');
                if (placeholder) return placeholder;
                const parentLabel = el.closest('label');
                if (parentLabel) return parentLabel.innerText.trim();
                return '';
            }
            return Array.from(root.querySelectorAll('input, textarea, select, button, a, img, table, th, td'))
                .slice(0, 300)
                .map((el) => ({
                    tag: el.tagName.toLowerCase(),
                    type: el.getAttribute('type') || '',
                    text: (el.innerText || el.alt || '').trim().slice(0, 80),
                    label: labelFor(el).slice(0, 80),
                    href: el.getAttribute('href') || '',
                    src: el.getAttribute('src') || '',
                    selector: cssPath(el),
                }));
        }"""
    if hasattr(scope, "evaluate"):
        return scope.evaluate(script.replace("(root)", "()").replace("root.querySelectorAll", "document.querySelectorAll"))
    body = scope.locator("body").first
    body.wait_for(state="attached")
    return body.evaluate(script)


def inspect_app(config: dict[str, Any], app_name: str) -> None:
    app = app_config(config, app_name)
    url = app.get("start_url") or app.get("base_url") or app.get("login_url")
    sync_playwright = require_playwright()
    with sync_playwright() as p:
        context = launch_context(p, config)
        page = context.new_page()
        goto(page, url, f"{app_name} app")
        input("Navigate to the exact page/form you want to inspect, then press Enter here...")
        rows = inspect_candidates(app_scope(page, app))
        output = work_dir(config) / f"{app_name}-selector-candidates.json"
        save_json(output, rows)
        context.close()
    print(f"Selector candidates written to {output}")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Migrate snag records and photos between web apps.")
    parser.add_argument("--config", default="snag_config.json", help="Path to snag_config.json")
    parser.add_argument("--login", action="store_true", help="Open both sites and save manual login session")
    parser.add_argument("--migrate", action="store_true", help="Run migration")
    parser.add_argument("--dry-run", action="store_true", help="Collect old data/photos without writing to new app")
    parser.add_argument("--use-cache", action="store_true", help="Use old data/photos saved by a previous dry run instead of fetching old app again")
    parser.add_argument("--inspect", choices=["old", "new"], help="Open an app and write selector candidates")
    parser.add_argument("--flat", action="append", default=[], help="Flat ID to migrate. Can be repeated.")
    parser.add_argument("--limit", type=int, help="Only process the first N flats")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = Path.cwd() / config_path
    config = load_json(config_path)

    try:
        will_migrate = args.migrate or args.dry_run
        if args.login and will_migrate:
            flat_ids = load_flat_ids(config, args.flat)
            login_then_migrate(config, flat_ids, dry_run=args.dry_run, limit=args.limit, use_cache=args.use_cache)
            return 0

        if args.login:
            do_login(config)
        if args.inspect:
            inspect_app(config, args.inspect)
        if will_migrate:
            flat_ids = load_flat_ids(config, args.flat)
            migrate(config, flat_ids, dry_run=args.dry_run, limit=args.limit, use_cache=args.use_cache)
        if not (args.login or args.inspect or will_migrate):
            print("Nothing to do. Use --login, --inspect, --dry-run, or --migrate.")
            return 2
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
