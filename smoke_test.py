#!/usr/bin/env python3
"""smoke_test.py — one file of plain functions with inline/synthetic-
fixture checks. No pytest, no conftest. `tests/test_smoke.py` wraps this
as a single pytest entry point so `pytest` also works, without a second
copy of the checks.

**Honesty note, read before trusting a green run** (same caveat as every
other family member's smoke_test.py). Most HTML fixtures below are
SYNTHETIC — hand-written to exercise the parsing code paths, but built to
match the REAL confirmed field names/shapes from a real live capture (see
shein_parser.py's module docstring and TESTING.md), not invented ones —
this is a stronger starting position than most sibling repos had on their
first build. `tests/fixtures/shein_risk_challenge_real.html` is a
scrubbed, REAL capture of the live bot-mitigation incident (not
synthetic); `tests/fixtures/shein_search_live_dress_20260921.json` is a
second, later REAL capture — a genuine `window.gbRawData` snapshot from a
clean (non-challenged) live search — used to prove `parse_search_results()`
round-trips through `output_writer.finish_run()` as a clean `complete` run
against real data, not just synthetic fixtures. A green run here proves
the architecture (exit codes, dedupe, precedence, credential redaction,
CLI validation, engines importing cleanly) AND that the confirmed data
shapes parse correctly against both synthetic AND real captured data — it
does NOT yet prove this repo's own engine scripts (browser launch, scroll
loop, retries) get the same treatment against the live site end-to-end;
both real captures so far came from the built-in browser-rendering tool,
not `playwright_scraper.py` itself (see TESTING.md — network egress to
shein.com and to the Chromium download CDN is currently blocked from both
this repo's cloud build environment and the linked device's own shell, so
that last step is still open).

Run directly: `python3 smoke_test.py`
"""
from __future__ import annotations

import asyncio
import inspect as _inspect
import json
import tempfile
from pathlib import Path

import captcha_solver
import diff_runs
import env_config
import output_writer
import proxy_pool
import puppeteer_scraper
import scraper_api_client
import selenium_scraper
import page_flow
import shein_challenge
import shein_parser as sp

try:
    import playwright_scraper
except Exception as exc:  # pragma: no cover — this import itself must never fail
    raise AssertionError(f"playwright_scraper must import cleanly even without playwright installed: {exc}") from exc

ROOT = Path(__file__).parent

RESULTS = []  # (name, ok, detail)


def check(name):
    """Runs the decorated function IMMEDIATELY (at module-load time) and
    records the outcome — same pattern as every other family member's
    smoke_test.py; every check function is named `_` because only RESULTS
    is ever read, nothing looks a check up by name."""
    def decorator(fn):
        try:
            fn()
            RESULTS.append((name, True, ""))
        except AssertionError as exc:
            RESULTS.append((name, False, str(exc)))
        except Exception as exc:  # a check that crashes is still a failure, not an uncaught traceback
            RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        except SystemExit as exc:  # a CLI helper exiting inside a check would otherwise end the whole suite silently
            RESULTS.append((name, False, f"SystemExit: {exc}"))
        return fn
    return decorator


def asyncio_run_maybe(mod, args):
    """playwright_scraper.run()/puppeteer_scraper.run() are coroutines;
    selenium_scraper.run() is plain sync."""
    result = mod.run(args)
    if _inspect.iscoroutine(result):
        return asyncio.run(result)
    return result


# --------------------------------------------------------------------------- #
# Engine import/CLI hygiene
# --------------------------------------------------------------------------- #
@check("engines import cleanly regardless of installed drivers")
def _():
    for mod in (playwright_scraper, selenium_scraper, puppeteer_scraper):
        assert hasattr(mod, "build_arg_parser")
        assert hasattr(mod, "run")


@check("each engine imports its driver at MODULE level, guarded by try/except ImportError")
def _():
    for path in ("playwright_scraper.py", "selenium_scraper.py", "puppeteer_scraper.py"):
        src = (ROOT / path).read_text(encoding="utf-8")
        assert "except ImportError as _IMPORT_ERROR" in src, f"{path}: missing guarded driver import"


@check("no forbidden overclaiming wording in any shipped .py/.md/.yml file")
def _():
    # Built from pieces so this file can be scanned too (the
    # check used to exempt its own file, where the phrases sat verbatim).
    anti = "anti" + "detect"
    banned = (
        "cloud" + " browser", anti + " browser", "2scraper " + anti + " browser",
        "gate." + "2prx.com", "--" + anti, anti + "_local_api",
    )
    exempt_names = {"CLAUDE" + ".md"}  # a local, untracked maintainer file, never shipped
    venvs = {p.parent for p in ROOT.rglob("pyvenv.cfg")}
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix not in (".py", ".md", ".html", ".toml", ".cfg", ".yml", ".yaml"):
            continue
        if path.name in exempt_names or path.name.startswith("2scraper"):
            continue
        if ".git" in path.parts or "__pycache__" in path.parts or any(v in path.parents for v in venvs):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore").lower()
        for phrase in banned:
            assert phrase not in text, f"{path.relative_to(ROOT)}: contains banned phrase {phrase!r}"


@check("all three engines expose the identical --flag set")
def _():
    def flag_set(mod):
        return {opt for a in mod.build_arg_parser()._actions for opt in a.option_strings if opt.startswith("--")}

    pw, se, pu = flag_set(playwright_scraper), flag_set(selenium_scraper), flag_set(puppeteer_scraper)
    all_engines = pw | se | pu
    for name, flags in (("playwright_scraper", pw), ("selenium_scraper", se), ("puppeteer_scraper", pu)):
        missing = all_engines - flags
        assert not missing, f"{name} is missing {sorted(missing)} that (an)other engine(s) define — flag sets have drifted apart"


@check("all three engines share the same default output filename stem")
def _():
    for mod in (playwright_scraper, selenium_scraper, puppeteer_scraper):
        assert mod._default_out("json") == "shein_results.json"


@check("all engines read window.gbRawData live via page evaluation, not just static HTML")
def _():
    evaluate_calls = {
        "playwright_scraper.py": "window.gbRawData",
        "selenium_scraper.py": "_GB_RAW_DATA_JS",
        "puppeteer_scraper.py": "window.gbRawData",
    }
    for path, needle in evaluate_calls.items():
        src = (ROOT / path).read_text(encoding="utf-8")
        assert needle in src, f"{path}: missing a live window.gbRawData read"


@check("all engines check the confirmed-real /risk/challenge redirect, not just an HTTP status")
def _():
    for path in ("playwright_scraper.py", "selenium_scraper.py", "puppeteer_scraper.py"):
        src = (ROOT / path).read_text(encoding="utf-8")
        assert "/risk/challenge" in src, f"{path}: missing the confirmed-real bot-mitigation redirect check"


@check("engines never request a robots.txt-disallowed path — _resolve_start_url filters it out")
def _():
    for mod in (playwright_scraper, selenium_scraper, puppeteer_scraper):
        url, _ = mod._resolve_start_url(mod.build_arg_parser().parse_args(["--url", "https://us.shein.com/cart/"]))
        assert url is None, f"{mod.__name__}: a disallowed path must never be attempted"


# --------------------------------------------------------------------------- #
# output_writer — exit codes / precedence / dedupe
# --------------------------------------------------------------------------- #
@check("exit codes and STATUS_BY_EXIT match the family contract exactly")
def _():
    expected = {0: "complete", 1: "crashed", 2: "bad_usage", 3: "blocked", 4: "empty", 5: "remote_api_error", 6: "partial"}
    assert output_writer.STATUS_BY_EXIT == expected


def _mk_product(sku, price=16.29, **kw):
    defaults = dict(
        sku=sku, source="shein.com", category="Women Mini Dresses", title="Solid Color Sleeveless Mini Dress",
        brand="Aloruh", price=price, currency="USD", price_source="embedded_json",
        product_url=f"https://us.shein.com/dress-p-{sku}.html", image_url=None, scraped_at="2026-09-21T00:00:00Z",
    )
    defaults.update(kw)
    return output_writer.Product(**defaults)


@check("finish_run: rows gathered by a run that did not finish are PARTIAL (6) with the cause in stop_reason — never 5/3 with a file (audit 2026-09-30 got exit 5 AND a written file). Rewrites the old pinned 'exit 5 with products' position deliberately.")
def _():
    cases = (
        (dict(blocked=True, remote_api_error=True), "remote_api_error"),
        (dict(blocked=False, remote_api_error=True), "remote_api_error"),
        (dict(blocked=True, remote_api_error=False), "blocked"),
        (dict(blocked=False, remote_api_error=False, failed_pages=[3]), "failed_pages"),
        (dict(blocked=False, remote_api_error=False, rejected_rows=2), "rejected_rows"),
    )
    for kw, reason in cases:
        with tempfile.TemporaryDirectory() as td:
            out = str(Path(td) / "out.json")
            kw = {"failed_pages": None, **kw}
            code = output_writer.finish_run(
                products=[_mk_product("1")], out_path=out, fmt="json", engine="test", url="u",
                pages_requested=3, pages_completed=2, allow_empty=False, started_at=0.0, **kw,
            )
            assert code == output_writer.EXIT_PARTIAL, (kw, code)
            assert Path(out).exists(), "already-collected products must still be written out"
            meta = json.loads(Path(f"{out}.meta.json").read_text())
            assert meta["status"] == "partial" and meta["stop_reason"] == reason, (kw, meta)
            if reason == "rejected_rows":
                assert meta["rejected_rows"] == 2
    with tempfile.TemporaryDirectory() as td:
        out = str(Path(td) / "z.json")
        code = output_writer.finish_run(
            products=[], out_path=out, fmt="json", engine="test", url="u", pages_requested=1, pages_completed=0,
            failed_pages=None, blocked=False, remote_api_error=True, allow_empty=False, started_at=0.0,
        )
        assert code == output_writer.EXIT_REMOTE_API_ERROR and not Path(out).exists(), "5 promises no file"


@check("finish_run precedence: blocked+zero-products respects --allow-empty for WHETHER to write, never for the STATUS")
def _():
    with tempfile.TemporaryDirectory() as td:
        out_a = str(Path(td) / "a.json")
        code = output_writer.finish_run(
            products=[], out_path=out_a, fmt="json", engine="test", url="u",
            pages_requested=1, pages_completed=1, failed_pages=[2],
            blocked=True, remote_api_error=False, allow_empty=True, started_at=0.0,
        )
        assert code == output_writer.EXIT_BLOCKED
        assert Path(out_a).exists(), "--allow-empty means a zero-product outcome DOES get written"
        meta = json.loads(Path(f"{out_a}.meta.json").read_text())
        assert meta["status"] == "blocked", "--allow-empty must never launder this into 'complete'"

        out_b = str(Path(td) / "b.json")
        code = output_writer.finish_run(
            products=[], out_path=out_b, fmt="json", engine="test", url="u",
            pages_requested=1, pages_completed=1, failed_pages=[2],
            blocked=True, remote_api_error=False, allow_empty=False, started_at=0.0,
        )
        assert code == output_writer.EXIT_BLOCKED
        assert not Path(out_b).exists(), "without --allow-empty, a zero-product outcome writes nothing"


@check("finish_run: zero products without --allow-empty writes neither file nor sidecar")
def _():
    with tempfile.TemporaryDirectory() as td:
        out = str(Path(td) / "out.json")
        code = output_writer.finish_run(
            products=[], out_path=out, fmt="json", engine="test", url="u",
            pages_requested=1, pages_completed=1, failed_pages=None,
            blocked=False, remote_api_error=False, allow_empty=False, started_at=0.0,
        )
        assert code == output_writer.EXIT_ZERO_PRODUCTS
        assert not Path(out).exists()
        assert not Path(f"{out}.meta.json").exists()


@check("finish_run: partial (failed pages, some products) writes output and reports EXIT_PARTIAL")
def _():
    with tempfile.TemporaryDirectory() as td:
        out = str(Path(td) / "out.json")
        code = output_writer.finish_run(
            products=[_mk_product("1")], out_path=out, fmt="json", engine="test", url="u",
            pages_requested=2, pages_completed=1, failed_pages=[2],
            blocked=False, remote_api_error=False, allow_empty=False, started_at=0.0,
        )
        assert code == output_writer.EXIT_PARTIAL
        assert Path(out).exists()
        meta = json.loads(Path(f"{out}.meta.json").read_text())
        assert meta["status"] == "partial"


@check("finish_run: a clean run with products writes output and reports EXIT_OK/complete")
def _():
    with tempfile.TemporaryDirectory() as td:
        out = str(Path(td) / "out.json")
        code = output_writer.finish_run(
            products=[_mk_product("1"), _mk_product("2")], out_path=out, fmt="json", engine="test", url="u",
            pages_requested=1, pages_completed=1, failed_pages=None,
            blocked=False, remote_api_error=False, allow_empty=False, started_at=0.0,
        )
        assert code == output_writer.EXIT_OK
        data = json.loads(Path(out).read_text())
        assert len(data) == 2


@check("Product field order: family-common fields first, shein-specific fields after")
def _():
    expected_head = [
        "sku", "source", "category", "title", "brand", "price", "currency",
        "price_source", "product_url", "image_url", "scraped_at",
    ]
    assert output_writer.PRODUCT_FIELD_NAMES[: len(expected_head)] == expected_head
    tail = output_writer.PRODUCT_FIELD_NAMES[len(expected_head):]
    for name in ("original_price", "discount_pct", "rating", "review_count", "store_code", "in_stock", "is_clearance", "quickship"):
        assert name in tail, f"missing shein-specific field {name!r}"


@check("merge_pages dedupes by sku, last-write-wins, in PAGE order not arrival order")
def _():
    page1 = [_mk_product("1", price=10.00), _mk_product("2", price=20.00)]
    page2 = [_mk_product("1", price=15.00), _mk_product("3", price=30.00)]  # "1" price changed
    merged = output_writer.merge_pages([page1, page2])
    skus = [p.sku for p in merged]
    assert skus == ["1", "2", "3"], f"expected page-order with new items appended, got {skus}"
    p1 = next(p for p in merged if p.sku == "1")
    assert p1.price == 15.00, "later page's value must win for a repeated sku"


@check("write_csv writes a header even for zero rows")
def _():
    with tempfile.TemporaryDirectory() as td:
        out = str(Path(td) / "out.csv")
        output_writer.write_csv([], out)
        text = Path(out).read_text()
        assert text.strip() != ""
        assert "sku" in text.splitlines()[0]


# --------------------------------------------------------------------------- #
# proxy_pool — parsing, redaction, dead-marking (family-shared, unmodified)
# --------------------------------------------------------------------------- #
@check("proxy_pool rejects a malformed proxy string with ProxyParseError")
def _():
    try:
        proxy_pool.load_proxies("not a proxy!!", None)
        raise AssertionError("expected ProxyParseError")
    except proxy_pool.ProxyParseError:
        pass


@check("proxy_pool parses a credentialed proxy and masks it in logs")
def _():
    proxies = proxy_pool.load_proxies("http://user:secretpass@host.example:8080", None)
    assert len(proxies) == 1
    p = proxies[0]
    assert p.has_auth
    masked = p.masked()
    assert "secretpass" not in masked
    assert "user" not in masked, masked  # the login is hidden too
    assert "host.example" in masked


@check("proxy_pool.redact_credentials strips login:password out of an arbitrary string")
def _():
    raw = "connect failed: ws://myuser:mysecret@cb.2captcha.com:9222 (5 attempts)"
    redacted = proxy_pool.redact_credentials(raw)
    assert "mysecret" not in redacted
    assert "myuser" not in redacted


# --------------------------------------------------------------------------- #
# captcha_solver — generic detection (family-shared, unmodified) + the
# real, shein-specific incident
# --------------------------------------------------------------------------- #
@check("captcha_solver.detect_from_html finds generic bot-challenge markers")
def _():
    assert captcha_solver.detect_from_html("<html>please complete the g-recaptcha below</html>")
    assert not captcha_solver.detect_from_html("<html><body>ordinary page, no widgets</body></html>")


@check("BOT_CHALLENGE_MARKERS matches the real, captured SHEIN risk/challenge incident (2026-09-21), not a guess")
def _():
    # Updated once a real shein.com block page existed to check against
    # (see shein_parser.py's module docstring for the full incident).
    # Unlike every prior family incident, the GENERIC detector does NOT
    # catch this one on its own (SHEIN's own gateway carries no vendor
    # string the generic list knows about) — these markers are the ONLY
    # detection path, not corroboration, so this check matters more here
    # than in a sibling repo's equivalent.
    real_block_fixture = (ROOT / "tests" / "fixtures" / "shein_risk_challenge_real.html").read_text(encoding="utf-8")
    assert sp.BOT_CHALLENGE_MARKERS, "the real incident below should have left at least one marker"
    # BOT_CHALLENGE_MARKERS now covers TWO distinct real incidents (see
    # shein_parser.py's module docstring) — this fixture is only the
    # /risk/challenge one, so only ITS markers are asserted against it;
    # the /risk/action/limit marker gets its own check below.
    risk_challenge_markers = ("/risk/challenge", "captcha_type=909")
    for marker in risk_challenge_markers:
        assert marker in sp.BOT_CHALLENGE_MARKERS, f"{marker!r} unexpectedly dropped from BOT_CHALLENGE_MARKERS"
        assert marker.lower() in real_block_fixture.lower(), f"{marker!r} does not match the actual captured incident"
    assert captcha_solver.detect_from_html(real_block_fixture, sp.BOT_CHALLENGE_MARKERS), (
        "detect_from_html must flag the real captured risk/challenge page as a block, with extra_markers passed"
    )
    assert not captcha_solver.detect_from_html(real_block_fixture), (
        "confirms the GENERIC markers alone do NOT catch this incident — extra_markers is load-bearing here, "
        "not just corroboration, unlike every prior family incident"
    )


@check("BOT_CHALLENGE_MARKERS/RISK_GATEWAY_URL_MARKERS also cover /risk/action/limit — the rate-limit incident found on Roman's own first live engine run (added 2026-09-21)")
def _():
    # Real URL from a live playwright_scraper.py run, not a browser-
    # rendering tool this time: https://us.shein.com/risk/action/limit
    # ?risk-id=E4913845744991097345 — see shein_parser.py's module
    # docstring, "RESOLVED minutes later" section, for the full incident.
    # No real scrubbed HTML capture is committed here (unlike the
    # /risk/challenge fixture) — the actual page carries third-party
    # tracker/analytics noise not worth preserving just to prove a path
    # marker matches; the marker itself is the load-bearing thing.
    assert "/risk/action/limit" in sp.BOT_CHALLENGE_MARKERS
    assert "/risk/action/limit" in sp.RISK_GATEWAY_URL_MARKERS
    assert "/risk/challenge" in sp.RISK_GATEWAY_URL_MARKERS

    real_rate_limit_url = "https://us.shein.com/risk/action/limit?risk-id=E4913845744991097345"
    assert any(marker in real_rate_limit_url for marker in sp.RISK_GATEWAY_URL_MARKERS), (
        "an engine's page.url/current_url check must flag the real rate-limit redirect as blocked"
    )
    # risk-id= alone must NOT be a marker (see the module-docstring note on
    # why) — it's shared across both incidents, so using it standalone
    # would be a false-positive risk on any URL from either gateway with
    # a DIFFERENT, as-yet-unseen path.
    assert not any(m == "risk-id=" for m in sp.BOT_CHALLENGE_MARKERS)

    synthetic_rate_limit_html = (
        "<!DOCTYPE html><html><head><title></title></head>"
        "<body>window.location = 'https://us.shein.com/risk/action/limit?risk-id=abc123'</body></html>"
    )
    assert captcha_solver.detect_from_html(synthetic_rate_limit_html, sp.BOT_CHALLENGE_MARKERS)
    assert not captcha_solver.detect_from_html(synthetic_rate_limit_html), (
        "confirms the GENERIC markers alone do not catch this one either, same as /risk/challenge"
    )
    assert captcha_solver.identify_widget(synthetic_rate_limit_html) is None, (
        "there is nothing to solve on a rate-limit page — identify_widget finding nothing is correct, "
        "not a gap, and solve_when_blocked's 'detected_unidentified_widget' branch is what an engine "
        "sees for it"
    )


@check("captcha_solver.identify_widget extracts a Turnstile sitekey")
def _():
    html = '<div class="cf-turnstile" data-sitekey="0x4AAA_example"></div>'
    signal = captcha_solver.identify_widget(html)
    assert signal is not None
    assert signal.captcha_type == captcha_solver.CaptchaType.CLOUDFLARE_TURNSTILE
    assert signal.sitekey == "0x4AAA_example"


@check("captcha_solver.identify_widget finds a reCAPTCHA v2 sitekey that lives in a JS config var, not static markup (added 2026-09-21, live on shein.com — see README 'Known limitations')")
def _():
    # Real shape confirmed live via the built-in browser tool, 2026-09-21,
    # in direct response to Roman asking whether other captcha vendors
    # might be in play besides the suspected GeeTest one: shein.com loads
    # https://www.google.com/recaptcha/api.js and has a live
    # window.grecaptcha v2 object (render/execute/getResponse/reset/
    # ready — confirmed NOT .enterprise) on every ordinary page, but the
    # real sitekey (window.gbCommonInfo.GOOGLE_VERIFY_SITEKEY =
    # "6LcoBR4UAAAAAIi5xU3U_q37C3nFaSckeMaT-P5j") lives only in a JS
    # config object, never in a static `<div class="g-recaptcha"
    # data-sitekey="...">` — the ONLY shape _SITEKEY_PATTERNS[RECAPTCHA_V2]
    # could see before this fix, meaning the old code would have silently
    # never even DETECTED this real, live, confirmed captcha vendor.
    html = (
        '<script src="https://www.google.com/recaptcha/api.js" async></script>'
        '<script>window.gbCommonInfo = {"GOOGLE_VERIFY_SITEKEY":'
        '"6LcoBR4UAAAAAIi5xU3U_q37C3nFaSckeMaT-P5j","OTHER_KEY":1};</script>'
    )
    signal = captcha_solver.identify_widget(html)
    assert signal is not None, "must detect the sitekey even though it's not in static markup"
    assert signal.captcha_type == captcha_solver.CaptchaType.RECAPTCHA_V2
    assert signal.sitekey == "6LcoBR4UAAAAAIi5xU3U_q37C3nFaSckeMaT-P5j"

    # The v3 loader (sitekey in the `render=` query param) must still win
    # when it's the one actually present — this fallback must not steal
    # v3's own, more specific signal.
    html_v3 = '<script src="https://www.google.com/recaptcha/api.js?render=6LcoBR4UAAAAAIi5xU3U_q37C3nFaSckeMaT-P5j"></script>'
    signal_v3 = captcha_solver.identify_widget(html_v3)
    assert signal_v3.captcha_type == captcha_solver.CaptchaType.RECAPTCHA_V3

    # No false positive: a sitekey-shaped string with no recaptcha loader
    # anywhere on the page must not fire — this is a fallback GATED on the
    # loader being present, not an unconditional sitekey-shaped-string
    # scan of the whole page.
    html_no_loader = "<p>unrelated id 6LcoBR4UAAAAAIi5xU3U_q37C3nFaSckeMaT-P5j in some other context</p>"
    assert captcha_solver.identify_widget(html_no_loader) is None


@check("captcha_solver GeeTest support (added 2026-09-21, see module docstring): v4 and v3 both identify and build the correct 2Captcha task")
def _():
    # These two HTML shapes are UNCONFIRMED best-effort (GeeTest's own
    # public integration docs), not a real shein.com capture — see
    # captcha_solver.py's module-level comment above _GEETEST_V4_ID_PATTERNS.
    # This test only proves the plumbing (extraction -> task payload)
    # works for the documented shape, not that shein.com's real widget
    # matches it.
    v4_html = '<div class="geetest_captcha_button" data-captcha-id="0123456789abcdef0123456789abcdef"></div>'
    v4_signal = captcha_solver.identify_widget(v4_html)
    assert v4_signal is not None
    assert v4_signal.captcha_type == captcha_solver.CaptchaType.GEETEST_V4
    assert v4_signal.captcha_id == "0123456789abcdef0123456789abcdef"
    v4_task = captcha_solver._task_payload(v4_signal, "https://us.shein.com/pdsearch/dress/", proxyless=True)
    assert v4_task == {
        "type": "GeeTestV4TaskProxyless",
        "websiteURL": "https://us.shein.com/pdsearch/dress/",
        "captchaId": "0123456789abcdef0123456789abcdef",
    }

    v3_html = "<script>initGeetest({gt: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', challenge: 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'});</script>"
    v3_signal = captcha_solver.identify_widget(v3_html)
    assert v3_signal is not None
    assert v3_signal.captcha_type == captcha_solver.CaptchaType.GEETEST_V3
    assert v3_signal.gt == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert v3_signal.challenge == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    v3_task = captcha_solver._task_payload(v3_signal, "https://us.shein.com/pdsearch/dress/", proxyless=True)
    assert v3_task == {
        "type": "GeeTestTaskProxyless",
        "websiteURL": "https://us.shein.com/pdsearch/dress/",
        "gt": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "challenge": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    }

    # A page with neither shape (e.g. this repo's own real
    # shein_risk_challenge_real.html capture, which never got as far as
    # rendering an actual widget) correctly finds nothing to solve.
    assert captcha_solver.identify_widget("<html><body>plain page</body></html>") is None


@check("scraper_api_client.solve_and_wait falls back to a JSON-encoded solution for a multi-field result (GeeTest), instead of crashing")
def _():
    # GeeTest's solution has no single token/gRecaptchaResponse field
    # (see scraper_api_client.solve_and_wait's docstring) — this proves
    # the fallback path returns something usable rather than raising
    # TwoCaptchaError the way it would have before this change.
    client = scraper_api_client.TwoCaptchaClient(api_key="fake-key-for-test")

    class _FakeCreated:
        task_id = 1

    def _fake_create_task(task):
        return _FakeCreated()

    def _fake_get_task_result(created):
        return {
            "status": "ready",
            "solution": {
                "lot_number": "20260921aaaa",
                "pass_token": "bbbb",
                "gen_time": "1789990000",
                "captcha_output": "cccc",
            },
        }

    client.create_task = _fake_create_task
    client.get_task_result = _fake_get_task_result
    result = client.solve_and_wait({"type": "GeeTestV4TaskProxyless"}, poll_interval=0)
    parsed = json.loads(result)
    assert parsed["lot_number"] == "20260921aaaa"
    assert parsed["pass_token"] == "bbbb"


@check("captcha_solver.build_injection_script (added 2026-09-21, closing the injection gap Roman flagged): correct JS per widget type, None where there's no generic injection point")
def _():
    # Same honesty caveat as everywhere else in this file: these are each
    # widget's own STANDARD, publicly-documented client-integration
    # convention, never anything confirmed against a real shein.com (or
    # any family-site) widget capture — see build_injection_script's own
    # docstring. This check only proves the JS TEXT is built correctly
    # for a given (captcha_type, solution) pair, not that any real widget
    # actually reads the field/callback it targets.
    turnstile = captcha_solver.build_injection_script(captcha_solver.CaptchaType.CLOUDFLARE_TURNSTILE, "tok-abc")
    assert turnstile is not None
    assert "cf-turnstile-response" in turnstile
    assert json.dumps("tok-abc") in turnstile

    recaptcha_v2 = captcha_solver.build_injection_script(captcha_solver.CaptchaType.RECAPTCHA_V2, "tok-def")
    assert recaptcha_v2 is not None
    assert "g-recaptcha-response" in recaptcha_v2
    assert json.dumps("tok-def") in recaptcha_v2

    hcaptcha = captcha_solver.build_injection_script(captcha_solver.CaptchaType.HCAPTCHA, "tok-ghi")
    assert hcaptcha is not None
    assert "h-captcha-response" in hcaptcha

    # reCAPTCHA v3 is invisible and its token is typically consumed
    # straight into the SITE'S OWN JS (often an XHR), never read back off
    # a DOM element — guessing site-specific consumption code would
    # violate this shared module's own no-site-knowledge charter, so this
    # deliberately returns None rather than a script that does nothing.
    assert captcha_solver.build_injection_script(captcha_solver.CaptchaType.RECAPTCHA_V3, "tok-jkl") is None

    # GeeTest's solution is several fields together (see
    # scraper_api_client.solve_and_wait's docstring) — the injection
    # script must JSON.parse the JSON-encoded solution string and try
    # both prefixed/unprefixed field-name conventions.
    v3_solution = json.dumps({"challenge": "chal1", "validate": "val1", "seccode": "sec1"})
    geetest_v3 = captcha_solver.build_injection_script(captcha_solver.CaptchaType.GEETEST_V3, v3_solution)
    assert geetest_v3 is not None
    assert "geetest_challenge" in geetest_v3 and "geetest_validate" in geetest_v3 and "geetest_seccode" in geetest_v3
    assert "JSON.parse" in geetest_v3

    v4_solution = json.dumps({"captcha_id": "cid1", "lot_number": "lot1", "pass_token": "pt1", "gen_time": "gt1", "captcha_output": "co1"})
    geetest_v4 = captcha_solver.build_injection_script(captcha_solver.CaptchaType.GEETEST_V4, v4_solution)
    assert geetest_v4 is not None
    assert "__2captcha_geetest_v4_solution" in geetest_v4
    assert "geetest_v4_solved" in geetest_v4


@check("all three engines actually call build_injection_script from their 'solved' branch — the gap Roman asked about ('в любых случаях использование решения должно быть') stays closed, not silently regressed")
def _():
    for path in ("playwright_scraper.py", "selenium_scraper.py", "puppeteer_scraper.py"):
        src = (ROOT / path).read_text(encoding="utf-8")
        assert "build_injection_script" in src, f"{path} no longer imports/calls build_injection_script"
        assert "CaptchaType(result[\"captcha_type\"])" in src, f"{path} doesn't build a CaptchaType from the solved result"


@check("BEHAVIORAL proof (not just structural) of the same fix: solve_when_blocked with the OLD search-page-shaped count_product_links default (sp.count_result_cards, always 0 on a product page) misreads a COMPLETELY NORMAL product page as '0 products present' the instant any generic marker is on it — and the confirmed-real, site-wide reCAPTCHA v2 loader (README 'Known limitations') is exactly such a marker. That would have meant every single product-page scrape either logged a false 'unidentified widget' warning, or — if a real sitekey happens to also be on the page (also confirmed common) — actually called 2Captcha's PAID createTask API against a page that was never blocked at all. The product-page-shaped count (did sp.parse_product_page() succeed?) correctly recognises the page is fine and skips solving entirely.")
def _():
    html = (
        '<html><head>'
        '<script src="https://www.google.com/recaptcha/api.js"></script>'
        '<script type="application/ld+json">'
        '{"@context":"https://schema.org","@type":"ProductGroup","name":"Test Dress",'
        '"hasVariant":[{"@type":"Product","sku":"33704388","name":"Test Dress",'
        '"offers":{"@type":"Offer","price":"19.99","priceCurrency":"USD"}}]}'
        '</script></head><body>real product content here</body></html>'
    )

    class _FakeClient:
        api_key = "fake"

    assert captcha_solver.detect_from_html(html, sp.BOT_CHALLENGE_MARKERS), "test fixture must trip the marker check"
    assert sp.count_result_cards(html) == 0, "a product page must have zero search-result cards, by definition"
    assert sp.parse_product_page(html, url="https://x"), "test fixture must parse as a real product"

    old_shape = captcha_solver.solve_when_blocked(
        client=_FakeClient(), page_url="https://x", html=html,
        count_product_links=sp.count_result_cards, extra_markers=sp.BOT_CHALLENGE_MARKERS,
    )
    new_shape = captcha_solver.solve_when_blocked(
        client=_FakeClient(), page_url="https://x", html=html,
        count_product_links=lambda h: 1 if sp.parse_product_page(h, url="https://x") else 0,
        extra_markers=sp.BOT_CHALLENGE_MARKERS,
    )
    assert old_shape["action"] != "skipped_products_present", (
        "this assertion documents the OLD bug shape, not a requirement — if this ever starts "
        "failing it means sp.count_result_cards started recognising product pages, which would "
        "make the whole fix (and this test) moot, not broken"
    )
    assert new_shape["action"] == "skipped_products_present", (
        f"product-page-shaped count_product_links must recognise a normal, already-parsing "
        f"product page and skip solving — got {new_shape['action']!r} instead"
    )


# --------------------------------------------------------------------------- #
# env_config — SHEIN_* keys, placeholder detection, precedence (family-shared)
# --------------------------------------------------------------------------- #
@check("env_config.ENV_KEYS matches .env.example exactly, in both directions")
def _():
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    documented = {line.split("=", 1)[0] for line in example.splitlines() if "=" in line and not line.startswith("#")}
    assert documented == set(env_config.ENV_KEYS), (documented, set(env_config.ENV_KEYS))


@check("env_config uses SHEIN_ prefixed keys, not a leftover LIDL_/other-site name")
def _():
    for key in env_config.ENV_KEYS:
        assert key == "TWOCAPTCHA_KEY" or key.startswith("SHEIN_"), f"unexpected env key {key!r}"


@check("env_config._is_placeholder treats a braced {...} fragment as unset")
def _():
    assert env_config._is_placeholder("")
    assert env_config._is_placeholder(None)
    assert env_config._is_placeholder("{login}-zone-scraping_browser:{password}@cb.2captcha.com")
    assert not env_config._is_placeholder("a-real-looking-value-123")


@check("env_config.apply_env never overrides an explicitly-set CLI flag")
def _():
    import argparse
    import os as _os
    ns = argparse.Namespace(proxy="http://explicit:pass@host:1")
    _os.environ["SHEIN_PROXY"] = "http://from-env:pass@host:2"
    try:
        env_config.apply_env(ns, dotenv_path="/nonexistent/.env")
        assert ns.proxy == "http://explicit:pass@host:1"
    finally:
        del _os.environ["SHEIN_PROXY"]


# --------------------------------------------------------------------------- #
# shein_parser — URL building, sku, confirmed-real embedded state, JSON-LD,
# DOM fallback, robots.txt
# --------------------------------------------------------------------------- #
@check("search_url builds the confirmed-real /pdsearch/<query>/ URL, query takes priority over category")
def _():
    url = sp.search_url(query="summer dress", category_path="Women Jeans-c-1934.html")
    assert url == "https://us.shein.com/pdsearch/summer%20dress/"


@check("search_url builds the confirmed-real {Category}-c-{id}.html URL when no query is given")
def _():
    url = sp.search_url(category_path="Women Jeans-c-1934.html")
    assert url == "https://us.shein.com/Women Jeans-c-1934.html"


@check("search_url raises without a query or category")
def _():
    try:
        sp.search_url()
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


@check("diagnose_unexpected_page (added 2026-09-21, prompted by Roman's own first live engine run) distinguishes a real search page from a page that clearly isn't one")
def _():
    # The real shape found live: a fresh, cookie-less Playwright context's
    # first request to a confirmed-correct /pdsearch/ URL got a page with
    # an EMPTY <title> and no bffProductsInfo/pdsearch marker anywhere —
    # not a /risk/challenge redirect, not a >=400 status, just... a
    # different page. This is a reduced, clearly-synthetic reproduction of
    # that real shape's DIAGNOSTIC SURFACE (title + marker presence), not
    # a scrub of the actual ~1.58MB capture (which carries third-party
    # tracker noise not worth committing here) — see
    # shein_parser.diagnose_unexpected_page's own docstring for the real
    # incident this documents.
    not_a_search_page = "<!DOCTYPE html><html><head><title></title></head><body>some other shein.com page, no search markers here</body></html>"
    diag = sp.diagnose_unexpected_page(not_a_search_page)
    assert "title=''" in diag
    assert "search-page-markers-present=False" in diag

    real_search_page = '<html><head><title>Search summer dress | SHEIN USA</title></head><body><script>window.gbRawData={"results":{"bffProductsInfo":{"products":[]}}}</script></body></html>'
    diag2 = sp.diagnose_unexpected_page(real_search_page)
    assert "Search summer dress" in diag2
    assert "search-page-markers-present=True" in diag2


@check("product_url builds the confirmed-real {slug}-p-{goods_id}.html shape")
def _():
    url = sp.product_url("dsbayvkj", "33704388")
    assert url == "https://us.shein.com/dsbayvkj-p-33704388.html"


@check("make_sku prefers goods_id over a URL fingerprint, and is deterministic")
def _():
    a = sp.make_sku("458057728", "https://us.shein.com/x-p-458057728.html")
    b = sp.make_sku("458057728", "https://us.shein.com/y-p-458057728.html")
    assert a == b == "458057728"
    c1 = sp.make_sku(None, "https://us.shein.com/dress-p-1.html")
    c2 = sp.make_sku(None, "https://us.shein.com/dress-p-1.html")
    c3 = sp.make_sku(None, "https://us.shein.com/other-p-2.html")
    assert c1 == c2, "same URL must fingerprint to the same sku across runs"
    assert c1 != c3


@check("is_disallowed_path matches every real robots.txt Disallow prefix")
def _():
    for path in ("/user/settings", "/cart/", "/geetest/foo", "/atomic/x", "/abt/userinfo", "/aimtell-worker.js", "/coupon/getCouponListForOrder"):
        assert sp.is_disallowed_path(path), f"{path} should be disallowed"
        assert sp.is_disallowed_path(f"https://us.shein.com{path}")
    assert not sp.is_disallowed_path("/pdsearch/dress/")
    assert not sp.is_disallowed_path("/dsbayvkj-p-33704388.html")


# window.gbRawData fixture — field NAMES and SHAPE match the real 2026-09-21
# capture exactly (see shein_parser.py module docstring); the actual
# product/brand/price VALUES are invented for this test row.
_GB_RAW_DATA_FIXTURE = {
    "currency": "USD",
    "results": {
        "sum": 2,
        "bffProductsInfo": {
            "result_count": 2,
            "products": [
                {
                    "goods_id": "111111111",
                    "goods_sn": "sz111111111",
                    "goods_name": "Test Floral Print {Wrap} Dress",  # deliberately contains braces
                    "goods_url_name": "Test-Floral-Print-Wrap-Dress",
                    "goods_img": "//img.ltwebstatic.com/example1.jpg",
                    "cat_id": "12475",
                    "cate_name": "Women Mini Dresses",
                    "store_code": "9998887",
                    "retailPrice": {"amount": "25.00", "amountWithSymbol": "$25.00"},
                    "salePrice": {"amount": "19.99", "amountWithSymbol": "$19.99"},
                    "retailDiscountPercent": "20",
                    "premiumFlagNew": {"brandName": "TestBrand"},
                    "is_on_sale": 1,
                    "soldOutStatus": False,
                    "stock": "5",
                    "is_clearance": "0",
                    "quickship": "1",
                    "comment_rank_average": "4.71",
                    "comment_num": 128,
                },
                {
                    "goods_id": "222222222",
                    "goods_sn": "sz222222222",
                    "goods_name": "Test Solid Tank Top",
                    "goods_url_name": "Test-Solid-Tank-Top",
                    "goods_img": "//img.ltwebstatic.com/example2.jpg",
                    "cat_id": "12480",
                    "cate_name": "Women Tank Tops",
                    "store_code": "9998888",
                    "retailPrice": {"amount": "12.00", "amountWithSymbol": "$12.00"},
                    "salePrice": {"amount": "12.00", "amountWithSymbol": "$12.00"},
                    "retailDiscountPercent": "0",
                    "premiumFlagNew": {"brandName": "SHEIN"},
                    "is_on_sale": 0,
                    "soldOutStatus": True,
                    "stock": "0",
                    "is_clearance": "0",
                    "quickship": "0",
                    "comment_rank_average": "4.20",
                    "comment_num": 9,
                },
            ],
        },
    },
}

_SEARCH_PAGE_HTML = (
    "<html><head><title>Search test</title></head><body>"
    "<script>window.gbRawData = " + json.dumps(_GB_RAW_DATA_FIXTURE) + ";</script>"
    "</body></html>"
)


@check("_extract_balanced_json_assignment correctly parses a nested object with braces inside a string value")
def _():
    # The first product's title deliberately contains literal { } characters
    # — a naive non-greedy regex over "window.gbRawData = {...}" would
    # truncate at the FIRST closing brace and fail to parse at all.
    data = sp.extract_gb_raw_data(_SEARCH_PAGE_HTML)
    assert data is not None
    assert data["results"]["bffProductsInfo"]["products"][0]["goods_name"] == "Test Floral Print {Wrap} Dress"


@check("parse_search_results uses window.gbRawData as the PRIMARY source, both from a passed-in dict and from HTML text")
def _():
    # Path A: raw_data passed directly (the engines' live page.evaluate() path)
    result_a = sp.parse_search_results("<html></html>", max_results=10, raw_data=_GB_RAW_DATA_FIXTURE)
    assert result_a.source_used == "gb_raw_data"
    assert len(result_a.products) == 2
    assert result_a.total_available == 2

    # Path B: extracted from raw HTML text (the offline/fallback path)
    result_b = sp.parse_search_results(_SEARCH_PAGE_HTML, max_results=10)
    assert result_b.source_used == "gb_raw_data"
    assert len(result_b.products) == 2

    p = next(p for p in result_a.products if p.sku == "111111111")
    assert p.title == "Test Floral Print {Wrap} Dress"
    assert p.category == "Women Mini Dresses"
    assert p.brand == "TestBrand"
    assert p.price == 19.99
    assert p.original_price == 25.00
    assert p.discount_pct == 20.0
    assert p.currency == "USD"
    assert p.price_source == "embedded_json"
    assert p.rating == 4.71
    assert p.review_count == 128
    assert p.store_code == "9998887"
    assert p.in_stock is True
    assert p.is_clearance is False
    assert p.quickship is True
    assert p.product_url == "https://us.shein.com/Test-Floral-Print-Wrap-Dress-p-111111111.html"
    assert p.image_url == "https://img.ltwebstatic.com/example1.jpg"

    sold_out = next(p for p in result_a.products if p.sku == "222222222")
    assert sold_out.in_stock is False
    assert sold_out.original_price is None, "same as sale price — not a real 'was' price, correctly omitted"


@check("parse_search_results against a REAL live capture (2026-09-21, tests/fixtures/shein_search_live_dress_20260921.json) round-trips through finish_run() as a clean complete run")
def _():
    # Unlike every other fixture in this file, this one is not synthetic —
    # it's a real window.gbRawData snapshot fetched live from
    # https://us.shein.com/pdsearch/dress/ (see the fixture's own
    # "_provenance" field). This is this repo's first end-to-end
    # confirmation that shein_parser.py's PRIMARY path produces a clean,
    # complete output_writer.finish_run() result against genuinely fresh
    # live data, not just against a hand-built fixture — see CHANGELOG.md.
    real = json.loads((ROOT / "tests" / "fixtures" / "shein_search_live_dress_20260921.json").read_text(encoding="utf-8"))
    assert "_provenance" in real, "this fixture should carry its own provenance note"

    result = sp.parse_search_results("", max_results=10, raw_data=real)
    assert result.source_used == "gb_raw_data"
    assert len(result.products) == 10
    assert result.total_available and result.total_available > 10000, (
        "the real query this was captured from had tens of thousands of matches"
    )

    # Every real row parsed to a plausible product — never a null-filled
    # row silently passed off as a match (same check TESTING.md step 2
    # tells a contributor to do by hand; this makes it a permanent
    # regression test instead of a one-time manual read).
    for p in result.products:
        assert p.sku and p.sku.isdigit()
        assert p.source == "shein.com"
        assert p.title
        assert p.price is not None and p.price > 0
        assert p.currency == "USD"
        assert p.price_source == "embedded_json"
        assert p.product_url and p.product_url.startswith("https://us.shein.com/")
        assert p.in_stock is True  # every product in this real batch was in stock

    with tempfile.TemporaryDirectory() as tmp:
        out_path = str(Path(tmp) / "shein_live10.json")
        exit_code = output_writer.finish_run(
            products=result.products,
            out_path=out_path,
            fmt="json",
            engine="playwright",
            url="https://us.shein.com/pdsearch/dress/",
            pages_requested=1,
            pages_completed=1,
            failed_pages=[],
            blocked=False,
            remote_api_error=False,
            allow_empty=False,
            started_at=0.0,
            price_confirmed_pct=1.0,
        )
        assert exit_code == output_writer.EXIT_OK
        meta = json.loads(Path(out_path + ".meta.json").read_text(encoding="utf-8"))
        assert meta["status"] == "complete"
        assert meta["product_count"] == 10


@check("parse_search_results respects max_results and honors --allow-empty style zero-result input")
def _():
    result = sp.parse_search_results(_SEARCH_PAGE_HTML, max_results=1)
    assert len(result.products) == 1
    empty = sp.parse_search_results("<html>no data here</html>", max_results=10)
    assert empty.products == []
    assert empty.source_used == "none"


@check("total_result_count reads the confirmed-real sum/result_count fields")
def _():
    assert sp.total_result_count(_SEARCH_PAGE_HTML) == 2
    assert sp.total_result_count("<html></html>") is None


@check("count_result_cards counts real gbRawData products without a full parse")
def _():
    assert sp.count_result_cards(_SEARCH_PAGE_HTML) == 2
    assert sp.count_result_cards("<html>nothing</html>") == 0


@check("safe_parse_search_results degrades to an empty result instead of raising, on a malformed gbRawData shape")
def _():
    broken_html = "<html><script>window.gbRawData = {\"results\": \"not-a-dict\"};</script></html>"
    result = sp.safe_parse_search_results(broken_html, max_results=10)
    assert result.products == []
    assert result.source_used == "none"


# Confirmed-real product-DETAIL page JSON-LD (ProductGroup + hasVariant),
# trimmed to the fields this parser actually reads — see module docstring
# for the live capture this is based on. Brand/price values kept from the
# real capture (SHEIN's own house brand, real confirmed price).
_PRODUCT_DETAIL_JSON_LD_HTML = """
<html><body>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"BreadcrumbList","itemListElement":[]}
</script>
<script type="application/ld+json">
{"@context":"https://schema.org/","@type":"ProductGroup","name":"SHEIN ICON Women Embroidered Bowknot Washed Denim Jeans",
"url":"https://us.shein.com/dsbayvkj-p-33704388.html","brand":{"@type":"Brand","name":"SHEIN"},
"productGroupID":"z24022812625","image":["https://img.ltwebstatic.com/example.jpg"],"color":"Light Wash",
"hasVariant":[{"@type":"Product","sku":"I93s3po0gvt5","name":"... - Size 28",
"image":["https://img.ltwebstatic.com/example_405x552.jpg"],
"offers":{"@type":"Offer","priceCurrency":"USD","price":"20.71","itemCondition":"https://schema.org/NewCondition","availability":"https://schema.org/InStock"},"size":"28"}]}
</script>
</body></html>
"""


@check("extract_json_ld finds nothing product-shaped on a search page (confirmed real: only BreadcrumbList there)")
def _():
    nodes = sp.extract_json_ld(_SEARCH_PAGE_HTML)
    assert sp._find_product_group_node(nodes) is None


@check("parse_product_page reads the confirmed-real ProductGroup JSON-LD shape from a product-detail page")
def _():
    product = sp.parse_product_page(_PRODUCT_DETAIL_JSON_LD_HTML, url="https://us.shein.com/dsbayvkj-p-33704388.html")
    assert product is not None
    assert product.sku == "33704388"
    assert product.title == "SHEIN ICON Women Embroidered Bowknot Washed Denim Jeans"
    assert product.brand == "SHEIN"
    assert product.price == 20.71
    assert product.currency == "USD"
    assert product.price_source == "json_ld"
    assert product.image_url == "https://img.ltwebstatic.com/example.jpg"


@check("_resolve_start_url routes a product-detail URL to the JSON-LD path, and a search/category URL to the listing path")
def _():
    for mod in (playwright_scraper, selenium_scraper, puppeteer_scraper):
        _, is_product = mod._resolve_start_url(mod.build_arg_parser().parse_args(["--url", "https://us.shein.com/dsbayvkj-p-33704388.html"]))
        assert is_product is True, f"{mod.__name__}: product URL misrouted"
        _, is_product2 = mod._resolve_start_url(mod.build_arg_parser().parse_args(["--query", "dress"]))
        assert is_product2 is False, f"{mod.__name__}: query misrouted to product-page path"


# --------------------------------------------------------------------------- #
# diff_runs — added/removed/changed, refuses a non-complete run
# --------------------------------------------------------------------------- #
@check("diff_runs reports added/removed/changed correctly against two real finish_run() outputs")
def _():
    with tempfile.TemporaryDirectory() as td:
        old_out, new_out = str(Path(td) / "old.json"), str(Path(td) / "new.json")
        output_writer.finish_run(
            products=[_mk_product("1", price=10.0), _mk_product("2", price=20.0)],
            out_path=old_out, fmt="json", engine="test", url="u", pages_requested=1, pages_completed=1,
            failed_pages=None, blocked=False, remote_api_error=False, allow_empty=False, started_at=0.0,
        )
        output_writer.finish_run(
            products=[_mk_product("1", price=12.0), _mk_product("3", price=30.0)],
            out_path=new_out, fmt="json", engine="test", url="u", pages_requested=1, pages_completed=1,
            failed_pages=None, blocked=False, remote_api_error=False, allow_empty=False, started_at=0.0,
        )
        result = diff_runs.diff(old_out, new_out)
        assert result["added"] == ["3"]
        assert result["removed"] == ["2"]
        assert len(result["changed"]) == 1 and result["changed"][0]["sku"] == "1"


@check("diff_runs refuses to compare a non-'complete' run")
def _():
    with tempfile.TemporaryDirectory() as td:
        old_out, new_out = str(Path(td) / "old.json"), str(Path(td) / "new.json")
        output_writer.finish_run(
            products=[_mk_product("1")], out_path=old_out, fmt="json", engine="test", url="u",
            pages_requested=2, pages_completed=1, failed_pages=[2],
            blocked=False, remote_api_error=False, allow_empty=False, started_at=0.0,
        )
        output_writer.finish_run(
            products=[_mk_product("1")], out_path=new_out, fmt="json", engine="test", url="u",
            pages_requested=1, pages_completed=1, failed_pages=None,
            blocked=False, remote_api_error=False, allow_empty=False, started_at=0.0,
        )
        try:
            diff_runs.diff(old_out, new_out)
            raise AssertionError("expected a refusal — old run is 'partial', not 'complete'")
        except SystemExit:
            pass


# --------------------------------------------------------------------------- #
# scraper_api_client — family-shared, unmodified
# --------------------------------------------------------------------------- #
@check("scraper_api_client.TwoCaptchaClient._require_key rejects a missing/empty key")
def _():
    client = scraper_api_client.TwoCaptchaClient("")
    try:
        client._require_key()
        raise AssertionError("expected TwoCaptchaAuthError")
    except scraper_api_client.TwoCaptchaAuthError:
        pass


@check("scraper_api_client honors --captcha-api override, not the module-level API_BASE")
def _():
    client = scraper_api_client.TwoCaptchaClient("fakekey", api_base="https://mock.example.test")
    assert client.api_base == "https://mock.example.test"
    assert client.api_base != scraper_api_client.API_BASE


@check("BEHAVIORAL proof (not just structural) of the same fix, all three engines: --scraper-api-cdp actually builds a country/profile-pinned Scraping Browser URL and it reaches scraper_api_client.scrape_url's cdp_url argument; without the flag cdp_url stays None (regression: default --scraper-api behavior unchanged); --scraper-api-cdp without --scraper-api is EXIT_BAD_USAGE, not a silent no-op")
def _():
    engines = (
        (playwright_scraper, "playwright"),
        (selenium_scraper, "selenium"),
        (puppeteer_scraper, "puppeteer"),
    )
    for mod, engine_name in engines:
        captured = {}
        original = scraper_api_client.TwoCaptchaClient.scrape_url
        original_connection = scraper_api_client.TwoCaptchaClient.scraping_browser_connection_url

        def _fake_connection(self, *, country=None, profile_id=None, account_id=None):
            captured["connection_args"] = (country, profile_id, account_id)
            return f"ws://browser-zone-scraping_browser-country-{country}-pid-{profile_id}:password@cb.2captcha.com:9222"

        def _fake_scrape_url(self, url, *, data_format="raw", timeout=60, wait_for=None, cdp_url=None):
            captured["cdp_url"] = cdp_url
            return scraper_api_client.ScrapeResult(
                target_status=200, headers={}, body="<html><script>window.gbRawData={}</script></html>",
            )

        scraper_api_client.TwoCaptchaClient.scrape_url = _fake_scrape_url
        scraper_api_client.TwoCaptchaClient.scraping_browser_connection_url = _fake_connection
        try:
            parser = mod.build_arg_parser()

            # --scraper-api-cdp without --scraper-api: EXIT_BAD_USAGE, all
            # three engines (checked before any network-shaped call is made).
            bad_args = parser.parse_args(["--url", "https://us.shein.com/x-p-1.html", "--scraper-api-cdp"])
            rc = asyncio_run_maybe(mod, bad_args)
            assert rc == output_writer.EXIT_BAD_USAGE, f"{engine_name}: --scraper-api-cdp without --scraper-api should be EXIT_BAD_USAGE, got {rc}"

            # With the flag: cdp_url is built and reaches scrape_url,
            # carrying the requested country + profile id.
            with tempfile.TemporaryDirectory() as td:
                on_args = parser.parse_args([
                    "--url", "https://us.shein.com/dsbayvkj-p-33704388.html",
                    "--twocaptcha-key", "fake-key-for-test-only",
                    "--scraper-api", "--scraper-api-cdp",
                    "--scraper-api-country", "us", "--scraper-api-account-id", "7",
                    "--scraper-api-profile-id", "smoke-test-profile",
                    "--out", str(Path(td) / "out.json"), "--allow-empty",
                ])
                asyncio_run_maybe(mod, on_args)
            cdp_url = captured.get("cdp_url")
            assert cdp_url, f"{engine_name}: --scraper-api-cdp did not produce a cdp_url"
            assert "-country-us" in cdp_url, f"{engine_name}: cdp_url does not carry the requested country: {cdp_url!r}"
            assert "-pid-smoke-test-profile" in cdp_url, f"{engine_name}: cdp_url does not carry the requested profile id: {cdp_url!r}"
            assert captured["connection_args"] == ("us", "smoke-test-profile", 7)

            # Without the flag: unchanged from before this feature existed.
            captured.clear()
            with tempfile.TemporaryDirectory() as td:
                off_args = parser.parse_args([
                    "--url", "https://us.shein.com/dsbayvkj-p-33704388.html",
                    "--twocaptcha-key", "fake-key-for-test-only",
                    "--scraper-api",
                    "--out", str(Path(td) / "out.json"), "--allow-empty",
                ])
                asyncio_run_maybe(mod, off_args)
            assert captured.get("cdp_url") is None, f"{engine_name}: cdp_url should be None without --scraper-api-cdp, got {captured.get('cdp_url')!r}"
        finally:
            scraper_api_client.TwoCaptchaClient.scrape_url = original
            scraper_api_client.TwoCaptchaClient.scraping_browser_connection_url = original_connection


@check(
    "--scraper-api-cdp: an automatic ONE-TIME fallback to --scraper-api's plain default pool "
    "when the Scraping Browser session itself fails (a Scraper API HTTP-level error, not a "
    "normal blocked-with-zero-products outcome), all three engines. Three cases: (1) the "
    "cdp-routed attempt fails, the fallback attempt (cdp_url=None) succeeds -> EXIT_OK, exactly "
    "2 scrape_url calls, first with a real cdp_url, second with None; (2) both attempts fail -> "
    "EXIT_REMOTE_API_ERROR, still exactly 2 calls (never retried a second time, never amplified "
    "by --block-retries); (3) regression: plain --scraper-api with no --scraper-api-cdp hitting "
    "remote_api_error triggers no fallback at all -- exactly 1 call, EXIT_REMOTE_API_ERROR, "
    "unchanged from before this feature existed."
)
def _():
    engines = (
        (playwright_scraper, "playwright"),
        (selenium_scraper, "selenium"),
        (puppeteer_scraper, "puppeteer"),
    )
    for mod, engine_name in engines:
        original = scraper_api_client.TwoCaptchaClient.scrape_url
        original_connection = scraper_api_client.TwoCaptchaClient.scraping_browser_connection_url
        scraper_api_client.TwoCaptchaClient.scraping_browser_connection_url = (
            lambda self, *, country=None, profile_id=None, account_id=None:
            "ws://browser-zone-scraping_browser-country-us:password@cb.2captcha.com:9222"
        )

        # Case 1: cdp attempt fails, fallback (cdp_url=None) recovers.
        calls = []

        def _fake_recovers(self, url, *, data_format="raw", timeout=60, wait_for=None, cdp_url=None):
            calls.append(cdp_url)
            if cdp_url is not None:
                raise scraper_api_client.TwoCaptchaError("Scraper API returned HTTP 422: bad cdpurl")
            return scraper_api_client.ScrapeResult(target_status=200, headers={}, body=_SEARCH_PAGE_HTML)

        scraper_api_client.TwoCaptchaClient.scrape_url = _fake_recovers
        try:
            parser = mod.build_arg_parser()
            with tempfile.TemporaryDirectory() as td:
                args = parser.parse_args([
                    "--query", "summer dress",
                    "--twocaptcha-key", "fake-key-for-test-only",
                    "--scraper-api", "--scraper-api-cdp", "--scraper-api-country", "us",
                    "--out", str(Path(td) / "out.json"), "--allow-empty",
                ])
                rc = asyncio_run_maybe(mod, args)
            assert rc == output_writer.EXIT_OK, f"{engine_name}/recovers: expected EXIT_OK after a successful fallback with real search results, got {rc}"
            assert len(calls) == 2, f"{engine_name}/recovers: expected exactly 2 scrape_url calls, got {calls!r}"
            assert calls[0], f"{engine_name}/recovers: first call should carry a real cdp_url, got {calls[0]!r}"
            assert calls[1] is None, f"{engine_name}/recovers: second (fallback) call should have cdp_url=None, got {calls[1]!r}"
        finally:
            scraper_api_client.TwoCaptchaClient.scrape_url = original

        # Case 2: both the cdp attempt AND the fallback fail -> still just 2 calls total.
        calls2 = []

        def _fake_both_fail(self, url, *, data_format="raw", timeout=60, wait_for=None, cdp_url=None):
            calls2.append(cdp_url)
            raise scraper_api_client.TwoCaptchaError("Scraper API returned HTTP 500")

        scraper_api_client.TwoCaptchaClient.scrape_url = _fake_both_fail
        try:
            parser = mod.build_arg_parser()
            with tempfile.TemporaryDirectory() as td:
                args = parser.parse_args([
                    "--url", "https://us.shein.com/dsbayvkj-p-33704388.html",
                    "--twocaptcha-key", "fake-key-for-test-only",
                    "--scraper-api", "--scraper-api-cdp",
                    "--out", str(Path(td) / "out.json"), "--allow-empty",
                ])
                rc = asyncio_run_maybe(mod, args)
            assert rc == output_writer.EXIT_REMOTE_API_ERROR, f"{engine_name}/both-fail: expected EXIT_REMOTE_API_ERROR, got {rc}"
            assert len(calls2) == 2, f"{engine_name}/both-fail: expected exactly 2 scrape_url calls (one fallback, never repeated), got {calls2!r}"
        finally:
            scraper_api_client.TwoCaptchaClient.scrape_url = original
            scraper_api_client.TwoCaptchaClient.scraping_browser_connection_url = original_connection

        # Case 3: regression -- plain --scraper-api (no --scraper-api-cdp) never falls back.
        calls3 = []

        def _fake_plain_fails(self, url, *, data_format="raw", timeout=60, wait_for=None, cdp_url=None):
            calls3.append(cdp_url)
            raise scraper_api_client.TwoCaptchaError("Scraper API returned HTTP 500")

        scraper_api_client.TwoCaptchaClient.scrape_url = _fake_plain_fails
        try:
            parser = mod.build_arg_parser()
            with tempfile.TemporaryDirectory() as td:
                args = parser.parse_args([
                    "--url", "https://us.shein.com/dsbayvkj-p-33704388.html",
                    "--twocaptcha-key", "fake-key-for-test-only",
                    "--scraper-api",
                    "--out", str(Path(td) / "out.json"), "--allow-empty",
                ])
                rc = asyncio_run_maybe(mod, args)
            assert rc == output_writer.EXIT_REMOTE_API_ERROR, f"{engine_name}/plain: expected EXIT_REMOTE_API_ERROR, got {rc}"
            assert len(calls3) == 1, f"{engine_name}/plain: no --scraper-api-cdp means no fallback attempt, expected exactly 1 call, got {calls3!r}"
        finally:
            scraper_api_client.TwoCaptchaClient.scrape_url = original


@check("Playwright CDP uses the persistent profile context and closes only its own page")
def _():
    import asyncio

    class FakeContext:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    class FakePage:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    class FakeBrowser:
        def __init__(self):
            self.default = FakeContext()
            self.contexts = [self.default]
            self.new_context_calls = 0

        async def new_context(self, **kwargs):
            self.new_context_calls += 1
            return FakeContext()

    async def exercise():
        browser = FakeBrowser()
        context = await playwright_scraper._new_context(browser, None, None, reuse_default=True)
        assert context is browser.default
        assert browser.new_context_calls == 0
        page = FakePage()
        await playwright_scraper._close_scrape_page(page, context, reuse_default=True)
        assert page.closed and not context.closed

        local = await playwright_scraper._new_context(browser, None, None)
        assert local is not browser.default and browser.new_context_calls == 1
        page = FakePage()
        await playwright_scraper._close_scrape_page(page, local, reuse_default=False)
        assert page.closed and local.closed

    asyncio.run(exercise())


@check(
    "Playwright CDP falls back to a fresh context (not a crash) when the provider's "
    "session has recycled and browser.contexts comes back empty -- regression test for a "
    "real live crash on Roman's own machine 2026-09-29: two blocked --block-retries "
    "attempts against a real Browser API profile, then a third attempt's "
    "browser.contexts was empty and _new_context raised RuntimeError uncaught, crashing "
    "the whole run instead of degrading that one attempt."
)
def _():
    import asyncio

    class FakeContext:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    class FakeEmptyBrowser:
        """No persistent default context left -- as observed live after a
        provider-side session recycle."""
        def __init__(self):
            self.contexts = []
            self.new_context_calls = 0

        async def new_context(self, **kwargs):
            self.new_context_calls += 1
            return FakeContext()

    async def exercise():
        browser = FakeEmptyBrowser()
        context = await playwright_scraper._new_context(browser, None, None, reuse_default=True)
        assert browser.new_context_calls == 1, "must fall back to a fresh context, not raise"
        assert context is not None

    asyncio.run(exercise())


@check("Browser API supplies its own CDP credentials and selects an existing country/account")
def _():
    from unittest.mock import patch

    class Response:
        def __init__(self, body):
            self.body = body

        def raise_for_status(self):
            pass

        def json(self):
            return self.body

    accounts = {"status": "OK", "data": {
        "0": {"id": 10, "country": "eu"},
        "1": {"id": 11, "country": "us"},
    }}
    calls = []

    def fake_get(url, *, params, timeout):
        assert url.endswith("/browser/accounts")
        assert params == {"key": "fake-key-for-test-only"}
        return Response(accounts)

    def fake_post(url, *, json, timeout):
        calls.append(json)
        assert url.endswith("/browser/connection")
        return Response({"status": "OK", "connectionUri": "ws://browser-login-zone-scraping_browser-country-us:browser-password@cb.2captcha.com:9222"})

    client = scraper_api_client.TwoCaptchaClient("fake-key-for-test-only")
    with patch.object(scraper_api_client.requests, "get", fake_get), patch.object(scraper_api_client.requests, "post", fake_post):
        uri = client.scraping_browser_connection_url(country="us", profile_id="existing-profile")
        assert uri.startswith("ws://browser-login-zone-scraping_browser-country-us:browser-password@")
        assert calls == [{"key": "fake-key-for-test-only", "accountId": 11, "profileId": "existing-profile"}]
        try:
            client.scraping_browser_connection_url(country="fr")
        except scraper_api_client.TwoCaptchaError:
            pass
        else:
            raise AssertionError("missing country must fail before a Scraper API request")
        assert len(calls) == 1


@check("all three Scraper API modes stop after one /risk/action/limit response even with block retries")
def _():
    engines = (playwright_scraper, selenium_scraper, puppeteer_scraper)
    original = scraper_api_client.TwoCaptchaClient.scrape_url
    calls = []

    def fake_scrape(self, url, *, data_format="raw", timeout=60, wait_for=None, cdp_url=None):
        calls.append(url)
        return scraper_api_client.ScrapeResult(
            target_status=200, headers={},
            body="<html><body>/risk/action/limit You have too many requests</body></html>",
        )

    scraper_api_client.TwoCaptchaClient.scrape_url = fake_scrape
    try:
        for mod in engines:
            calls.clear()
            with tempfile.TemporaryDirectory() as td:
                args = mod.build_arg_parser().parse_args([
                    "--query", "dress", "--twocaptcha-key", "fake-key-for-test-only",
                    "--scraper-api", "--block-retries", "2", "--out", str(Path(td) / "out.json"),
                ])
                rc = asyncio_run_maybe(mod, args)
            assert rc == output_writer.EXIT_BLOCKED, (mod.__name__, rc)
            assert len(calls) == 1, (mod.__name__, calls)
    finally:
        scraper_api_client.TwoCaptchaClient.scrape_url = original


@check(
    "main() never short-circuits on 'driver not installed' BEFORE calling a monkeypatched "
    "run() -- regression test mirroring tipranks-scraper's own such check, added here "
    "2026-09-28 after finding this file had no equivalent: every check above drives "
    "run()/asyncio_run_maybe(mod, args) directly, bypassing main() entirely, so a duplicate "
    "'driver is None' guard placed straight in main() -- the exact bug briefly shipped in "
    "tipranks-scraper's selenium_scraper.py/puppeteer_scraper.py on 2026-09-28 -- "
    "would pass every other check in this file while silently short-circuiting on a "
    "machine without the driver installed (this was independently confirmed NOT present here "
    "via a live run on Roman's own machine with selenium genuinely absent, but that only "
    "covered one engine, once; this check covers all three, every time this suite runs, "
    "regardless of what happens to be installed in whatever environment runs it). Forces the "
    "driver symbol to None here, and drives main() itself via sys.argv -- this repo's main() "
    "takes no argv parameter, unlike tipranks-scraper's -- rather than run() directly, so this "
    "can only pass for the right reason."
)
def _():
    import sys as _sys

    async def _fake_run_ok_async(args):
        return output_writer.EXIT_OK

    def _fake_run_ok_sync(args):
        return output_writer.EXIT_OK

    driver_attr = {
        playwright_scraper: "async_playwright",
        selenium_scraper: "webdriver",
        puppeteer_scraper: "pyppeteer_launch",
    }
    fake_run = {
        playwright_scraper: _fake_run_ok_async,
        selenium_scraper: _fake_run_ok_sync,
        puppeteer_scraper: _fake_run_ok_async,
    }

    original_argv = _sys.argv
    for mod in (playwright_scraper, selenium_scraper, puppeteer_scraper):
        attr = driver_attr[mod]
        original_driver = getattr(mod, attr)
        original_run = mod.run
        setattr(mod, attr, None)
        mod.run = fake_run[mod]
        try:
            with tempfile.TemporaryDirectory() as td:
                _sys.argv = [
                    "prog.py", "--query", "summer dress",
                    "--out", str(Path(td) / "out.json"), "--allow-empty",
                ]
                code = mod.main()
            assert code == output_writer.EXIT_OK, (
                f"{mod.__name__}: got {code} with {attr}=None -- main() short-circuited "
                f"before calling the monkeypatched run(), instead of reaching EXIT_OK (0)"
            )
        finally:
            setattr(mod, attr, original_driver)
            mod.run = original_run
            _sys.argv = original_argv


@check("the single credential scanner passes; skip gracefully if it isn't in this checkout")
def _():
    # Guarded like sample_output/pyproject-changelog checks elsewhere in
    # this file: a Docker build's COPY list is a deliberately stripped-
    # down context that never includes .github/ (the
    # image ships no test suite and no CI plumbing), so this must skip
    # rather than crash there. The offline CI job (a full checkout) is
    # what actually exercises this check.
    scanner = ROOT / ".github" / "ci_checks.py"
    if not (ROOT / ".github").is_dir():
        return  # a Docker build context ships no .github/ at all
    assert scanner.exists(), ".github/ exists but ci_checks.py is gone — that must fail, not skip"
    import subprocess
    import sys as _sys

    result = subprocess.run(
        [_sys.executable, str(scanner)], cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, f"ci_checks.py failed:\n{result.stdout}\n{result.stderr}"


@check("credential scanner recognizes quoted and unquoted secret assignments, and does not flag a Python type-hint token as a secret")
def _():
    import importlib.util

    scanner = ROOT / ".github" / "ci_checks.py"
    if not (ROOT / ".github").is_dir():
        return  # a Docker build context ships no .github/ at all
    assert scanner.exists(), ".github/ exists but ci_checks.py is gone — that must fail, not skip"
    spec = importlib.util.spec_from_file_location("shein_ci_checks", scanner)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    oauth_name = "CLAUDE_CODE" + "_OAUTH_TOKEN"
    api_name = "api" + "_key"
    value = "realvalue" + "123456"
    for line in (
        f'{oauth_name}="{value}"',
        f"{oauth_name}={value}",
        f"{api_name}: {value}",
    ):
        assert module.SECRET_ASSIGNMENT.search(line), line
    # Regression: `api_key: Optional[str]` in a function signature matches
    # the same NAME(:|=)VALUE shape a real unquoted secret assignment
    # would — this is what scraper_api_client.py's __init__ looks like,
    # and it must NOT be reported.
    hint_line = f"{api_name}: Optional[str]"
    match = module.SECRET_ASSIGNMENT.search(hint_line)
    assert match is not None  # the regex itself still matches the shape
    assert module._looks_like_type_hint(match.group(3))



# helpers restored from the removed per-engine checks (used by the challenge checks below)
_CHALLENGE_URL = "https://us.shein.com/risk/challenge?captcha_type=909&redirection=https%3A%2F%2Fus.shein.com%2Fpdsearch%2Fdress%2F"


def _nine_tiles():
    # The live 3x3 layout: 120px tiles on a 132px pitch.
    return [[528 + c * 132, 185 + r * 132, 120, 120] for r in range(3) for c in range(3)]


class _FakeChallenge:
    """Scripted shein_challenge.ChallengeDriver: one_pass -> nine_captcha,
    with `grid_results` deciding each round's outcome ("fail"/"success")."""

    def __init__(self, *, grid_results, escalate=True, state_raises_after_success=False):
        self.url_now = _CHALLENGE_URL
        self.stage = "one_pass"
        self.grid_results = list(grid_results)
        self.escalate = escalate
        self.state_raises_after_success = state_raises_after_success
        self.clicks = []
        self.shots = []
        self.round_clicks = 0
        self.image_set = 0
        self.result = None
        self.redirect_in = None

    async def url(self):
        if self.redirect_in is not None:
            self.redirect_in -= 1
            if self.redirect_in <= 0:
                self.url_now = "https://us.shein.com/pdsearch/dress/"
        return self.url_now

    async def state(self):
        if self.result == "success" and self.state_raises_after_success:
            raise RuntimeError("Execution context was destroyed, most likely because of a navigation")
        if self.stage == "one_pass":
            return {"stage": "one_pass", "checkbox": [793, 495, 73, 19], "scroll": [0, 0]}
        if self.stage == "nine_captcha":
            return {"stage": "nine_captcha", "tiles": list(reversed(_nine_tiles())), "icon": [853, 113, 54, 54],
                    "refresh": [528, 609, 387, 46], "srcs": [f"set{self.image_set}-{i}" for i in range(9)],
                    "loading": False, "result": self.result, "scroll": [0, 0]}
        return {"stage": "none"}

    async def screenshot(self, clip):
        self.shots.append(clip)
        return b"\x89PNG-fake"

    async def click(self, x, y):
        self.clicks.append((x, y))
        if self.stage == "one_pass":
            if self.escalate:
                self.stage = "nine_captcha"
            else:
                self.redirect_in = 1
            return
        if self.stage == "nine_captcha":
            if 528 <= x <= 528 + 387 and 609 <= y <= 609 + 46:  # the refresh button: new images, no pick
                self.round_clicks = 0
                self.image_set += 1
                return
            self.round_clicks += 1
            if self.round_clicks == 3:  # live: the widget auto-submits on the 3rd pick
                self.round_clicks = 0
                outcome = self.grid_results.pop(0)
                if outcome == "success":
                    self.result = "success"
                    self.redirect_in = 2
                else:
                    self.result = None
                    self.image_set += 1  # a failed round swaps in fresh images

    async def sleep(self, seconds):
        return None


def _grid_solver(answers):
    calls = []

    async def solve(task):
        calls.append(task)
        return json.dumps({"click": answers[len(calls) - 1]})
    return solve, calls


@check("shein_challenge pure helpers: row-major tile order, grid clip, GridTask payload, defensive click parsing")
def _():
    tiles = shein_challenge.order_tiles(list(reversed(_nine_tiles())))
    assert tiles == _nine_tiles(), "tiles must be ordered top-to-bottom, left-to-right (GridTask numbering)"
    jittered = [[t[0], t[1] + (0.4 if i % 2 else -0.4), t[2], t[3]] for i, t in enumerate(_nine_tiles())]
    assert [t[0] for t in shein_challenge.order_tiles(jittered)[:3]] == [528, 660, 792], "sub-pixel y noise reordered a row"
    clip = shein_challenge.grid_clip(tiles, scroll=(0, 100))
    assert clip == {"x": 528, "y": 285, "width": 384, "height": 384}, clip
    task = shein_challenge.build_grid_task(b"grid", b"icon")
    assert task["type"] == "GridTask" and task["rows"] == 3 and task["columns"] == 3
    assert task["body"] == "Z3JpZA==" and task["imgInstructions"] == "aWNvbg=="
    assert "imgInstructions" not in shein_challenge.build_grid_task(b"grid", None)
    assert shein_challenge.parse_grid_clicks('{"click": [1, "7", 8, 8, 0, 10, "x"]}') == [1, 7, 8]
    assert shein_challenge.parse_grid_clicks("not json") == []
    assert shein_challenge.parse_grid_clicks('{"token": "abc"}') == []


@check("shein_challenge: checkbox -> image grid, a SHEIN-rejected round is retried with FRESH images (live 2026-09-30: a correct answer still got code 9001), then success + redirect -> passed")
def _():
    fake = _FakeChallenge(grid_results=["fail", "success"])
    solve, calls = _grid_solver([[1, 7, 8], [1, 6, 9]])
    out = asyncio.run(shein_challenge.pass_risk_challenge(fake, None, max_rounds=3, solve=solve, step_timeout=2, redirect_timeout=5))
    assert out.passed, out
    assert out.solves == 2 and out.rounds == 2, out
    assert len(calls) == 2 and all("imgInstructions" in c for c in calls), "the icon must be sent with every GridTask"
    x, y = fake.clicks[0]
    assert (x, y) == (773, 504.5), f"checkbox click should land just left of its label, got {(x, y)}"
    tiles = _nine_tiles()
    picked = fake.clicks[1:4]
    for (px, py), n in zip(picked, [1, 7, 8]):
        t = tiles[n - 1]
        assert t[0] <= px <= t[0] + t[2] and t[1] <= py <= t[1] + t[3], f"click {(px, py)} missed tile {n}"


@check("shein_challenge: passes at the checkbox alone when SHEIN does not escalate, with no key and no solve spent")
def _():
    fake = _FakeChallenge(grid_results=[], escalate=False)
    out = asyncio.run(shein_challenge.pass_risk_challenge(fake, None, max_rounds=3, step_timeout=2))
    assert out.passed and out.solves == 0, out
    assert len(fake.clicks) == 1


@check("shein_challenge: no TWOCAPTCHA_KEY still clicks the free checkbox step, then stops at the grid with a clear reason (no crash, no solve)")
def _():
    fake = _FakeChallenge(grid_results=["success"])
    out = asyncio.run(shein_challenge.pass_risk_challenge(fake, scraper_api_client.TwoCaptchaClient(None), max_rounds=3, step_timeout=2))
    assert not out.passed and out.solves == 0, out
    assert "TWOCAPTCHA_KEY" in out.detail, out.detail
    assert len(fake.clicks) == 1


@check("shein_challenge: an answer that does not pick exactly 3 tiles (live: 1, 4 and 5 picks all came back) is never clicked — the grid is refreshed and the next round tried")
def _():
    fake = _FakeChallenge(grid_results=["success"])
    solve, calls = _grid_solver([[1, 2, 7, 8], [6], [2, 5, 8]])
    out = asyncio.run(shein_challenge.pass_risk_challenge(fake, None, max_rounds=5, solve=solve, step_timeout=2, redirect_timeout=5))
    assert out.passed and len(calls) == 3, out
    refresh_center = (528 + 387 / 2, 609 + 46 / 2)
    grid_clicks = [c for c in fake.clicks[1:] if c != refresh_center]
    assert fake.clicks[1:].count(refresh_center) == 2, f"expected two refresh clicks, got {fake.clicks[1:]}"
    assert len(grid_clicks) == 3, f"only the 3-pick answer should reach the tiles, got {grid_clicks}"
    assert "exactly 3" in calls[0]["comment"]


@check("shein_challenge: a state read racing SHEIN's own success redirect ('execution context was destroyed', seen live) is treated as navigation, not a failure")
def _():
    fake = _FakeChallenge(grid_results=["success"], state_raises_after_success=True)
    solve, _calls = _grid_solver([[2, 5, 8]])
    out = asyncio.run(shein_challenge.pass_risk_challenge(fake, None, max_rounds=3, solve=solve, step_timeout=2, redirect_timeout=5))
    assert out.passed, out


@check("shein_challenge: gives up after --risk-challenge-rounds, 0 disables it, and a driver error degrades to passed=False instead of raising")
def _():
    fake = _FakeChallenge(grid_results=["fail", "fail", "fail"])
    solve, calls = _grid_solver([[1, 2, 3]] * 3)
    out = asyncio.run(shein_challenge.pass_risk_challenge(fake, None, max_rounds=2, solve=solve, step_timeout=2))
    assert not out.passed and len(calls) == 2 and out.rounds == 2, out

    out = asyncio.run(shein_challenge.pass_risk_challenge(_FakeChallenge(grid_results=[]), None, max_rounds=0))
    assert not out.passed and "disabled" in out.detail

    class Broken(_FakeChallenge):
        async def screenshot(self, clip):
            raise RuntimeError("Target closed")
    solve, _calls = _grid_solver([[1, 2, 3]])
    out = asyncio.run(shein_challenge.pass_risk_challenge(Broken(grid_results=["success"]), None, max_rounds=2, solve=solve, step_timeout=2))
    assert not out.passed and "Target closed" in out.detail, out


@check("the engines' challenge gate skips cleanly when off the gateway, with --solve-captcha off, or --risk-challenge-rounds 0")
def _():
    class Page:
        url = "https://us.shein.com/pdsearch/dress/"

    class Driver:
        current_url = "https://us.shein.com/pdsearch/dress/"

    for argv in (["--query", "x"], ["--query", "x", "--solve-captcha", "off"], ["--query", "x", "--risk-challenge-rounds", "0"]):
        for mod in (playwright_scraper, puppeteer_scraper):
            args = mod.build_arg_parser().parse_args(argv)
            page = Page()
            if argv == ["--query", "x"]:
                assert asyncio.run(mod._maybe_pass_risk_challenge(page, args, None)) is False
            page.url = _CHALLENGE_URL
            if argv != ["--query", "x"]:
                assert asyncio.run(mod._maybe_pass_risk_challenge(page, args, None)) is False, (mod.__name__, argv)
        args = selenium_scraper.build_arg_parser().parse_args(argv)
        d = Driver()
        if argv != ["--query", "x"]:
            d.current_url = _CHALLENGE_URL
        assert selenium_scraper._maybe_pass_risk_challenge(d, args, None) is False, argv


def _png_header(w, h):
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + w.to_bytes(4, "big") + h.to_bytes(4, "big") + b"\x08\x02\x00\x00\x00"


@check("shein_challenge icon_click helpers: PNG size read, CoordinatesTask payload, and solver points mapped from device px (2x Retina, seen live) back to viewport CSS px, dropping out-of-image points")
def _():
    assert shein_challenge.png_size(_png_header(572, 572)) == (572, 572)
    assert shein_challenge.png_size(b"nope") == (0, 0)
    task = shein_challenge.build_coordinates_task(b"img", b"icons")
    assert task["type"] == "CoordinatesTask" and task["imgInstructions"] == "aWNvbnM=" and "order" in task["comment"]
    sol = json.dumps({"coordinates": [{"x": 572, "y": 286}, {"x": "100", "y": 50}, {"x": 900, "y": 10}, {"y": 1}]})
    pts = shein_challenge.parse_coordinates(sol, _png_header(572, 572), [457, 155, 286, 286])
    assert pts == [(457 + 286, 155 + 143), (457 + 50, 155 + 25)], pts
    assert shein_challenge.parse_coordinates("garbage", b"", [0, 0, 10, 10]) == []


class _FakeIconClick(_FakeChallenge):
    """one_pass -> icon_click; Confirm submits; `grid_results` decides each."""

    def __init__(self, *, grid_results, loaded_after=0):
        super().__init__(grid_results=grid_results)
        self.picks = []
        self.loaded_after = loaded_after
        self.reads = 0

    async def state(self):
        if self.stage == "icon_click":
            self.reads += 1
            return {"stage": "icon_click", "image": [457, 155, 286, 286], "icons": [457, 119, 286, 30],
                    "confirm": [457, 449, 286, 36], "refresh": [457, 494, 286, 36],
                    "srcs": [f"sprite{self.image_set}"], "loaded": self.reads > self.loaded_after,
                    "tips": "", "scroll": [0, 0]}
        return await super().state()

    async def screenshot(self, clip):
        self.shots.append(clip)
        return _png_header(int(clip["width"] * 2), int(clip["height"] * 2))

    async def click(self, x, y):
        self.clicks.append((x, y))
        if self.stage == "one_pass":
            self.stage = "icon_click"
            return
        if 449 <= y <= 485:  # Confirm
            if self.grid_results.pop(0) == "success":
                self.redirect_in = 1
            else:
                self.image_set += 1
                self.reads = 0
            self.picks = []
        elif 494 <= y <= 530:  # Refresh
            self.image_set += 1
            self.reads = 0
        else:
            self.picks.append((x, y))


@check("shein_challenge: the 'click icons in sequence' widget (live 2026-09-30, local Chrome) — waits for the sprite to LOAD (blank screenshots went to the solver live), clicks the points in order, presses Confirm, retries a rejected round, passes on redirect")
def _():
    fake = _FakeIconClick(grid_results=["fail", "success"], loaded_after=2)
    answers = [{"coordinates": [{"x": 100, "y": 100}, {"x": 300, "y": 200}, {"x": 500, "y": 400}, {"x": 60, "y": 520}]}] * 2
    calls = []

    async def solve(task):
        calls.append(task)
        return json.dumps(answers[len(calls) - 1])
    out = asyncio.run(shein_challenge.pass_risk_challenge(fake, None, max_rounds=3, solve=solve, step_timeout=3, redirect_timeout=5))
    assert out.passed and out.solves == 2, out
    assert all(c["type"] == "CoordinatesTask" for c in calls)
    first_round = fake.clicks[1:6]
    assert first_round[:4] == [(457 + 50, 155 + 50), (457 + 150, 155 + 100), (457 + 250, 155 + 200), (457 + 30, 155 + 260)], first_round
    assert first_round[4] == (457 + 143, 449 + 18), "Confirm must be pressed after the points"


@check("shein_challenge: an icon_click answer with fewer than 2 points is never submitted — refresh instead of Confirm")
def _():
    fake = _FakeIconClick(grid_results=["success"])
    answers = [{"coordinates": [{"x": 10, "y": 10}]}, {"coordinates": [{"x": 10, "y": 10}, {"x": 200, "y": 200}, {"x": 400, "y": 400}]}]
    calls = []

    async def solve(task):
        calls.append(task)
        return json.dumps(answers[len(calls) - 1])
    out = asyncio.run(shein_challenge.pass_risk_challenge(fake, None, max_rounds=3, solve=solve, step_timeout=3, redirect_timeout=5))
    assert out.passed and len(calls) == 2, out
    assert fake.clicks[1] == (457 + 143, 494 + 18), f"first action should be Refresh, got {fake.clicks[1]}"


_NINE_CAPTCHA_REPLICA = """<!doctype html><html><body>
<img class="header-content-img" style="display:none" src="data:,">
<nine-captcha-custom id="nine-captcha-custom"></nine-captcha-custom>
<script>
const host = document.getElementById('nine-captcha-custom');
const root = host.attachShadow({mode: 'open'});
const pics = Array.from({length: 9}, (_, i) =>
  `<div class="nine-content-pic" style="width:120px;height:120px;margin:6px;float:left">
     <img class="nine-content-img" style="width:120px;height:120px;display:block" src="data:image/gif;base64,R0lGODlhAQABAAAAACw=#${i}">
     <div class="nine-content-select" style="display:none"></div>
     <div class="nine-content-loading" style="display:none"></div></div>`).join('');
root.innerHTML = `<div class="sui-dialog risk-nine-dialog__content"><div style="width:480px">
  <div class="nine-header-content"><div class="nine-header-content-title">Please select all images according to the icon</div>
  <div class="nine-header-content-img"><img class="header-content-img" style="width:54px;height:54px" src="data:image/gif;base64,R0lGODlhAQABAAAAACw="></div></div>
  <div class="nine-content-area"><div class="nine-content" style="width:396px;overflow:hidden">${pics}
    <div class="nine-success" style="display:none">Verification Success</div>
    <div class="nine-fail" style="display:none">Authentication failed</div></div>
  <div class="nine-refresh"><span class="nine-refresh-word">refresh</span></div></div></div></div>`;
</script></body></html>"""


_SPRITE = "data:image/gif;base64,R0lGODlhAQABAIAAAP///wAAACwAAAAAAQABAAACAkQBADs="
_ICON_CLICK_REPLICA = f"""<!doctype html><html><body>
<div class="geetest_panel"><div class="geetest_panel_box" id="self-click-x">
 <div class="captcha_click_wrapper" style="position:relative;margin:21px 14px;overflow:hidden;font-size:0;width:286px">
  <div class="title_wrapper" style="font-size:14px;height:32px">Please click the following icons from left to right in sequence.</div>
  <div class="pic_elg_wrapper" style="height:30px;background-image:url('{_SPRITE}');background-size:286px 316px"></div>
  <div class="pic_wrapper" style="height:286px;background-image:url('{_SPRITE}');background-size:286px 316px"></div>
  <div class="captcha_click_tips_box"> </div></div>
 <div class="captcha_btn_click_wrapper"><div class="captcha_click_confirm" style="height:36px;width:286px"><span>Confirm</span></div></div>
 <div class="captcha_btn_click_wrapper"><div class="captcha_click_refresh" style="height:36px;width:286px">Refresh</div></div>
</div></div></body></html>"""


@check("STATE_JS in a REAL headless Chromium against a replica of the live nine_captcha shadow DOM (class names from the 2026-09-30 capture): finds 9 tiles, the VISIBLE icon despite an earlier hidden decoy (the live bug), and each result state; skips if Chromium is unavailable")
def _():
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return

    async def go():
        async with async_playwright() as pw:
            try:
                browser = await pw.chromium.launch(headless=True)
            except Exception:
                return None
            page = await browser.new_page(viewport={"width": 1280, "height": 800})
            await page.set_content(_NINE_CAPTCHA_REPLICA)
            first = await page.evaluate(shein_challenge.STATE_JS)
            await page.evaluate("() => document.getElementById('nine-captcha-custom').shadowRoot.querySelector('.nine-fail').style.display = 'block'")
            failed = await page.evaluate(shein_challenge.STATE_JS)
            await page.set_content('<div><span></span><span>I am human</span></div>')
            one_pass = await page.evaluate(shein_challenge.STATE_JS)
            await page.set_content(_ICON_CLICK_REPLICA)
            await page.wait_for_timeout(300)
            icon_click = await page.evaluate(shein_challenge.STATE_JS)
            await browser.close()
            return first, failed, one_pass, icon_click

    res = asyncio.run(go())
    if res is None:
        return
    first, failed, one_pass, icon_click = res
    assert first["stage"] == "nine_captcha" and len(first["tiles"]) == 9, first
    assert first["icon"] and first["icon"][2] == 54, f"visible icon not found: {first['icon']}"
    assert first["refresh"] and first["result"] is None and first["loading"] is False
    assert len(set(first["srcs"])) == 9
    assert failed["result"] == "fail"
    assert one_pass["stage"] == "one_pass" and one_pass["checkbox"], one_pass
    assert icon_click["stage"] == "icon_click", icon_click
    assert [round(v) for v in icon_click["image"][2:]] == [286, 286] and round(icon_click["icons"][3]) == 30, icon_click
    assert icon_click["confirm"] and icon_click["refresh"] and icon_click["loaded"] is True, icon_click


@check("every top-level module is in the Dockerfile COPY and pyproject py-modules (audit 2026-09-30: the wheel and image lacked shein_challenge, so every install failed on import)")
def _():
    import re as _re
    if not (ROOT / "Dockerfile").exists() and not (ROOT / "pyproject.toml").exists():
        return  # the Docker image's own copy of this suite ships neither
    docker = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    listed = set(_re.findall(r'"([a-z_]+)"', pyproject.split("py-modules", 1)[1].split("]", 1)[0]))
    for mod in sorted(pth.stem for pth in ROOT.glob("*.py")):
        assert f"{mod}.py" in docker, f"{mod}.py missing from the Dockerfile COPY"
        assert mod in listed, f"{mod} missing from pyproject py-modules"


@check("BEHAVIORAL: the one --rate-limit-cooldown retry runs even with --block-retries 0 (audit 2026-09-30: `continue` on the last range() iteration ended the loop, so the promised retry never happened), is still only ONE retry, and never spends a --block-retries attempt — all three engines, driven through run()")
def _():
    rate_limited = "<html><body>redirected to /risk/action/limit</body></html>"
    original = scraper_api_client.TwoCaptchaClient.scrape_url
    for mod in (playwright_scraper, selenium_scraper, puppeteer_scraper):
        for bodies, expected_calls, expected_rc in (
            ([rate_limited, _SEARCH_PAGE_HTML], 2, output_writer.EXIT_OK),
            ([rate_limited, rate_limited, _SEARCH_PAGE_HTML], 2, None),
        ):
            calls = []

            def fake(self, url, *, data_format="raw", timeout=60, wait_for=None, cdp_url=None, _b=bodies):
                calls.append(url)
                return scraper_api_client.ScrapeResult(target_status=200, headers={}, body=_b[min(len(calls), len(_b)) - 1])

            scraper_api_client.TwoCaptchaClient.scrape_url = fake
            try:
                with tempfile.TemporaryDirectory() as td:
                    args = mod.build_arg_parser().parse_args([
                        "--query", "dress", "--twocaptcha-key", "fake-key-for-test-only", "--scraper-api",
                        "--block-retries", "0", "--rate-limit-cooldown", "0.001", "--delay-jitter", "0",
                        "--out", str(Path(td) / "o.json"),
                    ])
                    rc = asyncio_run_maybe(mod, args)
            finally:
                scraper_api_client.TwoCaptchaClient.scrape_url = original
            assert len(calls) == expected_calls, f"{mod.__name__}: {len(calls)} scrape calls for {len(bodies)} bodies"
            if expected_rc is not None:
                assert rc == expected_rc, f"{mod.__name__}: rc {rc}"
            else:
                assert rc != output_writer.EXIT_OK, f"{mod.__name__}: a second rate limit must not be retried again"


def _real_gb():
    return json.loads((ROOT / "tests" / "fixtures" / "shein_search_live_dress_20260921.json").read_text(encoding="utf-8"))


@check("one malformed record in the REAL gbRawData keeps the other nine and is counted (audit 2026-09-30: a string salePrice on record 2 turned 10 products into 0, exit 4)")
def _():
    import copy as _copy
    data = _copy.deepcopy(_real_gb())
    data["results"]["bffProductsInfo"]["products"][1]["salePrice"] = "9.99"
    res = sp.parse_search_results("", max_results=10, raw_data=data)
    assert res.source_used == "gb_raw_data" and len(res.products) == 9, (res.source_used, len(res.products))
    assert res.rejected_rows == 1 and "record 1" in res.rejected_reasons[0]
    clean = sp.parse_search_results("", max_results=10, raw_data=_real_gb())
    assert clean.rejected_rows == 0 and len(clean.products) == 10


def _ld_page(node):
    return f'<script type="application/ld+json">{json.dumps(node)}</script>'


@check("a ProductGroup's price is the LOWEST variant price whatever the variant order, marked price_source=json_ld_min_variant (audit 2026-09-30: S=10/M=20 reordered flipped the price with no change on the site)")
def _():
    v = [{"@type": "Product", "offers": {"price": "10", "priceCurrency": "USD"}},
         {"@type": "Product", "offers": {"price": "20", "priceCurrency": "USD"}}]
    a = sp.parse_product_page(_ld_page({"@type": "ProductGroup", "name": "X", "hasVariant": v}), url="https://us.shein.com/x-p-1.html")
    b = sp.parse_product_page(_ld_page({"@type": "ProductGroup", "name": "X", "hasVariant": v[::-1]}), url="https://us.shein.com/x-p-1.html")
    assert a.price == b.price == 10.0 and a.currency == "USD", (a.price, b.price)
    assert a.price_source == b.price_source == "json_ld_min_variant"
    one = sp.parse_product_page(_ld_page({"@type": "Product", "name": "Y", "offers": {"price": "7"}}), url="https://us.shein.com/y-p-2.html")
    assert one.price == 7.0 and one.price_source == "json_ld"


@check("JSON-LD shapes that are legal and broke the parser (audit 2026-09-30): offers list/null/AggregateOffer, brand as a string, Product inside @graph, ImageObject — none crash, each reads the right value")
def _():
    u = "https://us.shein.com/z-p-3.html"
    p = sp.parse_product_page(_ld_page({"@type": "Product", "name": "A", "offers": [None, {"price": "5", "priceCurrency": "USD"}]}), url=u)
    assert (p.price, p.currency) == (5.0, "USD")
    p = sp.parse_product_page(_ld_page({"@type": "Product", "name": "A", "brand": "SHEIN", "offers": None}), url=u)
    assert p.brand == "SHEIN" and p.price is None
    p = sp.parse_product_page(_ld_page({"@graph": [{"@type": "BreadcrumbList"}, {"@type": "Product", "name": "G", "offers": {"price": "7"}}]}), url=u)
    assert p is not None and p.title == "G" and p.price == 7.0
    p = sp.parse_product_page(_ld_page({"@type": ["Product"], "name": "A", "image": [{"@type": "ImageObject", "contentUrl": "https://i/x.jpg"}],
                                        "offers": {"@type": "AggregateOffer", "lowPrice": "3.5"}}), url=u)
    assert p.image_url == "https://i/x.jpg" and p.price == 3.5


def _diff_run(td, name, rows, url, **kw):
    out = str(Path(td) / name)
    kw.setdefault("allow_empty", False)
    output_writer.finish_run(products=rows, out_path=out, fmt="json", engine="t", url=url, pages_requested=1,
                             pages_completed=1, failed_pages=None, blocked=False, remote_api_error=False,
                             started_at=0.0, **kw)
    return out


@check("diff_runs refuses different selections, never calls a currency switch a price change (even at the same number), reads a capped top-N's missing SKU as left_selection, and rejects a sidecar that does not describe its file (audit 2026-09-30)")
def _():
    dress, jeans = "https://us.shein.com/pdsearch/dress/", "https://us.shein.com/pdsearch/jeans/"
    with tempfile.TemporaryDirectory() as td:
        a = _diff_run(td, "a.json", [_mk_product("s1", 9.93, currency="USD")], dress)
        b = _diff_run(td, "b.json", [_mk_product("s1", 19.93, currency="EUR")], jeans)
        try:
            diff_runs.diff(a, b)
            raise AssertionError("different selections must be refused")
        except SystemExit as exc:
            assert "different selections" in str(exc)
        r = diff_runs.diff(a, b, allow_different_scope=True)
        assert not r["changed"] and len(r["currency_changed"]) == 1

        c = _diff_run(td, "c.json", [_mk_product("s1", 10.0, currency="USD")], dress)
        e = _diff_run(td, "e.json", [_mk_product("s1", 10.0, currency="EUR")], dress + "?")
        r = diff_runs.diff(c, e)
        assert r["currency_changed"] and not r["changed"], "same number, other currency must still be reported"

        f = _diff_run(td, "f.json", [_mk_product("s1"), _mk_product("s2")], dress, max_results=2)
        g = _diff_run(td, "g.json", [_mk_product("s1"), _mk_product("s3")], dress, max_results=2)
        r = diff_runs.diff(f, g)
        assert r["capped"] and r["left_selection"] == ["s2"] and r["removed"] == [] and r["added"] == ["s3"]
        h = _diff_run(td, "h.json", [_mk_product("s1"), _mk_product("s2")], dress, max_results=50)
        i = _diff_run(td, "i.json", [_mk_product("s1")], dress, max_results=50)
        r = diff_runs.diff(h, i)
        assert r["removed"] == ["s2"] and not r["capped"], "an uncapped run's missing SKU really is removed"

        Path(g).write_text("[]", encoding="utf-8")
        try:
            diff_runs.diff(f, g)
            raise AssertionError("a sidecar whose hash does not match must be refused")
        except SystemExit as exc:
            assert "output_sha256" in str(exc)


@check("_maybe_solve_captcha does not even ask the solver once the run's budget is spent, and counts a billed task (solved or solver error) against it — all three engines")
def _():
    import captcha_solver as _cs
    for mod in (playwright_scraper, selenium_scraper, puppeteer_scraper):
        calls = []
        original = mod.solve_when_blocked
        mod.solve_when_blocked = lambda **kw: calls.append(1) or {"action": "warning_solver_error", "detail": "x"}
        try:
            args = mod.build_arg_parser().parse_args(["--query", "x", "--max-solves", "1"])
            client = scraper_api_client.TwoCaptchaClient("fake-key-for-test-only")
            for _i in range(3):
                r = mod._maybe_solve_captcha(html="<html></html>", url="u", client=client, policy="when-blocked", args=args)
                if _inspect.iscoroutine(r):
                    asyncio.run(r)
        finally:
            mod.solve_when_blocked = original
        assert len(calls) == 1 and mod._budget(args).spent == 1, (mod.__name__, len(calls))
    assert _cs  # imported for parity with the engines' own import


@check("a 2Captcha account error (revoked key / zero balance, seen live 2026-09-30) stops the challenge after ONE round instead of spending every round on it")
def _():
    calls = []

    async def solve(task):
        calls.append(task)
        raise scraper_api_client.TwoCaptchaError("createTask failed: ERROR_KEY_DOES_NOT_EXIST The API key is missing")
    out = asyncio.run(shein_challenge.pass_risk_challenge(_FakeChallenge(grid_results=[]), None, max_rounds=5, solve=solve, step_timeout=2))
    assert len(calls) == 1 and not out.passed and "refused the account" in out.detail, (len(calls), out.detail)


@check("the credential scanner FINDS a planted key in every shape seen in the family (JSON-quoted, JSON-escaped, 32-hex next to a key word) and ignores placeholders, type hints and Python-name mappings — a scanner that cannot fail is not one")
def _():
    import importlib.util
    scanner = ROOT / ".github" / "ci_checks.py"
    if not (ROOT / ".github").is_dir():
        return
    spec = importlib.util.spec_from_file_location("shein_ci_checks_planted", scanner)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fake32 = "0123456789abcdef" * 2
    for planted in ('"api_key": "a8f3k2m9q7x1z5b4"', '{\\"api_key\\": \\"a8f3k2m9q7x1z5b4\\"}',
                    "TWOCAPTCHA_KEY=" + fake32, '"clientKey":"' + fake32 + '"'):
        assert mod.scan_text("planted.txt", planted), f"scanner missed a planted credential: {planted!r}"
    for harmless in ("api_key: Optional[str] = None", "TWOCAPTCHA_KEY=your-key-here", '"TWOCAPTCHA_KEY": "twocaptcha_key",'):
        assert not mod.scan_text("ok.txt", harmless), f"false positive: {harmless!r}"


@check("no workflow imports a local module inline — tests.yml calls ci_checks.py instead (an inline heredoc import is red only on the first push)")
def _():
    import re as _re
    if not (ROOT / ".github").is_dir():
        return  # the Docker image ships no .github/
    local = {p.stem for p in ROOT.glob("*.py")}
    for wf in (ROOT / ".github" / "workflows").glob("*.yml"):
        text = wf.read_text(encoding="utf-8")
        for m in _re.finditer(r"^\s*(?:from\s+([A-Za-z_]\w*)\s+import|import\s+([A-Za-z_]\w*))", text, _re.M):
            name = m.group(1) or m.group(2)
            assert name not in local, f"{wf.name}: imports local module {name!r} inline"
    assert "ci_checks.py --sample-check" in (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")


@check(".gitignore covers every artefact a run writes: .env copies, --dump-html challenge screenshots, *.pageN dumps, live/ — while sample outputs, fixtures and .env.example stay tracked")
def _():
    import subprocess as _sp
    if not (ROOT / ".git").exists():
        return
    must_ignore = [".env", ".env.bak", ".env.local", "shein_results_challenge/round1_grid.png",
                   "out.json.page3", "live/x.html", "shein_results_debug.html", "run.json",
                   "captures/a.html", "dumps/a.html", "out/a.json", "runs/a.json", "tmp/a.html", "dump.html"]
    must_keep = [".env.example", "sample_output.json", "sample_output.csv", "tests/fixtures/shein_search_live_dress_20260921.json",
                 "landing.html", "tests/fixtures/shein_risk_challenge_real.html", ".github/canary_assert.py"]
    for path in must_ignore:
        assert _sp.run(["git", "check-ignore", "-q", path], cwd=ROOT).returncode == 0, f"not ignored: {path}"
    for path in must_keep:
        assert _sp.run(["git", "check-ignore", "-q", path], cwd=ROOT).returncode != 0, f"wrongly ignored: {path}"


@check("Scraping Browser connect: a busy profile (HTTP 500) is retried 3x, a 401 fails at once and SAYS the endpoint expired, and a connect that never resolves (pyppeteer) is bounded — credentials never reach the message")
def _():
    sac = scraper_api_client
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    def run_with(failures, *, hang=False):
        attempts = []

        async def connect():
            attempts.append(1)
            if hang:
                await asyncio.sleep(3600)
            if len(attempts) <= len(failures):
                raise Exception(failures[len(attempts) - 1])
            return "browser"
        original = sac.CDP_CONNECT_TIMEOUT_S
        sac.CDP_CONNECT_TIMEOUT_S = 0.05
        try:
            return asyncio.run(sac.connect_with_retry(connect, redact=lambda m: m.replace("secretpw", "***"), sleep=fake_sleep)), attempts
        except RuntimeError as exc:
            return exc, attempts
        finally:
            sac.CDP_CONNECT_TIMEOUT_S = original

    busy = "WebSocket error: ws://u:secretpw@cb.2captcha.com:9222/ 500 Internal Server Error"
    result, attempts = run_with([busy, busy])
    assert result == "browser" and len(attempts) == 3 and sleeps == [3.0, 3.0], (result, attempts, sleeps)

    result, attempts = run_with(["WebSocket error: ws://u:secretpw@cb.2captcha.com:9222/ 401 Unauthorized"])
    assert isinstance(result, RuntimeError) and len(attempts) == 1
    assert "expire" in str(result) and "secretpw" not in str(result), str(result)

    result, attempts = run_with([], hang=True)
    assert isinstance(result, RuntimeError) and len(attempts) == 3 and "timed out" in str(result), (result, attempts)

    for mod in (playwright_scraper, puppeteer_scraper):
        src = (ROOT / f"{mod.__name__}.py").read_text(encoding="utf-8")
        assert "scraper_api_client.connect_with_retry(" in src, f"{mod.__name__}: connects without the shared policy"


@check("an unreviewed product has rating=None, not 0.0 (zero is not a rating); a reviewed one keeps its rating")
def _():
    import copy as _copy
    data = _copy.deepcopy(_real_gb())
    first = data["results"]["bffProductsInfo"]["products"][0]
    first["comment_num"], first["comment_rank_average"] = "0", "0"
    res = sp.parse_search_results("", max_results=10, raw_data=data)
    assert res.products[0].rating is None and res.products[0].review_count == 0
    assert any(p.rating for p in res.products[1:]), "reviewed products must keep their rating"


@check("icon_click: 'Successful!' in the widget's tips box is a pass in THAT round (live 2026-09-30 it was read as a rejection and cost a round), 'Verification Failed' is not")
def _():
    class Tips(_FakeIconClick):
        async def state(self):
            st = await super().state()
            if st.get("stage") == "icon_click" and self.last_confirm:
                st["tips"] = self.last_confirm
            return st

        async def click(self, x, y):
            if self.stage == "icon_click" and 449 <= y <= 485:
                self.last_confirm = "Successful!" if self.grid_results[0] == "success" else "Verification Failed"
                if self.grid_results[0] == "success":
                    # Live order: the sprite swaps first, the redirect comes later —
                    # which is what made the old code read success as a rejection.
                    self.grid_results.pop(0)
                    self.image_set += 1
                    self.reads = 0
                    self.redirect_in = 12
                    return
            await super().click(x, y)

    fake = Tips(grid_results=["fail", "success"])
    fake.last_confirm = ""
    pts = {"coordinates": [{"x": 100, "y": 100}, {"x": 300, "y": 200}, {"x": 500, "y": 400}]}
    calls = []

    async def solve(task):
        calls.append(task)
        return json.dumps(pts)
    out = asyncio.run(shein_challenge.pass_risk_challenge(fake, None, max_rounds=5, solve=solve, step_timeout=3, redirect_timeout=5))
    assert out.passed and out.rounds == 2 and len(calls) == 2, (out, len(calls))
    assert "icon_click" in out.detail, out.detail


# --------------------------------------------------------------------------- #
# page_flow — the ONE fetch loop. These replace sixteen
# per-engine structural checks that pinned the loop's features in three
# copies; the features now live in exactly one place, and the loop itself
# is driven end to end below with a fake engine answering from the REAL
# 2026-09-21 gbRawData capture.
# --------------------------------------------------------------------------- #
_ENGINES = (playwright_scraper, selenium_scraper, puppeteer_scraper)
_SESSION_CLASS = {"playwright_scraper": "_PlaywrightSession", "selenium_scraper": "_SeleniumSession", "puppeteer_scraper": "_PyppeteerSession"}
_ENGINE_CLASS = {"playwright_scraper": "_PlaywrightEngine", "selenium_scraper": "_SeleniumEngine", "puppeteer_scraper": "_PyppeteerEngine"}


@check("the fetch loop exists ONCE: no engine carries its own scrape/retry/cooldown/finish_run copy, each calls page_flow.run_browser and page_flow.run_scraper_api exactly once (three copies had drifted — Playwright never detected a dead proxy)")
def _():
    import ast as _ast
    for mod in _ENGINES:
        src = (ROOT / f"{mod.__name__}.py").read_text(encoding="utf-8")
        tree = _ast.parse(src)
        defs = {n.name for n in _ast.walk(tree) if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef))}
        for gone in ("scrape_search", "scrape_product_page", "_scrape_via_scraper_api"):
            assert gone not in defs, f"{mod.__name__}: still defines its own {gone}"
        for fragment in ("block_attempt", "_cooldown_used = True", "finish_run(", "safe_parse_search_results(", "report_failure("):
            assert fragment not in src, f"{mod.__name__}: loop logic {fragment!r} outside page_flow"
        assert src.count("page_flow.run_browser(") == 1 and src.count("page_flow.run_scraper_api(") == 1, mod.__name__
        assert mod._jittered_delay is page_flow.jittered_delay


@check("shared-loop ops set, derived from page_flow's own AST (every session.<op> / engine.<op> the loop uses) — each engine's session and engine class provides all of them, so a new op cannot be added to the loop and forgotten in one engine")
def _():
    import ast as _ast
    tree = _ast.parse((ROOT / "page_flow.py").read_text(encoding="utf-8"))
    ops = {"session": set(), "engine": set()}
    for node in _ast.walk(tree):
        if isinstance(node, _ast.Attribute) and isinstance(node.value, _ast.Name) and node.value.id in ops:
            ops[node.value.id].add(node.attr)
    assert {"goto", "url", "content", "gb_raw_data", "scroll", "pass_risk_challenge", "solve_captcha", "close"} <= ops["session"], ops
    assert {"open", "sleep", "readiness_s"} <= ops["engine"], ops
    for mod in _ENGINES:
        session_cls = getattr(mod, _SESSION_CLASS[mod.__name__])
        engine_cls = getattr(mod, _ENGINE_CLASS[mod.__name__])
        missing = [o for o in ops["session"] if not hasattr(session_cls, o)]
        assert not missing, f"{mod.__name__}: session lacks {missing}"
        missing = [o for o in ops["engine"] if o != "name" and not hasattr(engine_cls, o)]
        assert not missing, f"{mod.__name__}: engine lacks {missing}"
        assert engine_cls.name == mod.ENGINE_NAME


@check("page_flow carries every loop rule the old per-engine checks pinned, once: gateway by RISK_GATEWAY_URL_MARKERS (not one hardcoded path), stale-marker corroboration past round 0, markers block only with no cards, product-page solve with its own count, the zero-products diagnostic, the --scraper-api-cdp one-time fallback and profile-reuse warning, jitter on every scroll/retry/cooldown wait, the challenge pass BEFORE the gateway judgement")
def _():
    src = (ROOT / "page_flow.py").read_text(encoding="utf-8")
    for fragment in (
        "sp.RISK_GATEWAY_URL_MARKERS", "round_num > 0 and not _on_gateway(", "not re-flagging this round as a captcha block",
        "if captcha_detected and not cards_present:", "count_product_links=parsed", "sp.diagnose_unexpected_page(html)",
        'state["fallback_used"] = True', "args.scraper_api_cdp and not args.scraper_api_profile_id", "each run gets a fresh",
        "jittered_delay(args.scroll_delay", "jittered_delay(args.retry_delay", "jittered_delay(args.rate_limit_cooldown",
        "is_proxy_dead_error(last_error)", "cdp_url=state[\"cdp_url\"]", "scraping_browser_connection_url(",
    ):
        assert fragment in src, f"page_flow lost: {fragment!r}"
    assert 'if "/risk/challenge" in' not in src, "hardcoded single gateway path"
    gate = src.index("async def _gateway_checks")
    body = src[gate:src.index("\nasync def ", gate + 10)]
    assert body.index("pass_risk_challenge(") < body.index("current = await session.url()") < body.index("_on_gateway(current)"), (
        "the URL the gateway judgement reads must be taken AFTER the challenge pass")
    assert src.count("await session.pass_risk_challenge(") == 1 and "_gateway_checks(" in src[src.index("async def fetch_product_page"):]


@check("each engine: flags the loop reads exist with the documented defaults, autosolve is armed where the page is opened (Playwright/pyppeteer), and every generic-solve call site carries the run's budget")
def _():
    for mod in _ENGINES:
        a = mod.build_arg_parser().parse_args(["--query", "x"])
        assert (a.block_retries, a.rate_limit_cooldown, a.risk_challenge_rounds, a.max_solves) == (2, 0.0, 5, 8), mod.__name__
        assert a.delay_jitter == 0.3 and hasattr(a, "scraper_api_cdp") and hasattr(a, "scraper_api_profile_id")
        src = (ROOT / f"{mod.__name__}.py").read_text(encoding="utf-8")
        assert src.count("solve_when_blocked(") == 1 and src.count("budget.remaining() == 0") == 1, mod.__name__
        assert "budget=_budget(args)" in src and "args=self.args" in src, mod.__name__
    for mod in (playwright_scraper, puppeteer_scraper):
        cls_src = __import__("inspect").getsource(getattr(mod, _ENGINE_CLASS[mod.__name__]).open)
        assert "if self.autosolve:" in cls_src and "_enable_scraping_browser_auto_solve(" in cls_src, mod.__name__
    src = (ROOT / "shein_challenge.py").read_text(encoding="utf-8")
    assert src.count("await solve(") == src.count("budget.try_spend()") == 2


@check("jittered_delay spreads a wait over [1-j, 1+j], is never negative, and 0 jitter is exact (the one implementation, shared by all engines)")
def _():
    fn = page_flow.jittered_delay
    assert fn(3.0, 0.0) == 3.0 and fn(3.0, -1.0) == 3.0 and fn(0.0, 0.3) == 0.0 and fn(-1.0, 0.3) == 0.0
    samples = [fn(10.0, 0.3) for _ in range(200)]
    assert all(7.0 <= x <= 13.0 for x in samples) and len(set(samples)) > 1


# What each driver raises once its browser is gone (class name and text
# measured 2026-11-27 by killing a local Chromium under each driver).
_GONE_SHAPES = {
    "playwright": ("TargetClosedError", "Page.content: Target page, context or browser has been closed"),
    "puppeteer": ("NetworkError", "Protocol Error (Runtime.callFunctionOn): Session closed. "
                                  "Most likely the page has been closed."),
    "selenium": ("InvalidSessionIdException", "Message: invalid session id"),
    # pyppeteer, when the browser dies with the read already in flight (2026-11-30)
    "puppeteer-in-flight": ("NetworkError", "Protocol error Runtime.callFunctionOn: Target closed."),
}


def _gone(engine):
    name, message = _GONE_SHAPES[engine]
    return type(name, (Exception,), {})(message)


class _FakeSession:
    def __init__(self, script):
        self.script, self.closed, self.scrolls, self.reads = script, False, 0, 0

    async def goto(self, url):
        step = self.script.pop("goto", None)
        if isinstance(step, Exception):
            raise step
        return self.script.get("status", 200)

    async def url(self):
        return self.script.get("url", "https://us.shein.com/pdsearch/dress/")

    async def content(self):
        self.reads += 1
        gone = self.script.get("gone")  # (engine, the read on which its browser is gone)
        if gone and self.reads >= gone[1]:
            raise _gone(gone[0])
        return self.script.get("html", "")

    async def gb_raw_data(self):
        return self.script.get("raw")

    async def scroll(self):
        self.scrolls += 1
        if self.script.get("scroll_fails"):
            raise RuntimeError("scroll failed")

    async def pass_risk_challenge(self, client):
        if self.script.get("challenge_passes"):
            self.script["url"] = "https://us.shein.com/pdsearch/dress/"
            return True
        return False

    async def solve_captcha(self, **kw):
        return None

    async def close(self):
        self.closed = True


class _FakeEngine:
    name = "fake"
    readiness_s = 0

    def __init__(self, scripts):
        self.scripts, self.sessions, self.slept = list(scripts), [], []

    async def open(self, proxy):
        script = self.scripts.pop(0) if len(self.scripts) > 1 else dict(self.scripts[0])
        sess = _FakeSession(dict(script))
        self.sessions.append(sess)
        return sess

    async def sleep(self, seconds):
        self.slept.append(seconds)


def _flow(scripts, argv=(), *, product=False, pool=None):
    import argparse as _ap
    args = playwright_scraper.build_arg_parser().parse_args(["--query", "dress", "--delay-jitter", "0", *argv])
    page_flow.init_run_state(args, shein_challenge.SolveBudget)
    engine = _FakeEngine(scripts)
    with tempfile.TemporaryDirectory() as td:
        args.out = str(Path(td) / "o.json")
        url = "https://us.shein.com/x-p-1.html" if product else "https://us.shein.com/pdsearch/dress/"
        rc = asyncio.run(page_flow.run_browser(engine, args, start_url=url, is_product_page=product,
                                               proxy_pool=pool, client=None, started_at=0.0))
        meta = json.loads(Path(args.out + ".meta.json").read_text()) if Path(args.out + ".meta.json").exists() else None
    assert all(s.closed for s in engine.sessions), "every opened session must be closed"
    assert isinstance(_ap, object)
    return rc, meta, engine


@check("page_flow END TO END with a fake engine on the REAL gbRawData capture: a listing completes; a gateway page is blocked after exactly --block-retries+1 attempts; a passed challenge completes; a rate limit with --rate-limit-cooldown retries once and completes; a 403 is blocked; a scroll failure is partial; a product page parses its JSON-LD")
def _():
    real = _real_gb()
    ok = {"raw": real}
    rc, meta, eng = _flow([ok], ["--max-results", "10"])
    assert rc == output_writer.EXIT_OK and meta["product_count"] == 10 and meta["capped"] and meta["total_results"] > 10000, (rc, meta)

    gate = {"url": "https://us.shein.com/risk/challenge?captcha_type=909", "raw": None}
    rc, meta, eng = _flow([gate], ["--block-retries", "2"])
    assert rc == output_writer.EXIT_BLOCKED and len(eng.sessions) == 3 and meta is None, (rc, len(eng.sessions))

    rc, meta, eng = _flow([{**gate, "challenge_passes": True, "raw": real}], ["--max-results", "5"])
    assert rc == output_writer.EXIT_OK and meta["product_count"] == 5 and len(eng.sessions) == 1

    limit = {"url": "https://us.shein.com/risk/action/limit?x=1", "raw": None}
    rc, meta, eng = _flow([limit, ok], ["--rate-limit-cooldown", "0.001", "--block-retries", "0", "--max-results", "10"])
    assert rc == output_writer.EXIT_OK and len(eng.sessions) == 2 and 0.001 in eng.slept, (rc, len(eng.sessions), eng.slept)

    rc, meta, eng = _flow([{"status": 403, "raw": None}], ["--block-retries", "0"])
    assert rc == output_writer.EXIT_BLOCKED

    import copy as _copy
    few = _copy.deepcopy(real)
    few["results"]["bffProductsInfo"]["products"] = few["results"]["bffProductsInfo"]["products"][:3]
    rc, meta, eng = _flow([{"raw": few, "scroll_fails": True}], ["--max-results", "10"])
    assert rc == output_writer.EXIT_PARTIAL and meta["product_count"] == 3, (rc, meta)

    ld = '<script type="application/ld+json">' + json.dumps({"@type": "ProductGroup", "name": "P", "hasVariant": [
        {"@type": "Product", "offers": {"price": "12", "priceCurrency": "USD"}}]}) + "</script>"
    rc, meta, eng = _flow([{"html": ld, "url": "https://us.shein.com/x-p-1.html"}], product=True)
    assert rc == output_writer.EXIT_OK and meta["product_count"] == 1


@check("page_flow: a dead proxy on navigation is REPORTED to the pool as dead (the Playwright copy never did this — found while unifying the loop), a gateway page reports the exit as failing, and a healthy page as healthy")
def _():
    calls = []

    class Pool:
        def next(self):
            return proxy_pool.Proxy(host="10.0.0.1", port=8080)

        def report_failure(self, proxy, dead):
            calls.append(("fail", dead))

        def report_success(self, proxy):
            calls.append(("ok",))

    _flow([{"goto": Exception("net::ERR_PROXY_CONNECTION_FAILED at https://us.shein.com"), "raw": None}],
          ["--retries", "0", "--block-retries", "0"], pool=Pool())
    assert ("fail", True) in calls, calls
    calls.clear()
    _flow([{"url": "https://us.shein.com/risk/challenge?captcha_type=909", "raw": None}], ["--block-retries", "0"], pool=Pool())
    assert calls == [("fail", False)], calls
    calls.clear()
    _flow([{"raw": _real_gb()}], ["--max-results", "5"], pool=Pool())
    assert calls == [("ok",)], calls
    calls.clear()
    _flow([{"url": "https://us.shein.com/risk/challenge?captcha_type=909", "challenge_passes": True, "raw": _real_gb()}],
          ["--max-results", "5"], pool=Pool())
    assert ("fail", False) not in calls, f"a PASSED challenge must not mark the exit as failing: {calls}"


@check("page_flow: a browser that closes mid-run keeps the products gathered before it (exit 6, the round it died in failed), exits 5 with none, and never crashes (exit 1); a page that is only navigating is not a closed browser")
def _():
    # Live, 2026-11-27: with Chromium killed under the run, Selenium's
    # InvalidSessionIdException and pyppeteer's "Session closed" escaped
    # fetch_search's first page read and the run ended as a crash (exit 1).
    import copy as _copy
    few = _copy.deepcopy(_real_gb())
    few["results"]["bffProductsInfo"]["products"] = few["results"]["bffProductsInfo"]["products"][:3]
    for engine in _GONE_SHAPES:
        rc, meta, eng = _flow([{"raw": few, "gone": (engine, 2)}], ["--max-results", "10", "--block-retries", "0"])
        assert rc == output_writer.EXIT_PARTIAL, f"{engine}: a browser closed after page rows exited {rc}"
        assert meta["product_count"] == 3 and meta["status"] == "partial" and meta["failed_pages"] == [2], (engine, meta)
        rc, meta, eng = _flow([{"raw": few, "gone": (engine, 1)}], ["--block-retries", "0"])
        assert rc == output_writer.EXIT_REMOTE_API_ERROR and meta is None, f"{engine}: closed before any row exited {rc}"
        assert len(eng.sessions) == 1, f"{engine}: a closed browser must not be block-retried"
        rc, meta, eng = _flow([{"html": "", "url": "https://us.shein.com/x-p-1.html", "gone": (engine, 1)}], product=True)
        assert rc == output_writer.EXIT_REMOTE_API_ERROR, f"{engine}: a product page on a closed browser exited {rc}"
    assert page_flow.browser_gone(page_flow.BrowserClosed("the CDP connection dropped"))
    for message in ("Page.content: Unable to retrieve content because the page is navigating and changing the content.",
                    "Execution context was destroyed, most likely because of a navigation.",
                    "Page.goto: net::ERR_CONNECTION_CLOSED at https://us.shein.com/"):
        assert not page_flow.browser_gone(Exception(message)), message


@check("pyppeteer: a page read that never settles on a dropped CDP connection is a closed browser, not a hang")
def _():
    class _Conn:
        _connected = False

    class _Browser:
        _connection = _Conn()

    session = puppeteer_scraper._PyppeteerSession(None, _Browser(), owns_browser=False, args=None)
    saved = puppeteer_scraper.READ_TIMEOUT_S
    puppeteer_scraper.READ_TIMEOUT_S = 0.05
    try:
        asyncio.run(session._read(asyncio.sleep(60)))
        raise AssertionError("a read that never settles returned")
    except page_flow.BrowserClosed:
        pass
    finally:
        puppeteer_scraper.READ_TIMEOUT_S = saved


@check("parser failure: a served listing whose gbRawData states 500 products but parses to none exits 5 with stop_reason parser_found_nothing, never 4/empty; a listing stating 0 is still a genuine empty (4)")
def _():
    import copy as _copy
    broken = _copy.deepcopy(_real_gb())
    broken["results"]["sum"] = 500
    broken["results"]["bffProductsInfo"]["products_renamed"] = broken["results"]["bffProductsInfo"].pop("products")
    rc, meta, _eng = _flow([{"raw": broken}], ["--block-retries", "0"])
    assert rc == output_writer.EXIT_REMOTE_API_ERROR and meta is None, (rc, meta)
    rc, meta, _eng = _flow([{"raw": broken}], ["--block-retries", "0", "--allow-empty"])
    assert rc == output_writer.EXIT_REMOTE_API_ERROR and meta["stop_reason"] == "parser_found_nothing", (rc, meta)
    empty = _copy.deepcopy(broken)
    empty["results"]["sum"] = 0
    rc, meta, _eng = _flow([{"raw": empty}], ["--block-retries", "0", "--allow-empty"])
    assert rc == output_writer.EXIT_ZERO_PRODUCTS and meta["stop_reason"] == "empty", (rc, meta)


_CDP_SECRET = "s3cret" + "pw"  # assembled so the credential scanner never sees a literal
_CDP_ENDPOINT = f"ws://user-zone-scraping_browser:{_CDP_SECRET}@cb.example.invalid:9222"
_LD_PAGE = ('<script type="application/ld+json">' + json.dumps({"@type": "ProductGroup", "name": "P", "hasVariant": [
    {"@type": "Product", "offers": {"price": "12", "priceCurrency": "USD"}}]}) + "</script>")


class _CdpScript:
    """Shared state for the fake CDP browsers below: the first page lands
    on SHEIN's rate limit; after --rate-limit-cooldown the provider has
    closed the profile's session. `disconnects` = whether the driver
    noticed (is_connected() False / a 'disconnected' event) — then the
    engine must reconnect; otherwise the next page open raises."""

    def __init__(self, *, disconnects: bool, error: BaseException):
        self.disconnects, self.error = disconnects, error
        self.opens, self.connects, self.dead, self.listeners = 0, 0, False, []

    def page_url(self) -> str:
        return "https://us.shein.com/risk/action/limit?x=1" if self.opens == 1 else "https://us.shein.com/x-p-1.html"

    def kill(self) -> None:
        self.dead = True
        if self.disconnects:
            for cb in self.listeners:  # pyppeteer emits 'disconnected' when the websocket goes away
                cb()


class _FakePwPage:
    def __init__(self, s):
        self.s, self.url = s, s.page_url()

    async def goto(self, url, **kw):
        return type("R", (), {"status": 200})()

    async def wait_for_timeout(self, ms):
        return None

    async def content(self):
        return _LD_PAGE

    async def evaluate(self, js):
        return None

    async def close(self):
        self.s.kill()  # the provider recycles the profile during the cooldown that follows


class _FakePwContext:
    def __init__(self, s):
        self.s = s

    async def new_page(self):
        self.s.opens += 1
        return _FakePwPage(self.s)


class _FakePwBrowser:
    def __init__(self, s):
        self.s, self.alive = s, True

    def is_connected(self):
        return self.alive and not (self.s.dead and self.s.disconnects)

    @property
    def contexts(self):
        return [] if self.s.dead else [_FakePwContext(self.s)]

    async def new_context(self, **kw):
        raise self.s.error  # what TargetClosedError looked like live, 2026-11-10

    async def close(self):
        self.alive = False


class _FakePyppPage:
    def __init__(self, s):
        self.s, self.url = s, s.page_url()

    async def goto(self, url, opts=None):
        return type("R", (), {"status": 200})()

    async def content(self):
        return _LD_PAGE

    async def evaluate(self, js):
        return None

    async def close(self):
        self.s.kill()


class _FakePyppBrowser:
    def __init__(self, s):
        self.s = s

    def on(self, event, cb):
        if event == "disconnected":
            self.s.listeners.append(cb)

    async def newPage(self):
        if self.s.dead:
            raise self.s.error
        self.s.opens += 1
        return _FakePyppPage(self.s)

    async def disconnect(self):
        return None


def _run_cdp_cooldown(engine: str, *, disconnects: bool):
    """The 2026-11-10 crash, offline: `--url <product> --rate-limit-cooldown`
    over --cdp-endpoint, the first page rate-limited, the profile's session
    closed by the provider during the wait. Returns (rc, meta, script, log)."""
    import logging as _logging
    if engine == "playwright":
        try:
            from playwright._impl._errors import TargetClosedError as _Closed
        except ImportError:  # no playwright installed: any playwright.Error subclass shape will do
            class _Closed(playwright_scraper.PlaywrightError):
                pass
        error = _Closed(f"BrowserContext.new_context: Target page, context or browser has been closed ({_CDP_ENDPOINT})")
    else:
        error = ConnectionError(f"Connection is closed ({_CDP_ENDPOINT})")  # pyppeteer's Connection.send(): the BUILTIN one
    s = _CdpScript(disconnects=disconnects, error=error)
    mod = playwright_scraper if engine == "playwright" else puppeteer_scraper
    saved = {n: getattr(mod, n) for n in ("async_playwright", "_connect_over_cdp", "pyppeteer_launch", "_launch") if hasattr(mod, n)}

    class _Pw:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *exc):
            return False

    async def connect(*_a, **_kw):
        s.connects += 1
        s.dead, s.listeners = False, []  # a fresh connection gets a working session again
        return _FakePwBrowser(s) if engine == "playwright" else _FakePyppBrowser(s)

    records = []
    handler = _logging.Handler()
    handler.emit = lambda r: records.append(r.getMessage())
    root = _logging.getLogger()
    root.addHandler(handler)
    try:
        if engine == "playwright":
            mod.async_playwright, mod._connect_over_cdp = (lambda: _Pw()), connect
        else:
            mod.pyppeteer_launch, mod._launch = object(), connect
        with tempfile.TemporaryDirectory() as td:
            out = str(Path(td) / "o.json")
            args = mod.build_arg_parser().parse_args([
                "--url", "https://us.shein.com/x-p-1.html", "--cdp-endpoint", _CDP_ENDPOINT,
                "--rate-limit-cooldown", "0.001", "--delay-jitter", "0", "--solve-captcha", "off",
                "--allow-empty", "--out", out,
            ])
            rc = asyncio_run_maybe(mod, args)
            meta_path = Path(out + ".meta.json")
            meta = json.loads(meta_path.read_text()) if meta_path.exists() else None
    finally:
        root.removeHandler(handler)
        for name, value in saved.items():
            setattr(mod, name, value)
    return rc, meta, s, "\n".join(records)


@check("a CDP session the provider closes during --rate-limit-cooldown ends as exit 5 / stop_reason remote_api_error (Playwright TargetClosedError, pyppeteer's builtin ConnectionError — neither is a RuntimeError, so the run used to crash with exit 1), never prints the endpoint's password, and a session the driver SEES disconnect is reconnected once and completes")
def _():
    for engine in ("playwright", "puppeteer"):
        rc, meta, s, logs = _run_cdp_cooldown(engine, disconnects=False)
        assert rc == output_writer.EXIT_REMOTE_API_ERROR, f"{engine}: expected exit 5, got {rc}\n{logs[-600:]}"
        assert meta and meta["stop_reason"] == "remote_api_error", (engine, meta)
        assert "Unhandled error" not in logs, f"{engine}: still reached the crash handler"
        assert "unusable" in logs and _CDP_SECRET not in logs, f"{engine}: error missing or not redacted:\n{logs[-600:]}"

        rc, meta, s, logs = _run_cdp_cooldown(engine, disconnects=True)
        assert rc == output_writer.EXIT_OK and meta["product_count"] == 1, f"{engine}: reconnect path got {rc}\n{logs[-600:]}"
        assert s.connects == 2 and s.opens == 2, (engine, s.connects, s.opens)
        assert _CDP_SECRET not in logs, engine


@check("a rate-limited zero-row run records stop_reason rate_limited (not blocked) when --allow-empty writes a sidecar")
def _():
    with tempfile.TemporaryDirectory() as td:
        out = str(Path(td) / "r.json")
        code = output_writer.finish_run(products=[], out_path=out, fmt="json", engine="t", url="u", pages_requested=1,
                                        pages_completed=0, failed_pages=None, blocked=True, remote_api_error=False,
                                        allow_empty=True, started_at=0.0, rate_limited=True)
        meta = json.loads(Path(out + ".meta.json").read_text())
    assert code == output_writer.EXIT_BLOCKED and meta["stop_reason"] == "rate_limited", (code, meta)


def _row(**kw):
    base = dict(sku="1", source="shein.com", category="c", title="t", brand="b", price=1.0, currency="USD",
                price_source="embedded_json", product_url="https://us.shein.com/x-p-1.html", image_url=None,
                scraped_at="2026-10-14T00:00:00Z")
    base.update(kw)
    return output_writer.Product(**base)


@check("atomic writes: a write that fails half-way leaves the previous output byte-identical and no temp file behind (json, csv and sidecar)")
def _():
    import os as _os
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "keep.json"
        out.write_text('[{"good": 1}]', encoding="utf-8")
        real_dump = output_writer.json.dump

        def bad_dump(obj, f, **kw):
            f.write('[{"partial')
            raise OSError("disk full")
        output_writer.json.dump = bad_dump
        try:
            try:
                output_writer.write_json([_row()], str(out))
                raise AssertionError("the injected failure did not raise")
            except OSError:
                pass
        finally:
            output_writer.json.dump = real_dump
        assert out.read_text(encoding="utf-8") == '[{"good": 1}]', out.read_text()
        assert sorted(_os.listdir(td)) == ["keep.json"], _os.listdir(td)
    src = _inspect.getsource(output_writer.write_meta) + _inspect.getsource(output_writer.write_csv)
    assert src.count("_atomic(") == 2, "write_meta and write_csv must both go through _atomic"


@check("atomic writes keep file modes: a new file gets 0o666 & ~umask (022 and 002), an existing file keeps its own mode")
def _():
    import os as _os
    with tempfile.TemporaryDirectory() as td:
        for umask, want in ((0o022, 0o644), (0o002, 0o664), (0o077, 0o600)):
            old = _os.umask(umask)
            try:
                path = Path(td) / f"m{umask:o}.csv"
                output_writer.write_csv([_row()], str(path))
            finally:
                _os.umask(old)
            got = _os.stat(path).st_mode & 0o777
            assert got == want, f"umask {umask:o}: mode {got:o}, want {want:o}"
        kept = Path(td) / "kept.json"
        kept.write_text("[]")
        _os.chmod(kept, 0o640)
        output_writer.write_json([_row()], str(kept))
        assert _os.stat(kept).st_mode & 0o777 == 0o640


@check("CSV formula cells are apostrophe-escaped in CSV only; numbers stay numbers; the sidecar counts them under the caller's extra")
def _():
    import csv as _csv
    rows = [_row(title="=HYPERLINK(\"x\")", brand="+cmd", category="@SUM(A1)", price=-5.0, store_code="\tx")]
    with tempfile.TemporaryDirectory() as td:
        out = str(Path(td) / "f.csv")
        code = output_writer.finish_run(products=rows, out_path=out, fmt="csv", engine="t", url="u", pages_requested=1,
                                        pages_completed=1, failed_pages=None, blocked=False, remote_api_error=False,
                                        allow_empty=False, started_at=0.0)
        with open(out, newline="", encoding="utf-8") as f:
            got = next(_csv.DictReader(f))
        meta = json.loads(Path(out + ".meta.json").read_text())
        jout = str(Path(td) / "f.json")
        output_writer.finish_run(products=rows, out_path=jout, fmt="json", engine="t", url="u", pages_requested=1,
                                 pages_completed=1, failed_pages=None, blocked=False, remote_api_error=False,
                                 allow_empty=False, started_at=0.0)
        jrow = json.loads(Path(jout).read_text())[0]
        out2 = str(Path(td) / "g.csv")
        output_writer.finish_run(products=rows, out_path=out2, fmt="csv", engine="t", url="u", pages_requested=1,
                                 pages_completed=1, failed_pages=None, blocked=False, remote_api_error=False,
                                 allow_empty=False, started_at=0.0, extra_meta={"csv_cells_escaped": "caller"})
        meta2 = json.loads(Path(out2 + ".meta.json").read_text())
    assert code == 0
    assert got["title"].startswith("'=") and got["brand"] == "'+cmd" and got["category"] == "'@SUM(A1)" and got["store_code"] == "'\tx", got
    assert got["price"] == "-5.0", got["price"]
    assert meta["csv_cells_escaped"] == 4, meta
    assert jrow["title"] == "=HYPERLINK(\"x\")", "JSON must keep the site's bytes"
    assert meta2["csv_cells_escaped"] == "caller", "the caller's extra must win over housekeeping"


@check("every engine rejects a negative count or delay with an argparse error naming the flag, and all three use the SAME type callable per flag")
def _():
    import contextlib as _cl
    import io as _io
    mods = (playwright_scraper, selenium_scraper, puppeteer_scraper)
    types = {}
    for mod in mods:
        for action in mod.build_arg_parser()._actions:
            if action.type is not None and action.dest != "min_score":
                types.setdefault(action.dest, set()).add(action.type)
    assert types, "no typed flags found"
    for dest, ts in types.items():
        assert len(ts) == 1, f"--{dest} has different types across engines: {ts}"
        assert next(iter(ts)) in (page_flow.positive_int, page_flow.nonnegative_int, page_flow.nonnegative_float), dest
    for mod in mods:
        for flag in ("--retries", "--retry-delay", "--scroll-delay", "--delay-jitter", "--rate-limit-cooldown",
                     "--block-retries", "--risk-challenge-rounds", "--max-solves", "--proxy-block-retries",
                     "--scraper-api-timeout"):
            err = _io.StringIO()
            try:
                with _cl.redirect_stderr(err):
                    mod.build_arg_parser().parse_args(["--query", "x", flag, "-1"])
                raise AssertionError(f"{mod.__name__} accepted {flag} -1")
            except SystemExit as exc:
                assert exc.code == 2, (mod.__name__, flag, exc.code)
            line = [l for l in err.getvalue().splitlines() if "error:" in l]
            assert line and flag in line[0], (mod.__name__, flag, err.getvalue()[-200:])
        assert mod.build_arg_parser().parse_args(["--query", "x", "--retries", "0"]).retries == 0


@check("a SHEIN_URL from .env/environment does not override a typed --query or --category; it still fills --url when nothing was typed; a typed --url is kept")
def _():
    import os as _os
    saved = _os.environ.get("SHEIN_URL")
    _os.environ["SHEIN_URL"] = "https://us.shein.com/Women-Jeans-c-1934.html"
    try:
        for mod in (playwright_scraper, selenium_scraper, puppeteer_scraper):
            src = _inspect.getsource(mod.main)
            assert "prefer_typed_target(args)" in src and src.index("apply_env") < src.index("prefer_typed_target"), mod.__name__
            args = env_config.apply_env(mod.build_arg_parser().parse_args(["--query", "dress"]), dotenv_path="/nonexistent/.env")
            page_flow.prefer_typed_target(args)
            url, _ = mod._resolve_start_url(args)
            assert "dress" in url and "Jeans" not in url, url
            args = env_config.apply_env(mod.build_arg_parser().parse_args([]), dotenv_path="/nonexistent/.env")
            page_flow.prefer_typed_target(args)
            assert mod._resolve_start_url(args)[0] == "https://us.shein.com/Women-Jeans-c-1934.html"
            args = env_config.apply_env(mod.build_arg_parser().parse_args(["--url", "https://us.shein.com/x-p-1.html", "--query", "d"]),
                                        dotenv_path="/nonexistent/.env")
            page_flow.prefer_typed_target(args)
            assert args.url == "https://us.shein.com/x-p-1.html"
    finally:
        if saved is None:
            _os.environ.pop("SHEIN_URL", None)
        else:
            _os.environ["SHEIN_URL"] = saved


@check("canary: a blocked (3), empty (4), never-obtained (5) or thin run is RED; exit 3 is excused only in the datacentre job; the live job FAILS without its secret instead of skipping")
def _():
    gh = ROOT / ".github"
    if not gh.is_dir():
        return  # the Docker image ships no .github/
    import importlib.util as _ilu
    spec = _ilu.spec_from_file_location("canary_assert", gh / "canary_assert.py")
    ca = _ilu.module_from_spec(spec)
    spec.loader.exec_module(ca)
    import contextlib as _cl
    import io as _io
    with tempfile.TemporaryDirectory() as td:
        out = str(Path(td) / "c.json")
        rows = [{"title": f"t{i}", "price": 1.0} for i in range(12)]
        Path(out).write_text(json.dumps(rows))
        Path(out + ".meta.json").write_text(json.dumps({"product_count": 12, "status": "complete"}))
        with _cl.redirect_stdout(_io.StringIO()):
            assert ca.judge(out, 0) == 0
            for code in (1, 2, 3, 4, 5):
                assert ca.judge(out, code) == 1, f"exit {code} passed the live canary"
            assert ca.judge(out, 3, refusal_expected=True) == 0
            for code in (4, 5):
                assert ca.judge(out, code, refusal_expected=True) == 1, f"exit {code} passed the datacentre canary"
            Path(out).write_text(json.dumps(rows[:3]))
            assert ca.judge(out, 0) == 1, "3 rows passed"
            Path(out).write_text(json.dumps([{"title": "t", "price": None}] * 12))
            assert ca.judge(out, 0) == 1, "unpriced rows passed"
    wf = (gh / "workflows" / "canary.yml").read_text(encoding="utf-8")
    live = wf[wf.index("  canary-live:"):]
    assert "workflow_dispatch'" not in live and "event_name" not in live, "canary-live must run on the schedule too"
    assert "::error::canary-live needs the SHEIN_CDP_ENDPOINT" in live and "exit 1" in live
    assert wf.count("canary_assert.py") == 2 and "--refusal-expected" not in live


@check("diff_runs: the same rows written as JSON and as CSV compare equal (CSV text prices, empty cells and formula escapes are normalised), so --fail-on-change cannot fire on a format change")
def _():
    rows = [_row(sku="1", price=12.5, title="=x"), _row(sku="2", price=None, original_price=20.0)]
    with tempfile.TemporaryDirectory() as td:
        for name, fmt in (("a.json", "json"), ("b.csv", "csv")):
            output_writer.finish_run(products=rows, out_path=f"{td}/{name}", fmt=fmt, engine="t",
                                     url="https://us.shein.com/pdsearch/dress/", pages_requested=1, pages_completed=1,
                                     failed_pages=None, blocked=False, remote_api_error=False, allow_empty=False,
                                     started_at=0.0)
        report = diff_runs.diff(f"{td}/a.json", f"{td}/b.csv")
    assert not report["changed"] and not report["source_changed"] and not report["added"] and not report["removed"], report


@check("tests.yml runs the credential scan through ci_checks.py itself, not a narrower inline grep")
def _():
    gh = ROOT / ".github"
    if not gh.is_dir():
        return  # the Docker image ships no .github/
    wf = (gh / "workflows" / "tests.yml").read_text(encoding="utf-8")
    assert "run: python3 .github/ci_checks.py\n" in wf and "grep -rnE" not in wf

def _load_ci_checks():
    """.github/ci_checks.py as a module, or None where it is not shipped
    (the Docker image copies no .github/)."""
    import importlib.util
    scanner = ROOT / ".github" / "ci_checks.py"
    if not scanner.exists():
        return None
    spec = importlib.util.spec_from_file_location("shein_ci_checks_files", scanner)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _shipped_files() -> list:
    """The files this repo ships: `git ls-files` in a clone; in a copy with
    no .git (a "Download ZIP" of the repo, where a user then follows README
    Quick start and creates .venv/ and .env), every file .gitignore does not
    exclude — the same walk the credential scanner uses. The Docker image
    has neither .git nor .github/ nor a .gitignore, only its explicit COPY
    list, so a plain walk minus virtualenvs and .env copies is exact there."""
    import subprocess as _sp
    ci = _load_ci_checks()
    if ci is not None:
        listed = ci._git_files()
        return [p for p in listed if (ROOT / p).exists()] if listed is not None else ci.unignored_files()
    try:
        return _sp.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    except (OSError, _sp.CalledProcessError):
        venvs = {p.parent for p in ROOT.rglob("pyvenv.cfg")}
        return [str(p.relative_to(ROOT)) for p in ROOT.rglob("*")
                if p.is_file() and ".git" not in p.parts and not any(v in p.parents for v in venvs)
                and not (p.name.startswith(".env") and p.name != ".env.example")]


@check("README Quick start in a copy WITHOUT .git (Download ZIP) leaves the scanners green: a filled-in .env and a .venv/ are skipped, .env.example and every tracked file are still scanned, the planted credential is still FOUND outside the ignored files, and the .gitignore-aware walk lists exactly what `git ls-files` does in a clone")
def _():
    import shutil
    import subprocess as _sp
    ci = _load_ci_checks()
    if ci is None:
        return  # the Docker image ships no .github/
    rules = ci.gitignore_rules()
    if not rules:
        return  # no .gitignore in this copy
    for rel, is_dir, ignored in [
        (".env", False, True), (".env.local", False, True), (".env.example", False, False),
        (".venv", True, True), (".venv-puppeteer", True, True), ("venv", True, True),
        ("sample_output.json", False, False), ("shein_results.json", False, True),
        ("tests/fixtures/x.json", False, False), ("landing.html", False, False), ("page.html", False, True),
        ("smoke_test.py", False, False), ("tests/fixtures", True, False),
    ]:
        assert ci.is_gitignored(rel, rules, is_dir=is_dir) is ignored, (rel, ignored)

    listed = ci._git_files()
    if listed is not None:  # a real clone: the fallback walk must agree with git exactly
        walk = set(ci.unignored_files())
        assert walk == set(listed), f"walk vs git: only walk {sorted(walk - set(listed))[:5]}, only git {sorted(set(listed) - walk)[:5]}"

    login, secret = "k7f3q9" + "zone", "Zq81mW" + "v4tR"  # not placeholder-shaped: the scanner WOULD flag them
    with tempfile.TemporaryDirectory() as td:
        copy = Path(td) / "shein-scraper-main"
        copy.mkdir()
        for rel in ([".gitignore", ".env.example", "README.md", "smoke_test.py"]):
            shutil.copy2(ROOT / rel, copy / rel)
        (copy / ".github").mkdir()
        shutil.copy2(ROOT / ".github" / "ci_checks.py", copy / ".github" / "ci_checks.py")
        (copy / ".env").write_text(f"SHEIN_CDP_ENDPOINT=ws://{login}:{secret}@cb.2captcha.com:9222\n")
        site = copy / ".venv" / "lib" / "python3" / "site-packages" / "pkg"
        site.mkdir(parents=True)
        (copy / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
        (site / "core.py").write_text("# see \u00a7 4.2 of the play" "book; ws://" + login + ":" + secret + "@cb.2captcha.com/\n")
        files = _sp.run([__import__("sys").executable, "-c",
                         "import sys; sys.path.insert(0, '.github'); import ci_checks; print('\\n'.join(ci_checks.repository_files()))"],
                        cwd=copy, capture_output=True, text=True, timeout=30)
        assert files.returncode == 0, files.stderr
        names = set(files.stdout.split())
        assert ".env.example" in names and "README.md" in names and ".github/ci_checks.py" in names, names
        assert not any(n == ".env" or n.startswith(".venv/") for n in names), names
        assert ci.scan_text(".env", (copy / ".env").read_text()), "the planted .env must be credential-shaped, or skipping it proves nothing"
        clean = _sp.run([__import__("sys").executable, ".github/ci_checks.py"], cwd=copy, capture_output=True, text=True, timeout=30)
        assert clean.returncode == 0, f"scanner flagged an ignored file:\n{clean.stdout}{clean.stderr}"
        assert secret not in clean.stdout + clean.stderr
        (copy / "notes.md").write_text(f"endpoint ws://{login}:{secret}@cb.2captcha.com:9222\n")
        dirty = _sp.run([__import__("sys").executable, ".github/ci_checks.py"], cwd=copy, capture_output=True, text=True, timeout=30)
        assert dirty.returncode == 1 and "notes.md" in dirty.stdout, "a credential in a non-ignored file must still fail the scan"


# Tokens assembled from pieces so this file does not match itself.
_PRIVATE_CITATION_TOKENS = ("CLAUDE" + ".md", "claude" + "_2scraper", "2scraper" + "_repo_rules", "\u00a7",
                            "CLAUDE" + " (", "play" + "book")


@check("no shipped file cites the maintainers' private notes (their file names or section-sign references)")
def _():
    listed = _shipped_files()
    hits = []
    scanned = 0
    for rel in listed:
        path = ROOT / rel
        if not path.is_file() or path.suffix in (".png", ".jpg", ".gz", ".ico"):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        scanned += 1
        for n, line in enumerate(text.splitlines(), 1):
            if any(tok in line for tok in _PRIVATE_CITATION_TOKENS):
                hits.append(f"{rel}:{n}")
    assert scanned > 10, f"scanned only {scanned} files"
    assert not hits, f"{len(hits)} lines cite private notes, e.g. {hits[:5]}"


def run() -> int:
    """All @check-decorated functions above already ran at import time
    (that's the point — see the `check()` docstring) and self-registered
    into RESULTS. This just reports them."""
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = [(n, d) for n, ok, d in RESULTS if not ok]
    print(f"smoke_test: {passed}/{len(RESULTS)} checks passed")
    for name, detail in failed:
        print(f"  FAIL: {name}\n        {detail}")
    return 0 if not failed else 1


if __name__ == "__main__":
    import sys
    sys.exit(run())
