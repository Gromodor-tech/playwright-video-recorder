"""Deterministic address-entry scenario and suggestion-list detector (Internship Task 5).

The QWFV Chrome extension adds autocomplete (a suggestion list under an input) and autofill (the city
fills itself after the postcode) to the Magento checkout address form. This module drives that form the
way a person would, so the screen recording shows it:

1. country = Deutschland,
2. click the postcode field and type the postcode,
3. check whether the city was autofilled,
4. if not: type the city letter by letter (500-700 ms after every letter), look at the suggestion list
   after each letter and pick the city with a real mouse click,
5. the same for the street,
6. append " " + house number after the street (or fill a separate house-number field).
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

ADDRESS_COLUMNS = ("postcode", "city", "street", "house_no")

COUNTRY_LABELS = ("Deutschland", "Germany")
COUNTRY_VALUE = "DE"

PAUSE_MIN_SEC = 0.5
PAUSE_MAX_SEC = 0.7

DEFAULT_SUGGESTION_SELECTORS = (
    ".q-autocomplete-suggestion",
    '[class*="q-autocomplete"] [class*="suggestion"]',
    '[role="option"]',
    '[role="listbox"] li',
    '[role="listbox"] > *',
    "ul.ui-autocomplete li",
    ".ui-menu-item",
    ".autocomplete-suggestion",
    '[class*="suggest" i] li',
    '[class*="autocomplete" i] li',
    '[class*="dropdown" i] li',
)


def _env_list(name: str, default: tuple[str, ...]) -> list[str]:
    raw = os.getenv(name, "")
    items = [part.strip() for part in raw.split("||") if part.strip()]
    return items or list(default)


SUGGESTION_SELECTORS: list[str] = _env_list("QWFV_SUGGESTION_SELECTOR", DEFAULT_SUGGESTION_SELECTORS)

FIELD_SELECTORS: dict[str, list[str]] = {
    "country": [
        'select[name="country_id"]',
        "select#country",
        'select[name*="country" i]',
        'select[autocomplete*="country" i]',
    ],
    "postcode": [
        'input[name="postcode"]',
        'input[name*="postcode" i]',
        'input[autocomplete="postal-code"]',
        'input[name*="zip" i]',
    ],
    "city": [
        'input[name="city"]',
        'input[name*="city" i]',
        'input[autocomplete="address-level2"]',
    ],
    "street": [
        'input[name="street[0]"]',
        'input[name="street"]',
        'input[autocomplete="address-line1"]',
        'input[autocomplete="street-address"]',
    ],
    "house_no": [
        'input[name="house_number"]',
        'input[name="housenumber"]',
        'input[name="house_no"]',
        'input[name="hausnummer"]',
        'input[name*="hausnummer" i]:not([name*="add" i]):not([name*="zusatz" i])',
    ],
}

FIELD_HINTS: dict[str, str] = {
    "postcode": r"postleitzahl|\bplz\b|postcode|\bzip\b",
    "city": r"\b(stadt|ort|city)\b",
    "street": r"\b(stra(ß|ss)e|street)\b",
    "house_no": r"^(?!.*(addi|zusatz)).*(hausnummer|house\s*-?\s*number|hausnr)",
}


def pause_seconds(rng: Any = random) -> float:
    """500-700 ms pause after every typed letter."""
    return rng.uniform(PAUSE_MIN_SEC, PAUSE_MAX_SEC)


def normalize(text: Any) -> str:
    """Lower-case (casefold: 'Straße' == 'Strasse'), collapse whitespace, trim."""
    value = unicodedata.normalize("NFKC", fix_broken_eszett(text or "")).casefold()
    return re.sub(r"\s+", " ", value).strip()


def _street_variants(norm: str) -> list[str]:
    variants = [norm]
    expanded = re.sub(r"str\.?(?=\s|$)", "strasse", norm)
    if expanded != norm:
        variants.append(expanded)
    for variant in list(variants):
        without_number = re.sub(r"\s+\d+\s?[a-z]?$", "", variant)
        if without_number and without_number != variant:
            variants.append(without_number)
    return variants


def option_segments(text: Any) -> list[str]:
    raw = str(text or "")
    parts = [raw] + re.split(r"[\n\r,;|]+|\s[-\u2013\u2014]\s", raw)
    out: list[str] = []
    for part in parts:
        norm = normalize(part)
        if not norm:
            continue
        without_postcode = re.sub(r"^\d{4,5}\s+", "", norm)
        for candidate in (norm, without_postcode):
            if candidate:
                out.extend(_street_variants(candidate))
    return list(dict.fromkeys(out))


def match_option(texts: list[str], target: str) -> int | None:
    """Index of the suggestion whose text equals the target (case-insensitive, trimmed)."""
    wanted = normalize(target)
    if not wanted:
        return None
    for index, text in enumerate(texts):
        if normalize(text) == wanted:
            return index
    for index, text in enumerate(texts):
        if wanted in option_segments(text):
            return index
    return None


def house_number_suffix(current_value: str, house_no: str) -> str:
    number = (house_no or "").strip()
    if not number or normalize(current_value).endswith(normalize(number)):
        return ""
    return number if current_value.endswith((" ", "\u00a0")) else " " + number


def compose_street_line(street: str, house_no: str) -> str:
    return f"{(street or '').strip()} {(house_no or '').strip()}".strip()


def fix_broken_eszett(text: Any) -> str:
    s = _clean(text)
    if not s:
        return ""
    return re.sub(r"(?<=[A-Za-z\u00c0-\u024f])\?(?=[A-Za-z\u00c0-\u024f]|$)", "ß", s)


def _clean(value: Any) -> str:
    return "" if value is None else str(value).strip()


def missing_address_fields(row: dict[str, Any]) -> list[str]:
    return [col for col in ADDRESS_COLUMNS if not _clean(row.get(col))]


def address_complete(row: dict[str, Any]) -> bool:
    return not missing_address_fields(row)


_PLACEHOLDER_CHARS = re.compile(r"[<>{}\[\]«»]")
_LETTER = re.compile(r"[A-Za-z\u00c0-\u024f]")


def address_problems(address: dict[str, str]) -> list[str]:
    problems: list[str] = []
    postcode = _clean(address.get("postcode"))
    if not re.fullmatch(r"\d{5}", postcode):
        problems.append(f"postcode {postcode!r} is not a 5-digit German postcode")
    for key in ("city", "street"):
        value = _clean(address.get(key))
        if not _LETTER.search(value) or _PLACEHOLDER_CHARS.search(value):
            problems.append(f"{key} {value!r} does not look like a real {key} name")
    house_no = _clean(address.get("house_no"))
    if not re.search(r"\d", house_no) or _PLACEHOLDER_CHARS.search(house_no):
        problems.append(f"house number {house_no!r} does not look like a house number")
    return problems


def extract_address_from_raw(raw_json: Any) -> dict[str, str]:
    data: Any = raw_json
    if isinstance(data, (str, bytes)):
        try:
            data = json.loads(data)
        except (ValueError, TypeError):
            return {}
    if not isinstance(data, dict):
        return {}
    postal = data.get("postal_address")
    if not isinstance(postal, dict):
        return {}
    result: dict[str, str] = {}
    for key in (*ADDRESS_COLUMNS, "country"):
        value = _clean(postal.get(key))
        if value:
            result[key] = value
    return result


def merge_address(row: dict[str, Any], extracted: dict[str, str]) -> dict[str, str]:
    updates: dict[str, str] = {}
    for col in ADDRESS_COLUMNS:
        if not _clean(row.get(col)) and _clean(extracted.get(col)):
            updates[col] = _clean(extracted.get(col))
    return updates


def resolve_extension_dir(path: str | Path) -> Path:
    base = Path(path).expanduser().resolve()
    if (base / "manifest.json").is_file():
        return base
    if base.is_dir():
        for child in sorted(base.iterdir()):
            if child.is_dir() and (child / "manifest.json").is_file():
                return child
    raise FileNotFoundError(
        f"No manifest.json found in {base} (unzip the QWFV extension there, see README)"
    )


@dataclass
class TypeOutcome:
    selected: bool
    letters_typed: int


async def type_until_suggested(
    text: str,
    *,
    type_char: Callable[[str], Awaitable[Any]],
    find_option: Callable[[], Awaitable[Any]],
    click_option: Callable[[Any], Awaitable[Any]],
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    pause: Callable[[], float] = pause_seconds,
) -> TypeOutcome:
    typed = 0
    for char in text:
        await type_char(char)
        typed += 1
        await sleep(pause())
        option = await find_option()
        if option is not None:
            clicked_ok = await click_option(option)
            if clicked_ok is not False:
                return TypeOutcome(selected=True, letters_typed=typed)
    return TypeOutcome(selected=False, letters_typed=typed)


async def wait_for_autofill(
    read_value: Callable[[], Awaitable[str]],
    *,
    timeout: float = 3.0,
    tick: float = 0.3,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> str:
    waited = 0.0
    while True:
        value = _clean(await read_value())
        if value:
            return value
        if waited >= timeout:
            return ""
        await sleep(tick)
        waited += tick


COLLECT_JS = """
({selectors, generic}) => {
  document.querySelectorAll('[data-qwfv-idx]').forEach(e => e.removeAttribute('data-qwfv-idx'));
  const geometry = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return null;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || parseFloat(cs.opacity) === 0) return null;
    return r;
  };
  let nodes = [];
  if (generic) {
    nodes = Array.from(document.querySelectorAll('body *')).filter(e => e.children.length === 0);
  } else {
    for (const sel of selectors) {
      try { nodes.push(...document.querySelectorAll(sel)); } catch (e) {}
    }
  }
  const seen = new Set();
  const out = [];
  for (const el of nodes) {
    if (seen.has(el) || out.length >= 300) continue;
    seen.add(el);
    const text = (el.innerText || el.textContent || '').trim();
    if (!text || text.length > 200) continue;
    const r = geometry(el);
    if (!r) continue;
    const idx = out.length;
    el.setAttribute('data-qwfv-idx', String(idx));
    out.push({idx, text, left: r.left, top: r.top, right: r.right, bottom: r.bottom});
  }
  return out;
}
"""

CURSOR_JS = """
(() => {
  if (window.__qwfvCursor) return;
  window.__qwfvCursor = true;
  const dot = document.createElement('div');
  dot.style.cssText = 'position:fixed;z-index:2147483647;pointer-events:none;width:18px;height:18px;' +
    'margin:-9px 0 0 -9px;border:3px solid #e11;border-radius:50%;background:rgba(255,0,0,.25);left:-50px;top:-50px';
  document.documentElement.appendChild(dot);
  addEventListener('mousemove', e => { dot.style.left = e.clientX + 'px'; dot.style.top = e.clientY + 'px'; }, true);
  addEventListener('mousedown', e => {
    const ring = document.createElement('div');
    ring.style.cssText = 'position:fixed;z-index:2147483646;pointer-events:none;width:10px;height:10px;' +
      'margin:-5px 0 0 -5px;border:3px solid #e11;border-radius:50%;opacity:.9;transition:all .5s ease-out;' +
      'left:' + e.clientX + 'px;top:' + e.clientY + 'px';
    document.documentElement.appendChild(ring);
    requestAnimationFrame(() => { ring.style.width = '46px'; ring.style.height = '46px';
      ring.style.margin = '-23px 0 0 -23px'; ring.style.opacity = '0'; });
    setTimeout(() => ring.remove(), 650);
  }, true);
})();
"""

DEBUG_JS = """
() => {
  const named = /autocomplete|suggest|dropdown|dialog|popup|listbox|qwfv|qaddress|(^|\\s)q-/i;
  const camel = /(^|\\s)q[A-Z]/;
  const all = Array.from(document.querySelectorAll('body *'));
  const matches = [];
  for (const el of all) {
    const cls = typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '');
    const id = el.id || '';
    const role = el.getAttribute('role') || '';
    if (!(named.test(cls) || named.test(id) || camel.test(cls) || role === 'option' || role === 'listbox')) continue;
    const r = el.getBoundingClientRect();
    matches.push({tag: el.tagName, id, cls: cls.slice(0, 120), role,
      visible: r.width > 1 && r.height > 1,
      text: (el.innerText || '').trim().slice(0, 160),
      rect: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)]});
    if (matches.length >= 80) break;
  }
  const active = document.activeElement;
  return {
    url: location.href,
    activeElement: active ? (active.name || active.id || active.tagName) : '',
    iframes: Array.from(document.querySelectorAll('iframe')).map(f => f.src || f.name || ''),
    shadowHosts: all.filter(e => e.shadowRoot).map(e => e.tagName.toLowerCase()),
    matches,
  };
}
"""


async def dump_debug(page: Any, input_locator: Any, label: str, debug_dir: Any, company: str) -> None:
    folder = Path(debug_dir)
    folder.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{company}_{label}").strip("_")
    info: dict[str, Any] = {"label": label}
    try:
        info["dom"] = await page.evaluate(DEBUG_JS)
    except Exception as exc:
        info["dom_error"] = str(exc)
    try:
        info["input_box"] = await input_locator.bounding_box()
        info["input_value"] = await input_locator.input_value()
    except Exception as exc:
        info["input_error"] = str(exc)
    try:
        info["frames"] = [frame.url for frame in page.frames]
        await page.screenshot(path=str(folder / f"{stem}.png"))
    except Exception as exc:
        info["screenshot_error"] = str(exc)
    (folder / f"{stem}.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), encoding="utf-8")


def _with_debug(find: Callable[[], Awaitable[Any]], label: str, counts: set[int], debug: Any) -> Callable[[], Awaitable[Any]]:
    state = {"n": 0}

    async def wrapped() -> Any:
        state["n"] += 1
        if debug is not None and state["n"] in counts:
            await debug(f"{label}_letter{state['n']}")
        return await find()

    return wrapped


async def first_visible(locator: Any) -> Any | None:
    try:
        count = await locator.count()
    except Exception:
        return None
    for index in range(min(count, 12)):
        item = locator.nth(index)
        try:
            if await item.is_visible():
                return item
        except Exception:
            continue
    return None


async def find_field(page: Any, kind: str) -> Any | None:
    for selector in FIELD_SELECTORS.get(kind, []):
        found = await first_visible(page.locator(selector))
        if found is not None:
            return found
    hint = FIELD_HINTS.get(kind)
    if hint:
        pattern = re.compile(hint, re.IGNORECASE)
        for factory in (page.get_by_placeholder, page.get_by_label):
            try:
                found = await first_visible(factory(pattern))
            except Exception:
                found = None
            if found is not None:
                return found
    return None


async def wait_for_field(
    page: Any, kind: str, *, timeout: float = 30.0, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
) -> Any | None:
    waited = 0.0
    while True:
        found = await find_field(page, kind)
        if found is not None:
            return found
        if waited >= timeout:
            return None
        await sleep(0.4)
        waited += 0.4


def filter_near(items: list[dict[str, Any]], box: dict[str, float], max_gap: float = 500.0) -> list[dict[str, Any]]:
    left, right = box["x"], box["x"] + box["width"]
    top, bottom = box["y"], box["y"] + box["height"]
    near = []
    for item in items:
        overlaps = item["left"] < right and item["right"] > left
        in_range = top - 10 <= item["top"] <= bottom + max_gap
        if overlaps and in_range:
            near.append(item)
    return near


async def collect_options(page: Any, *, generic: bool, selectors: list[str]) -> list[dict[str, Any]]:
    try:
        result = await page.evaluate(COLLECT_JS, {"selectors": list(selectors), "generic": generic})
    except Exception:
        return []
    return result if isinstance(result, list) else []


async def find_suggestion(
    page: Any,
    input_locator: Any,
    target: str,
    selectors: list[str],
    *,
    allow_generic: bool = False,
) -> dict[str, Any] | None:
    try:
        box = await input_locator.bounding_box()
    except Exception:
        box = None
    if not box:
        return None
    modes = (False, True) if allow_generic else (False,)
    for generic in modes:
        items = filter_near(await collect_options(page, generic=generic, selectors=selectors), box)
        index = match_option([item["text"] for item in items], target)
        if index is not None:
            return items[index]
    return None


async def click_suggestion(page: Any, item: dict[str, Any], input_locator: Any = None) -> bool:
    before_val = ""
    if input_locator is not None:
        try:
            before_val = _clean(await input_locator.input_value())
        except Exception:
            before_val = ""

    modal_close = page.locator('.modal-popup._show .action-close, [role="dialog"] .action-close').first
    try:
        if await modal_close.count() > 0 and await modal_close.is_visible():
            await modal_close.click(timeout=1500)
            await asyncio.sleep(0.15)
    except Exception:
        pass

    raw = page.locator(f'[data-qwfv-idx="{item["idx"]}"]').first
    loaders = page.locator('.loading-mask, [data-role="loader"]')
    for _ in range(20):
        try:
            if await loaders.count() == 0 or not await loaders.first.is_visible():
                break
        except Exception:
            break
        await asyncio.sleep(0.15)

    container = raw.locator(
        'xpath=ancestor-or-self::*[contains(@class, "q-autocomplete-suggestion") or @role="option" or @role="listitem" or self::li][1]'
    )
    target = container if await container.count() > 0 else raw

    try:
        await target.scroll_into_view_if_needed(timeout=2000)
        await asyncio.sleep(0.1)
    except Exception:
        pass

    box = await target.bounding_box()
    try:
        await target.click(timeout=2500)
    except Exception:
        if box:
            cx = box["x"] + box["width"] / 2
            cy = box["y"] + box["height"] / 2
            await page.mouse.move(cx, cy)
            await asyncio.sleep(0.05)
            await page.mouse.down()
            await asyncio.sleep(0.05)
            await page.mouse.up()
        else:
            await target.click(force=True, timeout=2500)

    await asyncio.sleep(0.25)

    if input_locator is not None:
        try:
            after_val = _clean(await input_locator.input_value())
            if after_val and after_val != before_val:
                return True
        except Exception:
            pass

    if box:
        cx = box["x"] + box["width"] / 2
        cy = box["y"] + box["height"] / 2
        await page.mouse.click(cx, cy)
        await asyncio.sleep(0.2)

    if input_locator is not None:
        try:
            after_val = _clean(await input_locator.input_value())
            return bool(after_val and after_val != before_val)
        except Exception:
            return False
    return True


async def set_country(
    page: Any,
    labels: tuple[str, ...] = COUNTRY_LABELS,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> tuple[bool, str]:
    select = await find_field(page, "country")
    if select is None:
        selects = page.locator("select")
        for index in range(min(await selects.count(), 15)):
            candidate = selects.nth(index)
            try:
                if not await candidate.is_visible():
                    continue
                texts = await candidate.evaluate("e => Array.from(e.options).map(o => o.text)")
            except Exception:
                continue
            if any(normalize(t) in {normalize(label) for label in labels} for t in texts):
                select = candidate
                break
    if select is None:
        return False, ""

    try:
        await select.hover()
    except Exception:
        pass

    async def current() -> tuple[str, str]:
        value = _clean(await select.input_value())
        text = _clean(await select.evaluate("e => (e.options[e.selectedIndex] || {}).text || ''"))
        return value, text

    def is_germany(value: str, text: str) -> bool:
        return value.upper() == COUNTRY_VALUE or normalize(text) in {normalize(label) for label in labels}

    value, text = await current()
    if not is_germany(value, text):
        selected = False
        for label in labels:
            try:
                await select.select_option(label=label)
                selected = True
                break
            except Exception:
                continue
        if not selected:
            try:
                await select.select_option(value=COUNTRY_VALUE)
            except Exception:
                return False, text or value
        await sleep(0.8)
        value, text = await current()
    return is_germany(value, text), text or value


async def show_result(
    page: Any, hold: float = 5.0, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
) -> None:
    targets = [loc for loc in [await find_field(page, "city"), await find_field(page, "street")] if loc is not None]
    if not targets or hold <= 0:
        await sleep(max(hold, 0))
        return
    per_field = hold / len(targets)
    for locator in targets:
        try:
            await locator.evaluate("e => e.scrollIntoView({block: 'center', behavior: 'smooth'})")
        except Exception:
            pass
        await sleep(per_field)


async def _need_field(page: Any, kind: str) -> Any:
    field = await find_field(page, kind)
    if field is None:
        raise RuntimeError(f"address form field not found: {kind}")
    return field


async def run_address_entry(
    page: Any,
    address: dict[str, str],
    *,
    log: Callable[[str], Any] = print,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    selectors: list[str] | None = None,
    debug: Callable[[str, Any], Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """The core scenario. Never submits the order and never touches e-mail / name / phone."""
    options = list(selectors or SUGGESTION_SELECTORS)
    address = {k: fix_broken_eszett(v) for k, v in address.items()}
    outcome: dict[str, Any] = {
        "country_set": False,
        "country_value": "",
        "postcode_typed": False,
        "city_autofilled": False,
        "city_autofill_value": "",
        "city_selected": None,
        "city_letters_typed": 0,
        "street_suggested": False,
        "street_letters_typed": 0,
        "house_no_mode": None,
        "final": {},
        "error": None,
    }
    try:
        outcome["country_set"], outcome["country_value"] = await set_country(page, sleep=sleep)
        log(f"  country: {outcome['country_value']!r} confirmed={outcome['country_set']}")
        if not outcome["country_set"]:
            raise RuntimeError("could not set the country to Deutschland")

        postcode = await _need_field(page, "postcode")
        await postcode.click()
        if _clean(await postcode.input_value()):
            await postcode.fill("")
        await postcode.press_sequentially(address["postcode"], delay=90)
        outcome["postcode_typed"] = True

        city = await _need_field(page, "city")
        seen = await wait_for_autofill(city.input_value, sleep=sleep)
        if not seen:
            await postcode.press("Tab")
            seen = await wait_for_autofill(city.input_value, timeout=2.0, sleep=sleep)
        if debug is not None:
            await debug("after_postcode", city)
        if seen and match_option([seen], address["city"]) is not None:
            outcome["city_autofilled"] = True
            log(f"  city autofilled: {seen!r}")
        else:
            if seen:
                outcome["city_autofill_value"] = seen
                log(f"  city autofilled with a different value {seen!r}, retyping")
            await city.click()
            if seen:
                await city.fill("")

            async def _type_city_char(ch: str) -> None:
                try:
                    await city.evaluate(
                        "e => { if (typeof e.setSelectionRange === 'function') { const n = (e.value || '').length; e.setSelectionRange(n, n); } }"
                    )
                except Exception:
                    pass
                await page.keyboard.insert_text(ch)

            result = await type_until_suggested(
                address["city"],
                type_char=_type_city_char,
                find_option=_with_debug(
                    lambda: find_suggestion(page, city, address["city"], options, allow_generic=False),
                    "city", {1, 2, 3, 5, 8}, (lambda label: debug(label, city)) if debug else None,
                ),
                click_option=lambda item: click_suggestion(page, item, city),
                sleep=sleep,
            )
            outcome["city_selected"] = result.selected
            outcome["city_letters_typed"] = result.letters_typed
            log(f"  city typed {result.letters_typed} letters, selected={result.selected}")

        street = await _need_field(page, "street")
        await street.click()

        async def _type_street_char(ch: str) -> None:
            try:
                await street.evaluate(
                    "e => { if (typeof e.setSelectionRange === 'function') { const n = (e.value || '').length; e.setSelectionRange(n, n); } }"
                )
            except Exception:
                pass
            await page.keyboard.insert_text(ch)

        result = await type_until_suggested(
            address["street"],
            type_char=_type_street_char,
            find_option=_with_debug(
                lambda: find_suggestion(page, street, address["street"], options, allow_generic=False),
                "street", {1, 2, 3, 5, 8, 10, 11}, (lambda label: debug(label, street)) if debug else None,
            ),
            click_option=lambda item: click_suggestion(page, item, street),
            sleep=sleep,
        )
        outcome["street_suggested"] = result.selected
        outcome["street_letters_typed"] = result.letters_typed
        log(f"  street typed {result.letters_typed} letters, suggested={result.selected}")

        clean_street = _clean(address["street"])
        cur_street = _clean(await street.input_value())
        if not result.selected or not cur_street:
            if clean_street:
                await street.click()
                await street.fill(clean_street)
                await street.evaluate(
                    "e => { e.dispatchEvent(new Event('input', {bubbles:true})); e.dispatchEvent(new Event('change', {bubbles:true})); }"
                )

        house_field = await find_field(page, "house_no")
        clean_house = _clean(address["house_no"])
        if house_field is not None:
            await house_field.click()
            await house_field.fill(clean_house)
            await house_field.evaluate(
                "e => { e.dispatchEvent(new Event('input', {bubbles:true})); e.dispatchEvent(new Event('change', {bubbles:true})); }"
            )
            outcome["house_no_mode"] = "separate_field"
        else:
            cur_street = _clean(await street.input_value())
            suffix = house_number_suffix(cur_street, clean_house)
            full_line = f"{cur_street}{suffix}".strip()
            if full_line and full_line != _clean(await street.input_value()):
                await street.click()
                await street.fill(full_line)
                await street.evaluate(
                    "e => { e.dispatchEvent(new Event('input', {bubbles:true})); e.dispatchEvent(new Event('change', {bubbles:true})); }"
                )
            outcome["house_no_mode"] = "appended"
        log(f"  house number: {outcome['house_no_mode']}")

        final_street = _clean(await street.input_value())
        outcome["final"] = {
            "postcode": _clean(await postcode.input_value()),
            "city": _clean(await city.input_value()),
            "street": final_street,
        }
        if house_field is not None:
            outcome["final"]["house_no"] = _clean(await house_field.input_value())
    except Exception as exc:
        outcome["error"] = f"{type(exc).__name__}: {exc}"
    return outcome

