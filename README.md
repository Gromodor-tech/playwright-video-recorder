# Magento Cart & Checkout Agent (Browser-Use + Playwright + DeepSeek)

For every URL in a text file the script launches its own Playwright Chromium, exposes it over the
Chrome DevTools Protocol (CDP), and connects a Browser-Use AI agent to that same browser. The agent
works out what kind of page it landed on, adds a product to the cart, confirms it with the custom tool
`verify_magento_cart`, opens checkout and stops on the delivery-address form. The script then re-reads
the cart itself (ground truth), takes a screenshot of the checkout form and writes a JSON report.

## How it works

1. **Launcher** - `launch_persistent_context` with `--remote-debugging-port` and `--remote-allow-origins=*`,
   optional proxy, user agent, stealth init script and cookies.
2. **CDP bridge** - `Browser(cdp_url=http://127.0.0.1:<port>, keep_alive=True)` hands that exact browser to Browser-Use.
3. **Custom tool** - `verify_magento_cart` connects over CDP, reads `localStorage['mage-cache-storage']`
   only from tabs of the current host and returns `in_cart`, `summary_count`, `items_count`, `subtotal_amount`.
4. **Agent** - one prompt, no URL-type branching in code: detect platform and Cloudflare, dismiss overlays,
   add to cart, verify with the tool, go to checkout without filling the form.
5. **Loop + verification** - per URL: Cloudflare/platform detection, independent cart re-read, checkout screenshot.

## Requirements

* Python 3.11+
* `pip install -r requirements.txt` (`browser-use==1.0.6` is pinned on purpose)
* A browser: either Playwright's Chromium (`python -m playwright install chromium`) or an installed
  Chrome/Edge via `--channel chrome|msedge`
* A DeepSeek API key

## Setup

```bash
pip install -r requirements.txt
python -m playwright install chromium     # skip if you use --channel chrome / msedge
cp .env.example .env                      # then put your DEEPSEEK_API_KEY into .env
```

Never commit `.env` (it is in `.gitignore`).

## Usage

```bash
python magento_cart_agent.py --urls urls.txt
python magento_cart_agent.py --urls urls.txt --channel chrome
python magento_cart_agent.py --urls urls.txt --stop-on-success --max-steps 40 --timeout 300
python magento_cart_agent.py --urls urls.txt --proxy http://user:pass@host:8080 --cookies cookies.json
```

### Input file

One URL per line. Blank lines and lines starting with `#` are ignored. Bare domains such as
`raumluftshop.de` are normalized to `https://raumluftshop.de`.

### Options

| Option | Env variable | Default | Meaning |
| --- | --- | --- | --- |
| `--urls` | `MAGENTO_URLS` | `urls.txt` | Input file |
| `--llm` | `MAGENTO_LLM` | `auto` | `auto`, `deepseek`, `openai`, `anthropic`, `google` |
| `--model` | `MAGENTO_MODEL` / `DEEPSEEK_MODEL` | `deepseek-flash` for DeepSeek | Model name (`deepseek:<model>` string) |
| `--api-key` | `DEEPSEEK_API_KEY` | - | API key (env or `.env` preferred) |
| `--cdp-port` | `MAGENTO_CDP_PORT` | `9222` | Remote-debugging port |
| `--profile-dir` | `MAGENTO_PROFILE_DIR` | temp dir | Persistent profile (a temp dir is removed afterwards) |
| `--channel` | `MAGENTO_CHANNEL` | - | `chrome` or `msedge` |
| `--executable-path` | `MAGENTO_EXECUTABLE_PATH` | - | Custom browser binary |
| `--headless` | `MAGENTO_HEADLESS=1` | off | Headless mode |
| `--proxy` | `MAGENTO_PROXY` | - | `scheme://[user:pass@]host[:port]` |
| `--user-agent` | `MAGENTO_USER_AGENT` | - | Custom user agent |
| `--locale` | `MAGENTO_LOCALE` | `de-DE` | Browser language (pages and Cloudflare challenge come in this language) |
| `--viewport-width/-height` | `MAGENTO_VIEWPORT_WIDTH/HEIGHT` | `1280` / `800` | Viewport |
| `--cookies` | `MAGENTO_COOKIES` | - | JSON file for `context.add_cookies` |
| `--stealth-js` / `--no-stealth-js` | `MAGENTO_STEALTH_JS` | on | Hide `navigator.webdriver`, spoof languages/plugins |
| `--max-steps` | `MAGENTO_MAX_STEPS` | `35` | Agent step budget per URL |
| `--timeout` | `MAGENTO_TIMEOUT` | `240` | Agent timeout per URL (seconds) |
| `--stop-on-success` | - | off | Stop after the first verified cart |
| `--screenshot-dir` | `MAGENTO_SCREENSHOT_DIR` | `checkout_screenshots` | Screenshot folder |
| `--output` | `MAGENTO_OUTPUT` | `results.json` | JSON report |
| `--env-file` | - | `.env` | Env file loaded before argument parsing |

## Output

`results.json` contains one entry per URL:

```json
{
  "url": "https://example-shop.de",
  "platform": "Magento",
  "cloudflare": false,
  "cloudflare_markers": "",
  "status": "success",
  "agent_success": true,
  "error": null,
  "final_result": "...",
  "cart": {"found": true, "in_cart": true, "summary_count": 1, "items_count": 1, "subtotal_amount": 29.9},
  "screenshot": "checkout_screenshots/01_example-shop.de.png"
}
```

| `status` | Meaning |
| --- | --- |
| `success` | Cart verified by the script itself and a checkout-form screenshot was saved |
| `cart_ok_no_checkout` | Cart verified, but no checkout page of the current site was open, so no screenshot |
| `blocked_cloudflare` | Cloudflare protection detected (see `cloudflare_markers`); not bypassed |
| `platform_mismatch` | Not a Magento shop (Shopify, WooCommerce, Shopware, JTL, ...); a missing `mage-cache-storage` is expected, not a failed add |
| `cart_not_verified` | Magento (or unknown) shop, but the independent cart read did not find an item |
| `error` | Site unreachable or an exception during the run (see `error`) |

### Cloudflare detection

* **Hard markers** (page is a challenge): challenge title or short page text (English, German, French, Spanish,
  Russian), Cloudflare challenge scripts/elements (`challenges.cloudflare.com`, `_cf_chl_opt`, `#challenge-form`,
  `.cf-turnstile`) on a short page, or an HTTP 403 *document* response with `Server: cloudflare`. The checks do
  not depend on the browser language. If the challenge page is still there a few seconds after loading, the agent is not
  started at all, so no step budget is wasted.
* **Soft marker**: the `__cf_bm` / `cf_clearance` cookie. Any site behind Cloudflare sets it, so it is only
  recorded in `cloudflare_markers`; it counts as a block only if the platform stayed unknown and the agent
  itself reported a Cloudflare block.
* A verified cart always wins: a shop we could shop on is not recorded as blocked.

## Notes

* The agent's own verdict is never trusted: the cart is re-read by the script over CDP and scoped to the
  current host (www./subdomains allowed), so carts of earlier sites do not leak into the current result.
* `connect_over_cdp(...).close()` only disconnects; the shared browser is closed at the very end.
* The screenshot is taken from a tab of the current site whose URL contains `checkout`, `onepage`, `kasse` or `cassa`.
* The agent is told not to fill the address form, only to scroll it into view.
* Redirects to another domain are followed: the host the page really ended up on is treated as the current site for the cart read, detection and screenshot, and the last URL the agent visited is saved as `final_url`.
* Unreachable sites (DNS/connection/TLS errors) are recorded as `error` without starting the agent.
* The report is written even if the run is interrupted.
