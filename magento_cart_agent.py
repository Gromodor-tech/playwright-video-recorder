"""Magento Cart & Checkout Automation Agent (Browser-Use + Playwright + DeepSeek).

For every URL in a text file the script launches its own Playwright Chromium (exposed over CDP),
connects a Browser-Use agent to that same browser, lets the agent add a product to the cart and reach
the checkout address form, then independently re-reads the cart (ground truth) and screenshots the form.

Quick start:
    pip install -r requirements.txt
    python -m playwright install chromium      # or use --channel chrome|msedge
    cp .env.example .env                       # put DEEPSEEK_API_KEY into .env
    python magento_cart_agent.py --urls urls.txt

See README.md for all options.
"""

import argparse
import asyncio
import json
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv
from playwright.async_api import async_playwright

try:
    from browser_use import Agent, Browser, Tools
except ImportError as exc:
    raise RuntimeError(
        "Install browser-use==1.0.6 before running magento_cart_agent.py"
    ) from exc


# Current target URL; the cart tool reads localStorage only from pages of this host.
CURRENT_TARGET_URL: str = ""
# Hosts that answered a *document* navigation with HTTP 403 and "Server: cloudflare".
# Cleared before every URL.
CF_403_HEADER_HOSTS: set[str] = set()
# Extra hosts that belong to the current site, e.g. where the start URL redirected to
# (shop.de -> shop.com). Cleared before every URL.
ALIAS_HOSTS: set[str] = set()
# URL fragments that identify a checkout page (screenshot target).
CHECKOUT_KEYWORDS = ("checkout", "onepage", "kasse", "cassa", "caisse", "afrekenen", "bestell")
# Pages that already have the response monitor attached (avoid duplicate handlers).
_MONITORED_PAGES: set[int] = set()

# Navigation errors where running the agent makes no sense (site unreachable).
FATAL_NAV_ERRORS = (
    "ERR_NAME_NOT_RESOLVED",
    "ERR_CONNECTION_REFUSED",
    "ERR_ADDRESS_UNREACHABLE",
    "ERR_INTERNET_DISCONNECTED",
    "ERR_CERT",
    "ERR_SSL",
)

# Cloudflare challenge page titles in the languages the browser may be set to.
CHALLENGE_TITLES = (
    "just a moment",
    "attention required",
    "einen moment",
    "un instant",
    "один момент",
    "un momento",
)

PLATFORM_UNKNOWN = (None, "", "unknown", "Cloudflare-protected")


def normalize_url(url: str) -> str:
    cleaned = url.replace("\ufeff", "").strip()
    if not cleaned:
        return ""
    return cleaned if "://" in cleaned else f"https://{cleaned}"


def load_urls(urls_path: Path) -> list[str]:
    urls: list[str] = []
    for raw_line in urls_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.replace("\ufeff", "").strip()
        if not line or line.startswith("#"):
            continue
        normalized = normalize_url(line)
        if normalized:
            urls.append(normalized)
    return urls


def normalized_host(url_or_host: str) -> str:
    raw = url_or_host.strip().lower()
    if "://" in raw:
        raw = urlparse(raw).hostname or ""
    else:
        raw = raw.split("/")[0].split(":")[0]
    return raw.removeprefix("www.")


def _hosts_related(a: str, b: str) -> bool:
    return bool(a) and bool(b) and (a == b or a.endswith(f".{b}") or b.endswith(f".{a}"))


def register_alias(url: str) -> None:
    """Remember the host a page really ended up on (handles redirects to another domain)."""
    if not url or "://" not in url or url.startswith(("chrome:", "devtools:", "data:", "blob:")):
        return
    host = normalized_host(url)
    if host:
        ALIAS_HOSTS.add(host)


def host_matches(page_url: str, target_url: str) -> bool:
    if not page_url or page_url.startswith(("about:", "chrome:", "devtools:", "data:", "blob:")):
        return False
    try:
        p_host = normalized_host(page_url)
        t_host = normalized_host(target_url)
        if not p_host or not t_host:
            return False
        if _hosts_related(p_host, t_host):
            return True
        return any(_hosts_related(p_host, alias) for alias in ALIAS_HOSTS)
    except Exception:
        return False


def _attach_response_monitor(page: Any) -> None:
    """Remember hosts whose *document* response was a Cloudflare 403 (once per page)."""
    if id(page) in _MONITORED_PAGES:
        return
    _MONITORED_PAGES.add(id(page))

    def _on_response(response: Any) -> None:
        try:
            if getattr(response, "status", None) != 403:
                return
            request = getattr(response, "request", None)
            # Only the page itself counts; blocked images/trackers/APIs are not a blocked site.
            if request is None or getattr(request, "resource_type", "") != "document":
                return
            headers = getattr(response, "headers", {}) or {}
            if "cloudflare" in str(headers.get("server", "")).lower():
                host = normalized_host(getattr(response, "url", "") or "")
                if host:
                    CF_403_HEADER_HOSTS.add(host)
        except Exception:
            pass

    try:
        page.on("response", _on_response)
    except Exception:
        pass


def _has_cf_403_header(target_url: str) -> bool:
    hosts = {normalized_host(target_url)} | ALIAS_HOSTS
    return any(_hosts_related(h, t) for h in CF_403_HEADER_HOSTS for t in hosts)


def sanitize_filename_part(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("_") or "site"


async def wait_for_cdp(port: int, timeout_sec: float = 20.0) -> str:
    cdp_url = f"http://127.0.0.1:{port}"
    version_url = f"{cdp_url}/json/version"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_sec

    def _probe() -> bool:
        try:
            with urllib.request.urlopen(version_url, timeout=1.5) as resp:
                return resp.status == 200
        except (urllib.error.URLError, TimeoutError, OSError):
            return False

    while loop.time() < deadline:
        if await loop.run_in_executor(None, _probe):
            return cdp_url
        await asyncio.sleep(0.3)

    raise TimeoutError(f"CDP endpoint did not respond at {version_url} within {timeout_sec}s")


def build_llm(provider: str, model: str, api_key: str | None) -> Any:
    chosen = provider.lower()
    if chosen == "auto":
        if api_key or os.getenv("DEEPSEEK_API_KEY"):
            chosen = "deepseek"
        elif os.getenv("OPENAI_API_KEY"):
            chosen = "openai"
        elif os.getenv("ANTHROPIC_API_KEY"):
            chosen = "anthropic"
        elif os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY"):
            chosen = "google"
        else:
            chosen = "deepseek"

    if chosen == "deepseek":
        key = api_key or os.getenv("DEEPSEEK_API_KEY")
        if not key:
            raise RuntimeError(
                "DEEPSEEK_API_KEY is not set. Put it into .env (see .env.example) or pass --api-key."
            )
        os.environ["DEEPSEEK_API_KEY"] = key
        model_name = model or os.getenv("DEEPSEEK_MODEL", "deepseek-flash")
        # The "deepseek:<model>" string routes through pydantic-ai's DeepSeek provider, which
        # handles thinking mode (it rejects a forced tool_choice) correctly.
        return model_name if ":" in model_name else f"deepseek:{model_name}"

    if chosen == "openai":
        if api_key:
            os.environ["OPENAI_API_KEY"] = api_key
        return model or "openai:gpt-4o-mini"

    if chosen == "anthropic":
        if api_key:
            os.environ["ANTHROPIC_API_KEY"] = api_key
        return model or "anthropic:claude-3-5-sonnet-latest"

    if chosen == "google":
        if api_key:
            os.environ["GOOGLE_API_KEY"] = api_key
        return model or "google:gemini-2.0-flash"

    raise ValueError(f"Unsupported LLM provider: {provider}")


@asynccontextmanager
async def cdp_browser(cdp_url: str):
    """Connect to the shared browser over CDP. Closing only disconnects; the browser stays alive."""
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(cdp_url)
        try:
            yield browser
        finally:
            try:
                await browser.close()
            except Exception:
                pass
    finally:
        try:
            await pw.stop()
        except Exception:
            pass


def _empty_cart(reason: str, found: bool = False) -> dict[str, Any]:
    return {
        "found": found,
        "in_cart": False,
        "summary_count": 0,
        "items_count": 0,
        "subtotal_amount": None,
        "reason": reason,
    }


def normalize_cart(cache_found: bool, cart: Any) -> dict[str, Any]:
    """Turn the raw 'mage-cache-storage' data into the small JSON the model can act on."""
    if not cache_found:
        return _empty_cart("mage-cache-storage_not_found")
    if not isinstance(cart, dict):
        return _empty_cart("no_cart_object_in_mage-cache-storage", found=True)

    try:
        raw_summary = cart.get("summary_count")
        summary_count = int(float(raw_summary)) if raw_summary is not None else 0
    except (ValueError, TypeError):
        summary_count = 0

    items = cart.get("items")
    if isinstance(items, list):
        items_count = len(items)
    else:
        try:
            items_count = int(float(cart.get("items_count") or 0))
        except (ValueError, TypeError):
            items_count = 0

    subtotal = cart.get("subtotalAmount")
    if isinstance(subtotal, dict):
        subtotal = subtotal.get("value") if subtotal.get("value") is not None else subtotal.get("amount")

    return {
        "found": True,
        "in_cart": summary_count > 0 or items_count > 0,
        "summary_count": summary_count,
        "items_count": items_count,
        "subtotal_amount": subtotal,
    }


async def _inspect_page_cart(page: Any) -> dict[str, Any] | None:
    try:
        raw = await asyncio.wait_for(
            page.evaluate(
                """() => {
                    const raw = localStorage.getItem('mage-cache-storage');
                    if (raw == null) return { found: false };
                    let data = null;
                    try { data = JSON.parse(raw); } catch (_e) {}
                    return { found: true, cart: (data && data.cart) ? data.cart : null };
                }"""
            ),
            timeout=5.0,
        )
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    return normalize_cart(bool(raw.get("found")), raw.get("cart"))


async def read_magento_cart_over_cdp(cdp_url: str, target_url: str) -> dict[str, Any]:
    """Read the cart from tabs of the target host only (stale tabs of other sites are ignored)."""
    try:
        async with cdp_browser(cdp_url) as browser:
            pages = [
                page
                for ctx in browser.contexts
                for page in ctx.pages
                if not page.is_closed() and host_matches(page.url, target_url)
            ]
            if not pages:
                return _empty_cart("no_matching_page_for_current_host")

            best: dict[str, Any] | None = None
            for page in reversed(pages):
                inspected = await _inspect_page_cart(page)
                if inspected is None:
                    continue
                if inspected["in_cart"]:
                    return inspected
                if best is None or (inspected["found"] and not best["found"]):
                    best = inspected
            return best or _empty_cart("evaluate_failed")
    except Exception as exc:
        return _empty_cart(f"cdp_error: {exc}")


async def detect_cloudflare_and_platform(cdp_url: str, target_url: str) -> dict[str, Any]:
    """Collect Cloudflare markers and the shop platform from the current page of the target host.

    Returns {"page": [...hard markers...], "header_403": bool, "cookies": [...soft markers...],
             "platform": str | None}.
    Hard markers (challenge title/text/element) describe the page itself; the __cf_bm / cf_clearance
    cookies are only a soft hint, because any site behind Cloudflare sets them.
    """
    result: dict[str, Any] = {
        "page": [],
        "header_403": _has_cf_403_header(target_url),
        "cookies": [],
        "platform": None,
    }
    try:
        async with cdp_browser(cdp_url) as browser:
            target_page = None
            for ctx in browser.contexts:
                for page in reversed(ctx.pages):
                    if not page.is_closed() and host_matches(page.url, target_url):
                        target_page = page
                        break
                if target_page:
                    break
            if target_page is None:
                return result

            title = ""
            try:
                title = await asyncio.wait_for(target_page.title(), timeout=4.0)
            except Exception:
                pass

            try:
                cookies = await asyncio.wait_for(target_page.context.cookies([target_page.url]), timeout=4.0)
                names = {c.get("name", "") for c in cookies}
                result["cookies"] = [n for n in ("__cf_bm", "cf_clearance") if n in names]
            except Exception:
                pass

            signals: dict[str, Any] = {}
            try:
                signals = await asyncio.wait_for(
                    target_page.evaluate(
                        """() => {
                            const html = ((document.documentElement && document.documentElement.outerHTML) || '').toLowerCase();
                            const text = ((document.body && document.body.innerText) || '').toLowerCase();

                            let magentoStorage = false, shopifyStorage = false;
                            try {
                                magentoStorage = localStorage.getItem('mage-cache-storage') != null;
                                for (let i = 0; i < localStorage.length; i++) {
                                    if ((localStorage.key(i) || '').toLowerCase().startsWith('shopify:')) {
                                        shopifyStorage = true;
                                        break;
                                    }
                                }
                            } catch (_e) {}

                            // Challenge pages are tiny; long pages that merely contain these words are normal shops.
                            const shortPage = text.length < 3000;
                            // Language-independent: the challenge page loads Cloudflare's own scripts.
                            const challengeScript = shortPage && (
                                html.includes('challenges.cloudflare.com') || html.includes('_cf_chl_opt') ||
                                html.includes('cf-chl') || html.includes('/cdn-cgi/challenge-platform')
                            );
                            const challengeText = shortPage && (
                                text.includes('just a moment') || text.includes('attention required') ||
                                text.includes('checking your browser') || text.includes('verify you are human') ||
                                text.includes('einen moment') || text.includes('un instant') ||
                                text.includes('один момент') || text.includes('un momento')
                            );

                            const magentoStrong = magentoStorage || html.includes('x-magento-init') ||
                                html.includes('mage-cache-storage') || html.includes('mage/cookies') ||
                                html.includes('magento_ui') || html.includes('magento_theme');

                            let platform = 'unknown';
                            if (magentoStrong) platform = 'Magento';
                            else if (window.Shopify || shopifyStorage || html.includes('cdn.shopify.com') || html.includes('powered by shopify')) platform = 'Shopify';
                            else if (window.shopware || html.includes('shopware')) platform = 'Shopware';
                            else if (html.includes('/wp-content/') || html.includes('/wp-json/') || html.includes('woocommerce')) platform = 'WooCommerce';
                            else if (html.includes('jtl-')) platform = 'JTL';
                            else if (html.includes('checkout/cart')) platform = 'Magento';

                            return {
                                hasChallengeEl: Boolean(document.querySelector(
                                    '#challenge-form, #challenge-running, #challenge-stage, .cf-browser-verification, .cf-turnstile, iframe[src*="challenges.cloudflare.com"]'
                                )),
                                challengeText,
                                challengeScript,
                                has403Text: text.includes('403 forbidden') && text.includes('cloudflare'),
                                platform,
                            };
                        }"""
                    ),
                    timeout=5.0,
                )
            except Exception:
                signals = {}

            low_title = title.lower()
            if any(t in low_title for t in CHALLENGE_TITLES):
                result["page"].append("challenge_title")
            if signals.get("challengeText"):
                result["page"].append("challenge_text")
            if signals.get("challengeScript"):
                result["page"].append("challenge_script")
            if signals.get("hasChallengeEl"):
                result["page"].append("challenge_element")
            if signals.get("has403Text"):
                result["page"].append("http_403_cloudflare_text")
            result["platform"] = signals.get("platform") or "unknown"
    except Exception as exc:
        result["error"] = str(exc)
    return result


def cloudflare_marker_string(det: dict[str, Any]) -> str:
    markers = list(det.get("page", []))
    if det.get("header_403"):
        markers.append("http_403_server_cloudflare")
    if det.get("cookies"):
        markers.append("cookies:" + ",".join(det["cookies"]))
    return ";".join(markers)


def decide_cloudflare(det: dict[str, Any], in_cart: bool, agent_text: str | None) -> bool:
    """Is the site blocked by Cloudflare?

    * A verified cart always wins: a site we could shop on is not blocked.
    * Hard markers (challenge page / document 403 from Cloudflare) mean blocked.
    * Cookies alone are only a hint: blocked only if the platform stayed unknown and the agent itself
      reported a Cloudflare block.
    """
    if in_cart:
        return False
    if det.get("page") or det.get("header_403"):
        return True
    if det.get("cookies") and det.get("platform") in PLATFORM_UNKNOWN:
        text = (agent_text or "").lower()
        if re.search(r"blocked.{0,40}cloudflare|cloudflare.{0,40}block", text):
            return True
    return False


async def capture_checkout_screenshot(
    cdp_url: str,
    target_url: str,
    screenshot_dir: Path,
    index: int,
) -> str | None:
    """Screenshot the checkout page of the current host. Returns None if no checkout page is open."""
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    host = urlparse(target_url).hostname or f"site_{index}"
    out_path = screenshot_dir / f"{index:02d}_{sanitize_filename_part(host)}.png"

    try:
        async with cdp_browser(cdp_url) as browser:
            candidates = []
            for ctx in browser.contexts:
                for page in ctx.pages:
                    if page.is_closed() or not host_matches(page.url, target_url):
                        continue
                    url_l = (page.url or "").lower()
                    if any(k in url_l for k in CHECKOUT_KEYWORDS):
                        candidates.append(page)
            if not candidates:
                return None
            await asyncio.wait_for(candidates[-1].screenshot(path=str(out_path), full_page=False), timeout=10.0)
            return str(out_path)
    except Exception:
        return None


async def find_current_url(cdp_url: str, target_url: str) -> str | None:
    """URL of the open tab of the current site that matters most: a checkout tab if there is one."""
    try:
        async with cdp_browser(cdp_url) as browser:
            urls = [
                page.url
                for ctx in browser.contexts
                for page in ctx.pages
                if not page.is_closed() and host_matches(page.url, target_url)
            ]
    except Exception:
        return None
    for url in reversed(urls):
        if any(k in url.lower() for k in CHECKOUT_KEYWORDS):
            return url
    return urls[-1] if urls else None


def build_task_prompt(target_url: str) -> str:
    return f"""Open {target_url} and complete the following steps carefully. Do NOT assume anything about the site; inspect the live page.

1. Detect & inspect:
   - First determine whether Cloudflare is blocking or challenging the site ("Just a moment...", "Attention Required: Cloudflare", a CAPTCHA interstitial, a __cf_bm / cf_clearance cookie, an HTTP 403 challenge). If Cloudflare blocks you, report "blocked by Cloudflare" and finish immediately - do NOT retry in loops.
   - Determine the e-commerce platform: Magento vs Shopify / WooCommerce / Shopware / JTL / other.
   - Determine what kind of page you landed on (homepage, category/listing grid, product page, search/CMS/cart/error page).

2. Overlays:
   - Dismiss cookie banners, consent managers (Usercentrics, CookieFirst, eRecht24, ...), newsletter popups, age/region gates and chat widgets; any dismissal method is fine.
   - Prefer "Accept all" / "Alle akzeptieren" / "Alles akzeptieren" when available. Re-check after EVERY navigation, because overlays swallow clicks.
   - A hard CAPTCHA or a mandatory login wall that cannot be passed is a blocker: report it and finish.

3. Add to cart:
   - On a product page, click "Add to Cart" ("In den Warenkorb").
   - From a homepage, category grid or search page, open a product first, then add it.
   - Select any required options (size, color, variant, required fields) before adding.

4. Verify:
   - Call `verify_magento_cart` as a tool / function call, NOT as Python code.
   - Finish the add-to-cart part only after it returns in_cart: true.
   - If the shop is NOT Magento (Shopify, WooCommerce, Shopware, JTL, ...), it will legitimately return in_cart: false because there is no mage-cache-storage. Then report the detected platform and finish instead of fabricating a Magento cart.

5. Checkout:
   - Open the cart, click "Proceed to Checkout" / "Zur Kasse" / "Checkout" / "Kasse", and reach the step that shows the delivery / shipping address form (email, name, street, ZIP, city, country, phone).
   - CRITICAL: do NOT type anything into that form. Scroll it into view, leave the browser on that page, then finish with a short summary (platform, page type, whether the cart was verified).
"""


def parse_args() -> argparse.Namespace:
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("--env-file", default=".env")
    pre_args, _ = pre_parser.parse_known_args()
    if pre_args.env_file and Path(pre_args.env_file).exists():
        load_dotenv(pre_args.env_file)
    else:
        load_dotenv()

    default_stealth = os.getenv("MAGENTO_STEALTH_JS", "1") == "1"

    parser = argparse.ArgumentParser(description="Magento cart & checkout agent over CDP")
    parser.add_argument("--env-file", default=pre_args.env_file)
    parser.add_argument("--urls", default=os.getenv("MAGENTO_URLS", "urls.txt"))
    parser.add_argument("--llm", default=os.getenv("MAGENTO_LLM", "auto"), choices=["auto", "deepseek", "openai", "anthropic", "google"])
    parser.add_argument("--model", default=os.getenv("MAGENTO_MODEL", ""))
    parser.add_argument("--api-key", default=os.getenv("DEEPSEEK_API_KEY", ""))
    parser.add_argument("--cdp-port", type=int, default=int(os.getenv("MAGENTO_CDP_PORT", "9222")))
    parser.add_argument("--profile-dir", default=os.getenv("MAGENTO_PROFILE_DIR", ""))
    parser.add_argument("--channel", default=os.getenv("MAGENTO_CHANNEL", ""))
    parser.add_argument("--executable-path", default=os.getenv("MAGENTO_EXECUTABLE_PATH", ""))
    parser.add_argument("--headless", action="store_true", default=os.getenv("MAGENTO_HEADLESS", "0") == "1")
    parser.add_argument("--proxy", default=os.getenv("MAGENTO_PROXY", ""))
    parser.add_argument("--user-agent", default=os.getenv("MAGENTO_USER_AGENT", ""))
    parser.add_argument("--locale", default=os.getenv("MAGENTO_LOCALE", "de-DE"))
    parser.add_argument("--viewport-width", type=int, default=int(os.getenv("MAGENTO_VIEWPORT_WIDTH", "1280")))
    parser.add_argument("--viewport-height", type=int, default=int(os.getenv("MAGENTO_VIEWPORT_HEIGHT", "800")))
    parser.add_argument("--cookies", default=os.getenv("MAGENTO_COOKIES", ""))
    parser.add_argument("--stealth-js", dest="stealth_js", action="store_true", default=default_stealth)
    parser.add_argument("--no-stealth-js", dest="stealth_js", action="store_false")
    parser.add_argument("--max-steps", type=int, default=int(os.getenv("MAGENTO_MAX_STEPS", "35")))
    parser.add_argument("--timeout", type=int, default=int(os.getenv("MAGENTO_TIMEOUT", "240")))
    parser.add_argument("--stop-on-success", action="store_true", default=False)
    parser.add_argument("--screenshot-dir", default=os.getenv("MAGENTO_SCREENSHOT_DIR", "checkout_screenshots"))
    parser.add_argument("--output", default=os.getenv("MAGENTO_OUTPUT", "results.json"))
    return parser.parse_args()


async def run_pipeline(args: argparse.Namespace) -> list[dict[str, Any]]:
    global CURRENT_TARGET_URL

    urls = load_urls(Path(args.urls))
    if not urls:
        raise ValueError(f"No valid URLs found in {args.urls}")

    llm = build_llm(args.llm, args.model, args.api_key or None)

    temp_dir: str | None = None
    if args.profile_dir:
        user_data_dir = args.profile_dir
        Path(user_data_dir).mkdir(parents=True, exist_ok=True)
    else:
        temp_dir = tempfile.mkdtemp(prefix="pw_cdp_profile_")
        user_data_dir = temp_dir

    cdp_url = f"http://127.0.0.1:{args.cdp_port}"

    tools = Tools()

    @tools.action(
        "Verify the Magento shopping cart. Reads the 'mage-cache-storage' key from the current site's "
        "localStorage over CDP and returns JSON with 'in_cart', 'summary_count', 'items_count', 'subtotal_amount'. "
        "Call it after clicking 'Add to Cart' to confirm the item really landed in the cart."
    )
    async def verify_magento_cart() -> str:
        res = await read_magento_cart_over_cdp(cdp_url, CURRENT_TARGET_URL)
        return json.dumps(res, ensure_ascii=False)

    results: list[dict[str, Any]] = []

    pw = await async_playwright().start()
    launch_kwargs: dict[str, Any] = {
        "user_data_dir": user_data_dir,
        "headless": args.headless,
        "viewport": {"width": args.viewport_width, "height": args.viewport_height},
        "args": [
            f"--remote-debugging-port={args.cdp_port}",
            "--remote-allow-origins=*",
        ],
    }
    if args.channel:
        launch_kwargs["channel"] = args.channel
    if args.executable_path:
        launch_kwargs["executable_path"] = args.executable_path
    if args.proxy:
        launch_kwargs["proxy"] = {"server": args.proxy}
    if args.user_agent:
        launch_kwargs["user_agent"] = args.user_agent
    if args.locale:
        launch_kwargs["locale"] = args.locale

    context = await pw.chromium.launch_persistent_context(**launch_kwargs)
    bu_browser: Browser | None = None

    try:
        for existing_page in context.pages:
            _attach_response_monitor(existing_page)
        context.on("page", _attach_response_monitor)

        if args.stealth_js:
            await context.add_init_script(
                """
                Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                Object.defineProperty(navigator, 'languages', { get: () => ['de-DE', 'de', 'en-US', 'en'] });
                Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
                """
            )

        if args.cookies:
            cookies_path = Path(args.cookies)
            try:
                loaded_cookies = json.loads(cookies_path.read_text(encoding="utf-8"))
                if isinstance(loaded_cookies, list) and loaded_cookies:
                    await context.add_cookies(loaded_cookies)
            except Exception as exc:
                print(f"[warn] could not load cookies from {cookies_path}: {exc}")

        await wait_for_cdp(args.cdp_port)
        bu_browser = Browser(cdp_url=cdp_url, keep_alive=True)

        for idx, url in enumerate(urls, start=1):
            CURRENT_TARGET_URL = url
            CF_403_HEADER_HOSTS.clear()
            ALIAS_HOSTS.clear()
            entry: dict[str, Any] = {
                "url": url,
                "platform": None,
                "cloudflare": False,
                "cloudflare_markers": "",
                "status": "error",
                "agent_success": False,
                "error": None,
                "final_result": None,
                "cart": None,
                "screenshot": None,
                "final_url": None,
            }

            try:
                page = context.pages[0] if context.pages else await context.new_page()
                _attach_response_monitor(page)

                # A failed/slow navigation must not skip detection, so it gets its own try.
                nav_error: str | None = None
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                except Exception as exc:
                    nav_error = str(exc)
                    entry["error"] = f"navigation: {nav_error}"

                register_alias(page.url)  # the start URL may have redirected to another domain
                unreachable = bool(nav_error) and any(m in nav_error for m in FATAL_NAV_ERRORS)
                skip_agent = unreachable

                if not skip_agent:
                    # Cloudflare JS challenges often clear themselves in a few seconds; if it does not,
                    # do not burn the agent's step budget on it.
                    det = await detect_cloudflare_and_platform(cdp_url, url)
                    for _ in range(3):
                        if not det["page"]:
                            break
                        await asyncio.sleep(3)
                        det = await detect_cloudflare_and_platform(cdp_url, url)
                    if det["page"]:
                        skip_agent = True
                        entry["final_result"] = "blocked by Cloudflare (challenge page; agent not started)"

                final_text: str | None = entry["final_result"]
                agent_urls: list[str] = []
                if not skip_agent:
                    agent = Agent(
                        task=build_task_prompt(url),
                        llm=llm,
                        browser=bu_browser,
                        tools=tools,
                    )
                    agent_res = await agent.run(max_steps=args.max_steps, timeout=args.timeout)
                    try:
                        final_text = agent_res.final_result()
                    except Exception:
                        final_text = str(agent_res)
                    entry["final_result"] = final_text
                    try:
                        # URLs the agent visited; it often works in its own tab, not in ours.
                        agent_urls = [u for u in agent_res.urls() if isinstance(u, str) and u.startswith("http")]
                    except Exception:
                        agent_urls = []
                    entry["agent_success"] = bool(getattr(agent_res, "success", False))
                    if getattr(agent_res, "error", None):
                        entry["error"] = str(agent_res.error)

                try:
                    final_url = (
                        agent_urls[-1] if agent_urls else await find_current_url(cdp_url, url)
                    ) or page.url
                    register_alias(final_url)  # the agent may have moved to another (checkout) domain
                    entry["final_url"] = final_url
                except Exception:
                    pass

                # Ground truth: never trust the agent's own verdict.
                cart_truth = await read_magento_cart_over_cdp(cdp_url, url)
                entry["cart"] = cart_truth
                in_cart = bool(cart_truth.get("in_cart"))

                det = await detect_cloudflare_and_platform(cdp_url, url)
                is_cf = decide_cloudflare(det, in_cart, final_text)
                platform = det.get("platform")
                if in_cart:
                    platform = "Magento"  # mage-cache-storage with items exists only on Magento
                elif is_cf and platform in PLATFORM_UNKNOWN:
                    platform = "Cloudflare-protected"
                entry["cloudflare"] = is_cf
                entry["cloudflare_markers"] = cloudflare_marker_string(det)
                entry["platform"] = platform

                if unreachable:
                    entry["status"] = "error"
                elif is_cf:
                    entry["status"] = "blocked_cloudflare"
                elif in_cart:
                    entry["screenshot"] = await capture_checkout_screenshot(
                        cdp_url=cdp_url,
                        target_url=url,
                        screenshot_dir=Path(args.screenshot_dir),
                        index=idx,
                    )
                    entry["status"] = "success" if entry["screenshot"] else "cart_ok_no_checkout"
                elif platform not in PLATFORM_UNKNOWN and platform != "Magento":
                    entry["status"] = "platform_mismatch"
                else:
                    entry["status"] = "cart_not_verified"

            except Exception as exc:
                entry["status"] = "error"
                entry["error"] = str(exc)

            results.append(entry)
            print(f"[{idx}/{len(urls)}] {url} -> {entry['status']} (platform: {entry['platform']})")

            if entry["status"] == "success" and args.stop_on_success:
                break

    finally:
        Path(args.output).write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
        if bu_browser is not None:
            try:
                await bu_browser.stop()
            except Exception:
                pass
        try:
            await context.close()
        except Exception:
            pass
        try:
            await pw.stop()
        except Exception:
            pass
        if temp_dir and Path(temp_dir).exists():
            shutil.rmtree(temp_dir, ignore_errors=True)

    return results


def main() -> None:
    args = parse_args()
    results = asyncio.run(run_pipeline(args))
    print(json.dumps(results, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
