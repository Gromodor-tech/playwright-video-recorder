"""Magento Cart & Checkout Automation Agent (Browser-Use + Playwright + DeepSeek)."""

import argparse
import asyncio
import json
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.request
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


# Глобальное состояние текущего URL для изоляции чтения localStorage по домену
CURRENT_TARGET_URL: str = ""
# Маркеры HTTP 403 + Server: cloudflare по хосту
CF_403_HEADER_HOSTS: set[str] = set()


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


def host_matches(page_url: str, target_url: str) -> bool:
    if not page_url or page_url.startswith(("about:", "chrome:", "devtools:", "data:", "blob:")):
        return False
    try:
        p_host = normalized_host(page_url)
        t_host = normalized_host(target_url)
        if not p_host or not t_host:
            return False
        return p_host == t_host or p_host.endswith(f".{t_host}") or t_host.endswith(f".{p_host}")
    except Exception:
        return False


def _attach_response_monitor(page: Any) -> None:
    def _on_response(response: Any) -> None:
        try:
            status = getattr(response, "status", None)
            if status == 403:
                headers = getattr(response, "headers", {}) or {}
                server_val = str(headers.get("server", "")).lower()
                if "cloudflare" in server_val:
                    resp_url = getattr(response, "url", "") or ""
                    h = normalized_host(resp_url)
                    if h:
                        CF_403_HEADER_HOSTS.add(h)
        except Exception:
            pass

    try:
        page.on("response", _on_response)
    except Exception:
        pass


def _has_cf_403_header(target_url: str) -> bool:
    t_host = normalized_host(target_url)
    if not t_host:
        return False
    for h in CF_403_HEADER_HOSTS:
        if h == t_host or h.endswith(f".{t_host}") or t_host.endswith(f".{h}"):
            return True
    return False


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
        if key:
            os.environ["DEEPSEEK_API_KEY"] = key
        model_name = model or os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
        formatted = model_name if ":" in model_name else f"deepseek:{model_name}"
        return formatted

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


async def _inspect_page_cart(page: Any) -> dict[str, Any] | None:
    try:
        raw_data = await asyncio.wait_for(
            page.evaluate(
                """() => {
                    let cacheFound = false;
                    let cart = null;
                    try {
                        const raw = localStorage.getItem('mage-cache-storage');
                        if (raw != null) {
                            cacheFound = true;
                            const data = JSON.parse(raw);
                            if (data && typeof data === 'object' && data.cart && typeof data.cart === 'object') {
                                cart = data.cart;
                            }
                        }
                    } catch (_err) {}

                    let domHintCount = 0;
                    try {
                        const qtyInputs = Array.from(document.querySelectorAll(
                            'form[action*="checkout/cart"] input[name*="qty"], .cart.table-wrapper input.qty, table#shopping-cart-table input.qty'
                        ));
                        for (const inp of qtyInputs) {
                            const val = parseFloat((inp.value || '').replace(',', '.'));
                            if (!Number.isNaN(val) && val > 0) {
                                domHintCount += val;
                            }
                        }
                        if (domHintCount === 0) {
                            const counter = document.querySelector('.minicart-wrapper .counter-number:not(.empty), .header .counter-number:not(.empty)');
                            if (counter) {
                                const cVal = parseInt((counter.textContent || '').trim(), 10);
                                if (!Number.isNaN(cVal) && cVal > 0) {
                                    domHintCount = cVal;
                                }
                            }
                        }
                    } catch (_err) {}

                    return {
                        cacheFound,
                        cart,
                        domHintCount,
                        url: window.location.href || ''
                    };
                }"""
            ),
            timeout=5.0,
        )
    except Exception:
        return None

    if not isinstance(raw_data, dict):
        return None

    cart = raw_data.get("cart")
    if isinstance(cart, dict):
        raw_summary = cart.get("summary_count")
        try:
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
            subtotal_amount = subtotal.get("value") if subtotal.get("value") is not None else subtotal.get("amount")
        else:
            subtotal_amount = subtotal

        in_cart = summary_count > 0 or items_count > 0
        if not in_cart and int(raw_data.get("domHintCount") or 0) > 0:
            summary_count = int(raw_data.get("domHintCount") or 0)
            items_count = max(items_count, 1)
            in_cart = True

        return {
            "found": True,
            "in_cart": in_cart,
            "summary_count": summary_count,
            "items_count": items_count,
            "subtotal_amount": subtotal_amount,
        }

    dom_hint = int(raw_data.get("domHintCount") or 0)
    if dom_hint > 0:
        return {
            "found": bool(raw_data.get("cacheFound")),
            "in_cart": True,
            "summary_count": dom_hint,
            "items_count": 1,
            "subtotal_amount": None,
            "source": "dom_fallback",
        }

    return None


async def read_magento_cart_over_cdp(cdp_url: str, target_url: str) -> dict[str, Any]:
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(cdp_url)
        try:
            matching_pages = []
            for ctx in browser.contexts:
                for page in ctx.pages:
                    if not page.is_closed() and host_matches(page.url, target_url):
                        matching_pages.append(page)

            if not matching_pages:
                return {
                    "found": False,
                    "in_cart": False,
                    "summary_count": 0,
                    "items_count": 0,
                    "subtotal_amount": None,
                    "reason": "no_matching_page_for_current_host",
                }

            last_result: dict[str, Any] = {
                "found": False,
                "in_cart": False,
                "summary_count": 0,
                "items_count": 0,
                "subtotal_amount": None,
            }

            for page in reversed(matching_pages):
                inspected = await _inspect_page_cart(page)
                if inspected:
                    if inspected.get("in_cart"):
                        return inspected
                    last_result = inspected

            return last_result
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


async def detect_cloudflare_and_platform(cdp_url: str, target_url: str) -> tuple[bool, str | None, str]:
    cf_403_header = _has_cf_403_header(target_url)

    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(cdp_url)
        try:
            target_page = None
            for ctx in browser.contexts:
                for page in reversed(ctx.pages):
                    if not page.is_closed() and host_matches(page.url, target_url):
                        target_page = page
                        break
                if target_page:
                    break

            cf_markers: list[str] = []
            if cf_403_header:
                cf_markers.append("http_403_server_cloudflare")

            if target_page is None:
                is_cf = len(cf_markers) > 0
                return is_cf, ("Cloudflare-protected" if is_cf else None), ";".join(cf_markers) or "no_page"

            title = ""
            try:
                title = await asyncio.wait_for(target_page.title(), timeout=4.0)
            except Exception:
                pass

            cookies = []
            try:
                cookies = await asyncio.wait_for(target_page.context.cookies([target_page.url]), timeout=4.0)
            except Exception:
                pass

            cookie_names = {c.get("name", "") for c in cookies}
            cf_cookies = [n for n in ("__cf_bm", "cf_clearance") if n in cookie_names]

            signals: dict[str, Any] = {}
            try:
                signals = await asyncio.wait_for(
                    target_page.evaluate(
                        """() => {
                            const html = (document.documentElement && document.documentElement.outerHTML) || '';
                            const lowerHtml = html.toLowerCase();
                            const bodyText = (document.body && document.body.innerText) || '';
                            const lowerText = bodyText.toLowerCase();

                            let hasShopifyStorage = false;
                            try {
                                for (let i = 0; i < localStorage.length; i++) {
                                    const k = (localStorage.key(i) || '').toLowerCase();
                                    if (k.startsWith('shopify:')) {
                                        hasShopifyStorage = true;
                                        break;
                                    }
                                }
                            } catch (_err) {}

                            const hasChallengeEl = Boolean(
                                document.querySelector('#challenge-form, #challenge-running, .cf-browser-verification')
                            );
                            const hasCf403Text = lowerText.includes('403 forbidden') && lowerText.includes('cloudflare');

                            let platform = 'unknown';
                            if (window.Shopify || hasShopifyStorage || lowerHtml.includes('/cart.js') || lowerHtml.includes('powered by shopify')) {
                                platform = 'Shopify';
                            } else if (window.shopware || lowerHtml.includes('shopware')) {
                                platform = 'Shopware';
                            } else if (lowerHtml.includes('/wp-content/') || lowerHtml.includes('/wp-json/') || lowerHtml.includes('woocommerce')) {
                                platform = 'WooCommerce';
                            } else if (lowerHtml.includes('jtl-') || lowerHtml.includes('jtl-shop')) {
                                platform = 'JTL';
                            } else if (
                                lowerHtml.includes('mage-cache-storage') ||
                                lowerHtml.includes('magento_') ||
                                lowerHtml.includes('mage/cookies') ||
                                lowerHtml.includes('checkout/cart')
                            ) {
                                platform = 'Magento';
                            }

                            return {
                                hasChallengeEl,
                                hasCf403Text,
                                hasJustAMomentText: lowerText.includes('just a moment...') || lowerText.includes('attention required'),
                                platform,
                            };
                        }"""
                    ),
                    timeout=5.0,
                )
            except Exception:
                signals = {}

            if "just a moment" in title.lower() or "attention required" in title.lower() or signals.get("hasJustAMomentText"):
                cf_markers.append("challenge_title_or_text")
            if cf_cookies:
                cf_markers.append(f"cookies:{','.join(cf_cookies)}")
            if signals.get("hasChallengeEl"):
                cf_markers.append("challenge_element")
            if signals.get("hasCf403Text"):
                cf_markers.append("http_403_cloudflare")

            is_cf = len(cf_markers) > 0
            detected_platform = signals.get("platform") or "unknown"
            if is_cf and detected_platform == "unknown":
                detected_platform = "Cloudflare-protected"

            return is_cf, detected_platform, ";".join(cf_markers)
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


async def capture_checkout_screenshot(
    cdp_url: str,
    target_url: str,
    screenshot_dir: Path,
    index: int,
) -> str | None:
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    host = urlparse(target_url).hostname or f"site_{index}"
    out_path = screenshot_dir / f"{index:02d}_{sanitize_filename_part(host)}.png"

    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(cdp_url)
        try:
            candidates = []
            for ctx in browser.contexts:
                for page in ctx.pages:
                    if page.is_closed():
                        continue
                    url_l = (page.url or "").lower()
                    is_checkout_url = any(k in url_l for k in ("checkout", "onepage", "kasse", "cassa"))
                    is_same_host = host_matches(page.url, target_url)
                    if is_checkout_url:
                        score = (2 if is_same_host else 1)
                        candidates.append((score, page))

            page_to_shot = None
            if candidates:
                candidates.sort(key=lambda item: item[0], reverse=True)
                page_to_shot = candidates[0][1]
            else:
                for ctx in browser.contexts:
                    for page in reversed(ctx.pages):
                        if not page.is_closed() and host_matches(page.url, target_url):
                            page_to_shot = page
                            break
                    if page_to_shot:
                        break

            if page_to_shot is None:
                return None

            await asyncio.wait_for(
                page_to_shot.screenshot(path=str(out_path), full_page=False),
                timeout=10.0,
            )
            return str(out_path)
        except Exception:
            return None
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


def build_task_prompt(target_url: str) -> str:
    return f"""Open {target_url} and complete the following steps carefully. Do NOT hardcode assumptions; inspect the live page.

1. Detect & inspect:
   - First determine whether Cloudflare is blocking or challenging the site (e.g. "Just a moment...", "Attention Required: Cloudflare", CAPTCHA interstitial, _cf_bm/cf_clearance cookie, HTTP 403 challenge). If blocked by Cloudflare, DO NOT retry in loops — immediately report "blocked by Cloudflare" and finish.
   - Identify the e-commerce platform if possible (Magento vs Shopify / WooCommerce / Shopware / JTL / other).
   - Determine what page type you landed on (homepage, category/listing grid, product page, search/CMS/cart/error page).

2. Overlays:
   - Dismiss cookie banners, consent managers (Usercentrics, CookieFirst, eRecht24, etc.), newsletter popups, region/age gates, or chat widgets so they do not block clicks.
   - Prefer "Accept all" / "Alle akzeptieren" / "Alles akzeptieren" when available; re-check after navigation.
   - If you hit a hard CAPTCHA or mandatory login wall that cannot be passed, report it as a blocker and finish.

3. Add to cart:
   - If already on a product page, add the product to the cart.
   - If on a homepage, category grid, or search page, navigate to a product page first and add it to the cart.
   - Select any required product options (such as size, color, variant, or required fields) before adding to cart.

4. Verify:
   - Call `verify_magento_cart` as a tool / function call (NOT as Python code inside a script).
   - Only treat the Magento add-to-cart as confirmed when `verify_magento_cart` returns `in_cart: true`.
   - If the store is NOT Magento (e.g., Shopify, WooCommerce, Shopware, JTL), `verify_magento_cart` may legitimately return `in_cart: false` because `mage-cache-storage` does not exist there — report the detected platform clearly and finish instead of fabricating a Magento cart.

5. Checkout:
   - Once the item is in the cart, open the cart and proceed to checkout ("Proceed to Checkout" / "Zur Kasse" / "Checkout" / "Kasse").
   - Navigate to the step that shows the delivery / shipping address form (email, name, street, ZIP, city, country, phone).
   - CRITICAL: DO NOT type or fill any data into the shipping/address form fields (leave email, name, street, ZIP, city, phone empty). Scroll the address form into view, leave the browser on that page, and finish with a clear summary.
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

    temp_dir: str | None = None
    if args.profile_dir:
        user_data_dir = args.profile_dir
        Path(user_data_dir).mkdir(parents=True, exist_ok=True)
    else:
        temp_dir = tempfile.mkdtemp(prefix="pw_cdp_profile_")
        user_data_dir = temp_dir

    cdp_url = f"http://127.0.0.1:{args.cdp_port}"
    llm = build_llm(args.llm, args.model, args.api_key or None)

    tools = Tools()

    @tools.action(
        "Verify the Magento shopping cart. Reads the 'mage-cache-storage' key from the current site's "
        "localStorage over CDP and returns JSON with 'in_cart', 'summary_count', 'items_count', 'subtotal_amount'."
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
            if cookies_path.exists():
                loaded_cookies = json.loads(cookies_path.read_text(encoding="utf-8"))
                if isinstance(loaded_cookies, list) and loaded_cookies:
                    await context.add_cookies(loaded_cookies)

        await wait_for_cdp(args.cdp_port)
        bu_browser = Browser(cdp_url=cdp_url, keep_alive=True)

        for idx, url in enumerate(urls, start=1):
            CURRENT_TARGET_URL = url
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
            }

            try:
                page = context.pages[0] if context.pages else await context.new_page()
                _attach_response_monitor(page)
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)

                agent = Agent(
                    task=build_task_prompt(url),
                    llm=llm,
                    browser=bu_browser,
                    tools=tools,
                )
                agent_res = await agent.run(max_steps=args.max_steps, timeout=args.timeout)

                final_text = None
                try:
                    final_text = agent_res.final_result()
                except Exception:
                    final_text = str(agent_res)

                entry["final_result"] = final_text
                entry["agent_success"] = bool(getattr(agent_res, "success", False))
                if getattr(agent_res, "error", None):
                    entry["error"] = str(agent_res.error)

                is_cf, platform, cf_markers = await detect_cloudflare_and_platform(cdp_url, url)
                entry["cloudflare"] = is_cf
                entry["cloudflare_markers"] = cf_markers
                entry["platform"] = platform

                cart_truth = await read_magento_cart_over_cdp(cdp_url, url)
                entry["cart"] = cart_truth

                if is_cf:
                    entry["status"] = "blocked_cloudflare"
                elif platform and platform.lower() not in ("magento", "unknown"):
                    entry["status"] = "platform_mismatch"
                elif cart_truth.get("in_cart"):
                    screenshot_path = await capture_checkout_screenshot(
                        cdp_url=cdp_url,
                        target_url=url,
                        screenshot_dir=Path(args.screenshot_dir),
                        index=idx,
                    )
                    entry["screenshot"] = screenshot_path
                    entry["status"] = "success"
                else:
                    entry["status"] = "cart_not_verified"

            except Exception as exc:
                entry["status"] = "error"
                entry["error"] = str(exc)

            results.append(entry)

            if entry["status"] == "success" and args.stop_on_success:
                break

    finally:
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

    output_path = Path(args.output)
    output_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    return results


def main() -> None:
    args = parse_args()
    results = asyncio.run(run_pipeline(args))
    print(json.dumps(results, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()