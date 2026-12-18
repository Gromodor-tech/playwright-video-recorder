#!/usr/bin/env python
"""Record the postal-address entry on a Magento checkout with the QWFV extension (Internship Task 5)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg2.extras
from browser_use import Browser, Tools
from dotenv import load_dotenv
from playwright.async_api import async_playwright

import address_entry as ae
import db
import enrich_companies
import impressum
from impressum import CompanyStatus as Status
import magento_cart_agent as mca
import video_client

ST_NO_WEBSITE = getattr(Status, "NO_WEBSITE", 5)
ST_ADDRESS_INCOMPLETE = getattr(Status, "ADDRESS_INCOMPLETE", 3)
ST_NO_LINK = getattr(Status, "NO_IMPRESSUM_LINK_FOUND", 1)
ST_ERROR = getattr(Status, "ERROR", 4)
ST_OK = getattr(Status, "OK", 0)


def _query(sql: str, params: tuple = (), *, fetch: bool = True) -> list[dict[str, Any]]:
    with contextlib.closing(db.connect()) as conn:
        with conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(sql, params)
                return [dict(r) for r in cur.fetchall()] if fetch else []


def fetch_companies(company: str | None, limit: int | None) -> list[dict[str, Any]]:
    sql = (
        "SELECT c.* FROM companies c "
        "LEFT JOIN videos v ON v.company_name = c.company_name "
        "WHERE (v.company_name IS NULL OR COALESCE(BTRIM(v.video_url), '') = '') AND COALESCE(c.status, 0) NOT IN (4, 5)"
    )
    params: list[Any] = []
    if company:
        sql += " AND c.company_name = %s"
        params.append(company)
    sql += " ORDER BY c.id"
    if limit:
        sql += " LIMIT %s"
        params.append(limit)
    return _query(sql, tuple(params))


def fetch_company(name: str) -> dict[str, Any]:
    rows = _query("SELECT * FROM companies WHERE company_name = %s", (name,))
    if not rows:
        raise LookupError(f"company not found: {name}")
    return rows[0]


def update_address_columns(name: str, updates: dict[str, str]) -> None:
    columns = [c for c in ae.ADDRESS_COLUMNS if c in updates]
    if not columns:
        return
    assignments = ", ".join(
        f"{col} = CASE WHEN COALESCE(BTRIM({col}), '') = '' THEN %s ELSE {col} END" for col in columns
    )
    params = tuple(updates[c] for c in columns) + (name,)
    _query(
        f"UPDATE companies SET {assignments}, updated_at = NOW() WHERE company_name = %s",
        params,
        fetch=False,
    )


def set_status(name: str, status: int) -> None:
    _query(
        "UPDATE companies SET status = %s, updated_at = NOW() WHERE company_name = %s",
        (int(status), name),
        fetch=False,
    )


def touch_company(name: str) -> None:
    _query("UPDATE companies SET updated_at = NOW() WHERE company_name = %s", (name,), fetch=False)


def run_impressum_extraction(company: str) -> tuple[bool, str]:
    root_logger = logging.getLogger()
    old_handlers = list(root_logger.handlers)
    old_level = root_logger.level
    try:
        code = enrich_companies.main(["--company", company, "--delay", "0"])
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        root_logger.handlers = old_handlers
        root_logger.setLevel(old_level)
    return code == 0, f"enrich_companies exit code {code}"


def extracted_address(row: dict[str, Any]) -> dict[str, str]:
    raw = row.get("raw_json")
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if not isinstance(raw, dict) or not raw:
        return {}
    extraction = impressum.normalize_extraction(raw)
    return {
        col: str(getattr(extraction, col)).strip()
        for col in ae.ADDRESS_COLUMNS
        if getattr(extraction, col)
    }


def ensure_address(name: str) -> tuple[dict[str, Any], str, str | None]:
    row = fetch_company(name)
    missing = ae.missing_address_fields(row)
    if not missing:
        return row, "db", None

    if not (row.get("web") or "").strip():
        if row.get("status") != ST_NO_WEBSITE:
            set_status(name, ST_NO_WEBSITE)
        return row, "db", "no_website"

    present_before = len(ae.ADDRESS_COLUMNS) - len(missing)
    source = "db+impressum" if present_before else "impressum"

    updates = ae.merge_address(row, extracted_address(row))
    if updates:
        update_address_columns(name, updates)
        row = fetch_company(name)

    enrichment_note = "not needed"
    if ae.missing_address_fields(row):
        _, enrichment_note = run_impressum_extraction(name)
        row = fetch_company(name)
        updates = ae.merge_address(row, extracted_address(row))
        if updates:
            update_address_columns(name, updates)
            row = fetch_company(name)

    still_missing = ae.missing_address_fields(row)
    if still_missing:
        if row.get("status") not in (ST_NO_LINK, ST_ERROR, ST_NO_WEBSITE):
            set_status(name, ST_ADDRESS_INCOMPLETE)
        return (
            row,
            source,
            f"address incomplete after Impressum extraction (missing: {', '.join(still_missing)}; {enrichment_note})",
        )
    return row, source, None


CURRENT = {"url": ""}


@dataclass
class Runtime:
    pw: Any
    context: Any
    bu_browser: Any
    tools: Any
    llm: Any
    cdp_url: str
    extension_id: str | None


async def detect_extension(context: Any, timeout: float = 15.0) -> str | None:
    def _from_workers() -> str | None:
        for worker in context.service_workers:
            if worker.url.startswith("chrome-extension://"):
                return worker.url.split("/")[2]
        for page in getattr(context, "background_pages", []):
            if page.url.startswith("chrome-extension://"):
                return page.url.split("/")[2]
        return None

    found = _from_workers()
    if found:
        return found
    try:
        worker = await context.wait_for_event("serviceworker", timeout=timeout * 1000)
        if worker.url.startswith("chrome-extension://"):
            return worker.url.split("/")[2]
    except Exception:
        pass
    return _from_workers()


def read_manifest(extension_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads((extension_dir / "manifest.json").read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


async def start_runtime(args: argparse.Namespace, extension_dir: Path) -> Runtime:
    llm = mca.build_llm(args.llm, args.model, args.api_key or None)

    profile = Path(args.profile_dir).expanduser().resolve()
    if args.fresh_profile and profile.exists():
        shutil.rmtree(profile, ignore_errors=True)
    profile.mkdir(parents=True, exist_ok=True)

    pw = await async_playwright().start()
    context = await pw.chromium.launch_persistent_context(
        str(profile),
        headless=False,
        viewport={"width": args.width, "height": args.height},
        locale="de-DE",
        ignore_default_args=["--disable-extensions"],
        args=[
            f"--disable-extensions-except={extension_dir}",
            f"--load-extension={extension_dir}",
            f"--remote-debugging-port={args.cdp_port}",
            "--remote-allow-origins=*",
        ],
    )

    manifest = read_manifest(extension_dir)
    print(
        f"extension: {manifest.get('name', '?')} {manifest.get('version', '')} "
        f"(manifest v{manifest.get('manifest_version', '?')}, "
        f"background={'yes' if manifest.get('background') else 'no'})"
    )
    extension_id = await detect_extension(context)
    if extension_id:
        print(f"QWFV extension loaded: chrome-extension://{extension_id}/")
    elif not manifest.get("background"):
        print("[note] the extension has no background worker (content scripts only): its id cannot be detected")
    elif not args.allow_missing_extension:
        await context.close()
        await pw.stop()
        raise RuntimeError(
            "The QWFV extension did not load (no chrome-extension:// service worker). "
            "Check --extension-dir (the folder with manifest.json) and try --fresh-profile."
        )
    else:
        print("[warn] extension service worker not seen; continuing because of --allow-missing-extension")

    for page in context.pages:
        mca._attach_response_monitor(page)
    context.on("page", mca._attach_response_monitor)

    cdp_url = await mca.wait_for_cdp(args.cdp_port)
    bu_browser = Browser(cdp_url=cdp_url, keep_alive=True)

    tools = Tools()

    @tools.action(
        "Verify the Magento shopping cart. Reads the 'mage-cache-storage' key from the current site's "
        "localStorage over CDP and returns JSON with 'in_cart', 'summary_count', 'items_count', 'subtotal_amount'. "
        "Call it after clicking 'Add to Cart' to confirm the item really landed in the cart."
    )
    async def verify_magento_cart() -> str:
        return json.dumps(await mca.read_magento_cart_over_cdp(cdp_url, CURRENT["url"]), ensure_ascii=False)

    return Runtime(pw, context, bu_browser, tools, llm, cdp_url, extension_id)


async def close_runtime(rt: Runtime | None) -> None:
    if rt is None:
        return
    for closer in (rt.bu_browser.stop, rt.context.close, rt.pw.stop):
        try:
            await closer()
        except Exception:
            pass


async def wait_for_user(prompt: str) -> str:
    return (await asyncio.to_thread(input, prompt)).strip().lower()


def pick_active_page(rt: Runtime, fallback_url: str) -> Any:
    for candidate in reversed(rt.context.pages):
        if candidate.is_closed():
            continue
        if fallback_url and mca.host_matches(candidate.url, fallback_url):
            return candidate
    for candidate in reversed(rt.context.pages):
        if not candidate.is_closed():
            return candidate
    return None


async def reach_checkout(rt: Runtime, url: str, args: argparse.Namespace) -> tuple[Any | None, str, dict[str, Any]]:
    from browser_use import Agent

    CURRENT["url"] = url
    mca.CURRENT_TARGET_URL = url
    mca.CF_403_HEADER_HOSTS.clear()
    mca.ALIAS_HOSTS.clear()

    if not args.keep_cookies:
        await rt.context.clear_cookies()

    page = rt.context.pages[0] if rt.context.pages else await rt.context.new_page()
    try:
        if not mca.host_matches(page.url, url):
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except Exception as exc:
        if any(marker in str(exc) for marker in mca.FATAL_NAV_ERRORS):
            if not args.manual_assist:
                return None, "unreachable", {}
    mca.register_alias(page.url)

    if args.pre_login:
        ans = await wait_for_user(
            "  [manual pre-login] Войди в аккаунт / пройди барьер в браузере и нажми Enter (или 's' для skip): "
        )
        if ans == "s":
            return None, "skipped_by_user", {}
        page = pick_active_page(rt, url) or page
        mca.register_alias(page.url)

    detection = await mca.detect_cloudflare_and_platform(rt.cdp_url, url)
    for _ in range(3):
        if not detection["page"]:
            break
        await asyncio.sleep(3)
        detection = await mca.detect_cloudflare_and_platform(rt.cdp_url, url)
    if detection["page"] and not args.manual_assist:
        return None, "blocked_cloudflare", {}

    agent = Agent(task=mca.build_task_prompt(url), llm=rt.llm, browser=rt.bu_browser, tools=rt.tools)
    await agent.run(max_steps=args.max_steps, timeout=args.timeout)

    final_url = await mca.find_current_url(rt.cdp_url, url)
    mca.register_alias(final_url or "")

    cart = await mca.read_magento_cart_over_cdp(rt.cdp_url, url)
    checkout = None
    for candidate in rt.context.pages:
        if candidate.is_closed() or not mca.host_matches(candidate.url, url):
            continue
        if any(key in candidate.url.lower() for key in mca.CHECKOUT_KEYWORDS):
            checkout = candidate

    if checkout is None and args.manual_assist:
        print("  [manual assist] Агент не дошёл до чекаута — можно залогиниться/дойти до формы адреса вручную.")
        ans = await wait_for_user(
            "  Когда страница чекаута / формы адреса готова в браузере, нажми Enter (или 's' для skip): "
        )
        if ans == "s":
            return None, "skipped_by_user", cart
        checkout = pick_active_page(rt, url)
        if checkout is not None:
            mca.register_alias(checkout.url)
            return checkout, "manual_checkout_reached", cart

    if not cart.get("in_cart") and not args.manual_assist:
        detection = await mca.detect_cloudflare_and_platform(rt.cdp_url, url)
        platform = detection.get("platform")
        if detection["page"] or detection["header_403"]:
            return None, "blocked_cloudflare", cart
        if platform not in mca.PLATFORM_UNKNOWN and platform != "Magento":
            return None, "platform_mismatch", cart
        return None, "cart_not_verified", cart

    if checkout is None:
        return None, "checkout_not_reached", cart
    return checkout, "checkout_reached", cart


async def start_recording(page: Any, video_path: Path, size: dict[str, int]) -> None:
    screencast = getattr(page, "screencast", None)
    if screencast is None:
        raise RuntimeError("page.screencast is not available: upgrade Playwright (pip install -U 'playwright>=1.59')")
    try:
        await page.evaluate(ae.CURSOR_JS)
    except Exception as exc:
        print(f"[warn] cursor overlay failed ({exc})")
    await screencast.start(path=str(video_path), size=size)


async def stop_recording(page: Any) -> None:
    await page.screencast.stop()


async def process_company(row: dict[str, Any], args: argparse.Namespace, get_runtime: Any) -> dict[str, Any]:
    name = row["company_name"]
    result: dict[str, Any] = {
        "company_name": name,
        "url": None,
        "status": row.get("status"),
        "run_status": "pending",
        "address_source": "db",
        "country": ae.COUNTRY_LABELS[0],
        "video_path": None,
        "video_url": None,
        "city_autofilled": None,
        "street_suggested": None,
        "scenario": None,
        "error": None,
    }
    try:
        row, source, problem = await asyncio.to_thread(ensure_address, name)
        result["address_source"] = source
        if problem:
            result["run_status"] = "no_website" if problem == "no_website" else "address_incomplete"
            result["error"] = problem
            return result
        address = {col: str(row[col]).strip() for col in ae.ADDRESS_COLUMNS}
        invalid = ae.address_problems(address)
        if invalid:
            result["run_status"] = "address_invalid"
            result["error"] = "; ".join(invalid)
            return result

        url = mca.normalize_url((row.get("web") or "").strip())
        result["url"] = url
        rt = await get_runtime()

        page, run_status, cart = await reach_checkout(rt, url, args)
        result["cart"] = cart
        if page is None:
            result["run_status"] = run_status
            return result

        await page.bring_to_front()
        if await ae.wait_for_field(page, "postcode", timeout=30) is None and args.manual_assist:
            ans = await wait_for_user(
                "  [manual assist] Поле индекса пока не видно — открой форму адреса и нажми Enter (или 's' для skip): "
            )
            if ans == "s":
                result["run_status"] = "skipped_by_user"
                return result
            page = pick_active_page(rt, url) or page
            await page.bring_to_front()

        if await ae.wait_for_field(page, "postcode", timeout=30) is None:
            result["run_status"] = "address_form_not_visible"
            return result

        postcode_field = await ae.find_field(page, "postcode")
        await postcode_field.scroll_into_view_if_needed()

        video_dir = Path(args.video_dir)
        video_dir.mkdir(parents=True, exist_ok=True)
        video_path = video_dir / f"{mca.sanitize_filename_part(name)}.webm"
        video_path.unlink(missing_ok=True)

        await start_recording(page, video_path, {"width": args.width, "height": args.height})
        try:
            print(f"  recording -> {video_path}")
            debug = None
            if args.debug_dir:

                async def debug(label: str, locator: Any) -> None:
                    await ae.dump_debug(page, locator, label, args.debug_dir, name)

            scenario = await ae.run_address_entry(page, address, log=print, debug=debug)
            await ae.show_result(page, args.end_hold)
        finally:
            try:
                await stop_recording(page)
            except Exception as stop_exc:
                print(f"[warn] stop_recording failed: {stop_exc}")

        result["scenario"] = scenario
        result["video_path"] = str(video_path)
        result["city_autofilled"] = scenario["city_autofilled"]
        result["street_suggested"] = scenario["street_suggested"]

        if scenario["error"]:
            result["error"] = scenario["error"]
            result["run_status"] = "scenario_error"
            return result

        city_ok = scenario["city_autofilled"] or bool(scenario["city_selected"])
        suggestions_ok = city_ok and scenario["street_suggested"]
        if args.strict_suggestions and not suggestions_ok:
            result["run_status"] = "scenario_incomplete"
            result["error"] = (
                f"suggestions not confirmed (city_autofilled={scenario['city_autofilled']}, "
                f"city_selected={scenario['city_selected']}, street_suggested={scenario['street_suggested']})"
            )
            return result

        if not video_path.is_file() or video_path.stat().st_size == 0:
            result["run_status"] = "video_missing"
            return result

        if not args.skip_upload:
            result["video_url"] = await asyncio.to_thread(
                video_client.UploadVideo, args.server, str(video_path), name
            )
        result["run_status"] = "ok"

        final_row = await asyncio.to_thread(fetch_company, name)
        if ae.address_complete(final_row) and final_row.get("status") != ST_OK:
            await asyncio.to_thread(set_status, name, ST_OK)
        else:
            await asyncio.to_thread(touch_company, name)
    except Exception as exc:
        result["run_status"] = "error"
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            result["status"] = (await asyncio.to_thread(fetch_company, name)).get("status")
        except Exception:
            pass
    return result


def parse_args() -> argparse.Namespace:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=".env")
    pre_args, _ = pre.parse_known_args()
    if pre_args.env_file and Path(pre_args.env_file).exists():
        load_dotenv(pre_args.env_file)
    else:
        load_dotenv()

    env = os.getenv
    parser = argparse.ArgumentParser(
        description="Record the address entry on the Magento checkout with the QWFV extension"
    )
    parser.add_argument("--env-file", default=pre_args.env_file)
    parser.add_argument("--company", help="process only this company")
    parser.add_argument("--limit", type=int, default=None, help="process at most N companies")
    parser.add_argument(
        "--extension-dir",
        default=env("QWFV_EXTENSION_DIR", "extensions/qwfv-integration-chrome-extension-1.0.0"),
    )
    parser.add_argument("--profile-dir", default=env("QWFV_PROFILE_DIR", ".chrome-profile"))
    parser.add_argument("--fresh-profile", action="store_true", help="delete the Chrome profile before starting")
    parser.add_argument("--manual-assist", action="store_true", help="pause for manual login/checkout if agent stops")
    parser.add_argument("--pre-login", action="store_true", help="pause before agent starts so you can log in first")
    parser.add_argument("--keep-cookies", action="store_true", help="do not clear cookies between sites")
    parser.add_argument("--server", default=env("QWFV_SERVER", "http://127.0.0.1:8000"))
    parser.add_argument("--video-dir", default=env("QWFV_VIDEO_DIR", "address_videos"))
    parser.add_argument("--width", type=int, default=int(env("QWFV_WIDTH", "1920")))
    parser.add_argument("--height", type=int, default=int(env("QWFV_HEIGHT", "1080")))
    parser.add_argument("--stop-on-first", action="store_true", help="stop after the first uploaded video")
    parser.add_argument("--output", default=env("QWFV_OUTPUT", "address_results.json"))
    parser.add_argument("--cdp-port", type=int, default=int(env("QWFV_CDP_PORT", "9222")))
    parser.add_argument(
        "--llm",
        default=env("MAGENTO_LLM", "auto"),
        choices=["auto", "deepseek", "openai", "anthropic", "google"],
    )
    parser.add_argument("--model", default=env("MAGENTO_MODEL", ""))
    parser.add_argument("--api-key", default=env("DEEPSEEK_API_KEY", ""))
    parser.add_argument("--max-steps", type=int, default=int(env("MAGENTO_MAX_STEPS", "40")))
    parser.add_argument("--timeout", type=int, default=int(env("MAGENTO_TIMEOUT", "300")))
    parser.add_argument(
        "--debug-dir",
        default=env("QWFV_DEBUG_DIR", ""),
        help="dump screenshots + DOM info here to tune the suggestion selectors",
    )
    parser.add_argument(
        "--end-hold",
        type=float,
        default=float(env("QWFV_END_HOLD", "5")),
        help="seconds the finished address stays on screen before the recording stops",
    )
    parser.add_argument("--skip-upload", action="store_true", help="record only, do not POST /upload")
    parser.add_argument(
        "--strict-suggestions",
        action="store_true",
        help="do not upload if city or street suggestion was not matched by selector",
    )
    parser.add_argument("--allow-missing-extension", action="store_true", help="do not abort if the extension is not detected")
    parser.add_argument("--dry-run", action="store_true", help="only list the companies that would be processed")
    return parser.parse_args()


async def amain(args: argparse.Namespace) -> list[dict[str, Any]]:
    await asyncio.to_thread(db.wait_for_db)
    await asyncio.to_thread(db.init_schema)
    rows = await asyncio.to_thread(fetch_companies, args.company, args.limit)
    print(f"{len(rows)} company(ies) without a video")
    if args.dry_run:
        for row in rows:
            missing = ae.missing_address_fields(row)
            print(f"  {row['company_name']}: web={row.get('web')!r} missing address fields: {missing or 'none'}")
        return []
    if not rows:
        return []

    extension_dir = ae.resolve_extension_dir(args.extension_dir)
    runtime: Runtime | None = None

    async def get_runtime() -> Runtime:
        nonlocal runtime
        if runtime is None:
            runtime = await start_runtime(args, extension_dir)
        return runtime

    results: list[dict[str, Any]] = []
    try:
        for index, row in enumerate(rows, start=1):
            print(f"[{index}/{len(rows)}] {row['company_name']}")
            result = await process_company(row, args, get_runtime)
            results.append(result)
            print(f"  -> {result['run_status']}" + (f" ({result['error']})" if result["error"] else ""))
            if args.stop_on_first and result["run_status"] == "ok":
                break
    finally:
        Path(args.output).write_text(
            json.dumps(results, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        await close_runtime(runtime)
    return results


def main() -> None:
    args = parse_args()
    results = asyncio.run(amain(args))
    if results:
        print(json.dumps(results, indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()