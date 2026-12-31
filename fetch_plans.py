#!/usr/bin/env python3
"""Subscription-plans layer: provider-official plan pages -> data/plans.json
+ site/plans.js.

Per provider in data/sources.json:
  1. static fetch (robots-checked, 7-day cache, browser UA — consumer
     marketing pages) -> text; headless-Firefox render fallback when the
     static body is too short (selenium optional; absence = provider
     unavailable this run, non-fatal).
  2. LLM extraction — z.ai glm-5.3-flash (coding plan) primary,
     OpenRouter free + 1min.ai fallbacks per call (same pattern as
     cellsite). Schema records limits in the
     provider's OWN unit (tokens/requests/messages/credits/multiplier/
     fair-use) plus a verbatim quote; opaque plans are NEVER converted
     into invented token numbers.
  3. validation gates: price-on-page, quote-on-page (normalized substring),
     plan-name uniqueness. A plan whose quote fails the page check loses
     the quote and drops to clarity=undisclosed; a plan whose price fails
     the page check is dropped entirely. Clarity tier is derived here,
     never trusted from the model.

Fails only if every provider fails; per-provider failures are WARNed and
retried next run. Prints STATUS:changed|unchanged for update.sh.

Out of scope by design (user directives): community-measured limits
(third-party republishing) and logged-in in-app meters (auth walls).
"""
import atexit
import hashlib
import html as htmlmod
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import urllib.robotparser

UA = "aisite/0.1 (AI plan survey; contact: local)"
BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/2010-01-01 Firefox/128.0"
NET_SLEEP = 1.0
PAGE_TTL = 7 * 24 * 3600
TEXT_BUDGET = 14000

LLM_MODEL = "gpt-4o-mini"            # 1min.ai fallback (streaming endpoint)
LLM_URL = ("https://api.1min.ai/api/chat-with-ai?isStreaming=true"
           "&completions=gpt-4o-mini")
LLM_TIMEOUT = 300
LLM_FREE_MODEL = "nvidia/nemotron-3.5-lightning:free"
LLM_FREE_URL = "https://openrouter.ai/api/v1/chat/completions"
LLM_FREE_TIMEOUT = 150  # nemotron needs ~140s/call; fail fast past that
LLM_ZAI_MODEL = "glm-5.3-flash"      # z.ai coding plan, primary extractor
LLM_ZAI_URL = "https://api.z.ai/api/coding/paas/v4/chat/completions"
LLM_ZAI_TIMEOUT = 300

ROBOTS: "dict[str, urllib.robotparser.RobotFileParser | None]" = {}
_last_net = 0.0


class _Redirect308(urllib.request.HTTPRedirectHandler):
    """urllib has no handler for 308 and raises HTTPError; route it through
    the 301 handler so permanent redirects (http->https, locale prefixes)
    are followed."""
    def http_error_308(self, req, fp, code, msg, headers):
        return self.http_error_301(req, fp, 301, msg, headers)


urllib.request.install_opener(
    urllib.request.build_opener(_Redirect308()))

LLM_PROMPT = """You extract the CURRENTLY-SOLD consumer subscription plans of one AI provider from its webpage text. Return ONLY a JSON array (no prose, no markdown). One element per plan:
{{"name": "<the plan's own name, short>", "price_monthly_usd": <number, 0 if free>, "annual_only": <true if billed annually with no monthly option>, "api_credits_monthly_usd": <number of included monthly API credits in USD, or null>, "limit_unit": "<tokens|requests|messages|credits|multiplier|fair-use>", "limit_value": <number ONLY if the page states an explicit numeric allowance in that unit, else null>, "limit_window": "<'5-hour'|'daily'|'weekly'|'monthly'|null, as stated>", "limit_reference": "<plan name the multiplier refers to, else null>", "limits_detail": "<=140 chars: when the page publishes per-model usage limits for the plan, summarize them with the provider's OWN numbers verbatim (e.g. 'per-model req/5h: GLM-5.3-Flash 6,320, Kimi K3 98; monthly $15-$60 equiv'), else empty>", "models_note": "<=80 chars: which models/tiers are included or restricted>", "note": "<=90 chars: key conditions (intro price, seat minimums, ads, etc.)>", "quote": "<=25 words, VERBATIM from the page: the sentence stating the usage limit, or if none, the closest statement about usage>"}
STRICT RULES:
- price_monthly_usd is a JSON NUMBER (no "$", no quotes, no units). EVERY purchasable plan has one — before setting null, re-read the page section for that plan. Free plans are 0.
- If the page lists per-model usage limits for a plan (requests per 5 hours/week/month, $-equivalents), put the representative numbers in limits_detail verbatim; do NOT average or invent new ones.
- Only plans a new customer can buy TODAY. Ignore enterprise/contact-sales plans unless a per-seat price is listed on the page. Ignore historical prices ("was", "formerly").
- NEVER invent numbers. If the page gives no numeric allowance: limit_value null and limit_unit "fair-use" when vague words ('limited', 'expanded', 'more') are used. Record what IS stated in the quote.
- Relative multipliers ("5x Pro usage every week") -> limit_unit "multiplier", limit_value 5, limit_reference "Pro".
- Included API credits are real numbers on the page -> api_credits_monthly_usd.
- The quote MUST be copied word-for-word from the page text below. Do not paraphrase.
- ONE element per plan; never emit the same plan name twice.
- If the page shows no purchasable consumer plans, return [].

WEBPAGE TEXT:
"""


def die(msg: str) -> None:
    print(msg, file=sys.stderr)
    sys.exit(1)


def sleep_polite() -> None:
    global _last_net
    wait = _last_net + NET_SLEEP - time.time()
    if wait > 0:
        time.sleep(wait)
    _last_net = time.time()


def robots_ok(url: str, ua: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    base = f"{parts.scheme}://{parts.netloc}"
    if base not in ROBOTS:
        rp = urllib.robotparser.RobotFileParser()
        try:
            sleep_polite()
            rp.parse(urllib.request.urlopen(urllib.request.Request(
                base + "/robots.txt", headers={"User-Agent": UA}),
                timeout=15).read().decode("utf-8", "replace"))
        except Exception:
            rp = None  # unreachable robots.txt: treat as allow
        ROBOTS[base] = rp
    rp = ROBOTS[base]
    return True if rp is None else rp.can_fetch(ua, url)


def fetch(url: str, ua: str = UA) -> "tuple[str, bool]":
    """-> (html, fresh) with 7-day disk cache under data/cache/plans."""
    from pathlib import Path
    d = Path(__file__).resolve().parent / "data" / "cache" / "plans"
    d.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(url.encode()).hexdigest()[:20]
    f, meta_f = d / (key + ".html"), d / (key + ".meta")
    if f.exists() and meta_f.exists() and \
            time.time() - meta_f.stat().st_mtime < PAGE_TTL:
        return f.read_text("utf-8", "replace"), False
    if not robots_ok(url, ua):
        raise PermissionError(f"robots disallow: {url}")
    req = urllib.request.Request(url, headers={
        "User-Agent": ua, "Accept": "text/html,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9"})
    sleep_polite()
    with urllib.request.urlopen(req, timeout=25) as r:
        raw = r.read(3_000_000)
    f.write_bytes(raw)
    meta_f.write_text(url + "\n")
    return raw.decode("utf-8", "replace"), True


_DRIVER = None


def _quit_driver() -> None:
    global _DRIVER
    if _DRIVER is not None:
        try:
            _DRIVER.quit()
        except Exception:
            pass
        _DRIVER = None


def render_fetch(url: str) -> str:
    """Headless-Firefox innerText for JS-rendered pages. Raises when
    selenium/geckodriver are unavailable — caller treats as unavailable."""
    global _DRIVER
    from pathlib import Path
    d = Path(__file__).resolve().parent / "data" / "cache" / "render"
    d.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(url.encode()).hexdigest()[:20]
    f = d / (key + ".txt")
    if f.exists() and time.time() - f.stat().st_mtime < PAGE_TTL:
        return f.read_text("utf-8", "replace")
    if not robots_ok(url, BROWSER_UA):
        raise PermissionError(f"robots disallow: {url}")
    if _DRIVER is None:
        import shutil
        from selenium import webdriver
        from selenium.webdriver.firefox.options import Options
        from selenium.webdriver.firefox.service import Service
        opts = Options()
        opts.add_argument("-headless")
        ff, gd = shutil.which("firefox"), shutil.which("geckodriver")
        if ff:
            opts.binary_location = ff
        # Fedora selenium ships without Selenium Manager — give explicit
        # paths when they exist; default discovery still works elsewhere.
        svc = Service(gd) if gd else None
        _DRIVER = (webdriver.Firefox(options=opts, service=svc) if svc
                   else webdriver.Firefox(options=opts))
        _DRIVER.set_page_load_timeout(40)
        atexit.register(_quit_driver)
    sleep_polite()
    _DRIVER.get(url)
    _DRIVER.implicitly_wait(6)
    text = _DRIVER.execute_script("return document.body.innerText") or ""
    text = re.sub(r"[ \t]+", " ", text)
    if len(text) < 200:
        raise ValueError(f"render too short ({len(text)} chars): {url}")
    f.write_text(text)
    return text


def page_text(html: str) -> str:
    s = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>|<svg[\s\S]*?</svg>",
               " ", html)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", htmlmod.unescape(s))


def price_window(text: str, budget: int = TEXT_BUDGET) -> str:
    """Whole text when it fits (plan pages are small and the price/limit
    context must stay together); otherwise the densest $ cluster, capped."""
    if len(text) <= budget * 2:
        return text
    idx = [m.start() for m in re.finditer(r"\$\s*\d", text)]
    if not idx:
        return text[:budget]
    best_lo, best_hi, best_n = 0, 0, 0
    lo = 0
    for hi in range(len(idx)):
        while idx[hi] - idx[lo] > budget // 2:
            lo += 1
        n = hi - lo + 1
        if n > best_n:
            best_n, best_lo, best_hi = n, idx[lo], idx[hi]
    start = max(0, best_lo - budget // 4)
    return text[start:start + budget]


def coerce_price(v) -> "float | None":
    """LLM formatting repair: '$20', '20/mo', 'US$17' -> 20.0/17.0.
    Non-numeric garbage -> None (the price-on-page gate still decides)."""
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = re.search(r"\d[\d,]*\.?\d*", v.replace(",", ""))
        if m:
            try:
                return float(m.group(0))
            except ValueError:
                return None
    return None


def _norm_quote(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[‘’“”–—']", " ",
                                      s.lower())).strip()


class NoPricingEvidence(Exception):
    """Page fetched fine but contains no prices (bot wall, consent wall):
    extraction would hallucinate. An empty provider entry is the honest
    result and flushes any previous garbage for that provider."""


def _key_file(name: str) -> "object":
    from pathlib import Path
    return Path.home() / ".config" / name / "api_key"


def _or_call(prompt: str) -> str:
    key = _key_file("openrouter").read_text().strip()
    payload = json.dumps({"model": LLM_FREE_MODEL, "messages": [
        {"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(LLM_FREE_URL, data=payload, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json",
        "X-Title": "aisite"})
    with urllib.request.urlopen(req, timeout=LLM_FREE_TIMEOUT) as r:
        body = json.load(r)
    if "error" in body:
        raise RuntimeError(str(body["error"])[:150])
    out = body["choices"][0]["message"]["content"]
    if not isinstance(out, str) or not out.strip():
        raise RuntimeError("empty completion from openrouter free tier")
    return out


def _1min_call(prompt: str) -> str:
    key = _key_file("1min").read_text().strip()
    payload = json.dumps({"type": "UNIFY_CHAT_WITH_AI", "model": LLM_MODEL,
                          "promptObject": {"prompt": prompt}}).encode()
    req = urllib.request.Request(LLM_URL, data=payload, headers={
        "API-KEY": key, "Content-Type": "application/json"})
    out = []
    with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as resp:
        event = None
        for raw_line in resp:
            line = raw_line.decode("utf-8", "replace").rstrip("\n")
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
                if not data:
                    continue
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                if event == "content":
                    out.append(chunk.get("content", ""))
                elif event in ("error", "apiError"):
                    raise RuntimeError(chunk.get("message")
                                       or chunk.get("error") or "stream error")
    return "".join(out)


def _zai_call(prompt: str) -> str:
    from pathlib import Path
    key = (Path.home() / ".config" / "zai" / "apikey").read_text().strip()
    payload = json.dumps({"model": LLM_ZAI_MODEL, "messages": [
        {"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(LLM_ZAI_URL, data=payload, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=LLM_ZAI_TIMEOUT) as r:
        body = json.load(r)
    if "error" in body:
        raise RuntimeError(str(body["error"])[:150])
    out = body["choices"][0]["message"]["content"]
    if not isinstance(out, str) or not out.strip():
        raise RuntimeError("empty completion from z.ai")
    return out


def llm_call(prompt: str) -> str:
    """z.ai glm-5.3-flash (coding plan) first; OpenRouter free and
    1min.ai fallbacks per call. Raises only if ALL fail; callers keep
    prior data when that happens."""
    try:
        return _zai_call(prompt)
    except Exception as e:
        print(f"WARN: z.ai {LLM_ZAI_MODEL} failed, trying openrouter free: {e}",
              file=sys.stderr)
    try:
        return _or_call(prompt)
    except Exception as e:
        print(f"WARN: openrouter free tier failed, using 1min.ai: {e}",
              file=sys.stderr)
    return _1min_call(prompt)


def llm_extract(text: str) -> "list[dict]":
    """Cached on the page-text hash: extraction reruns only when the page
    actually changed. Stores the raw completion so validation drops can be
    diagnosed without re-paying for the call."""
    from pathlib import Path
    d = Path(__file__).resolve().parent / "data" / "cache" / "plans-llm"
    d.mkdir(parents=True, exist_ok=True)
    f = d / (hashlib.sha1(text.encode()).hexdigest()[:20] + ".json")
    if f.exists():
        return json.loads(f.read_text())["plans"]
    out = llm_call(LLM_PROMPT + text)
    m = re.search(r"\[[\s\S]*\]", out)
    if not m:
        raise ValueError("no JSON array in LLM output")
    plans = json.loads(m.group(0))
    if not isinstance(plans, list):
        raise ValueError("LLM output is not a list")
    f.write_text(json.dumps({"plans": plans, "raw_len": len(out)}))
    return plans


def clarity_of(p: dict) -> str:
    """Derived here, never trusted from the model."""
    if p.get("limit_unit") == "multiplier" and p.get("limit_reference"):
        return "relative"
    if p.get("limit_value") is not None and p.get("limit_unit") in (
            "tokens", "requests", "messages", "credits"):
        return "explicit"
    if p.get("limit_unit") == "requests" and \
            re.search(r"\d", p.get("limits_detail") or ""):
        return "explicit"  # per-model limit table with real numbers
    return "undisclosed"


def validate(plans: "list[dict]", src_text: str,
             provider: str) -> "tuple[list[dict], list[str]]":
    """Quote/price gates. Returns (kept_plans, dropped_descriptions)."""
    norm_src = _norm_quote(src_text)
    kept, dropped = [], []
    seen: set[str] = set()
    for p in plans:
        name = (p.get("name") or "").strip()
        if not name or _norm_quote(name) in seen:
            dropped.append(f"{provider}: duplicate/empty plan name {name!r}")
            continue
        seen.add(_norm_quote(name))
        price = coerce_price(p.get("price_monthly_usd"))
        if price is None:
            dropped.append(f"{provider}/{name}: no numeric price")
            continue
        # strong gate: the $-form must literally appear on the page. A bare
        # number is not enough — hallucinated prices survive coincidence
        # substring matches on price-free pages.
        if f"${price:g}" not in src_text:
            dropped.append(f"{provider}/{name}: price ${price:g} not on page")
            continue
        credits = coerce_price(p.get("api_credits_monthly_usd")) \
            if p.get("api_credits_monthly_usd") is not None else None
        if credits is not None and f"${credits:g}" not in src_text:
            dropped.append(f"{provider}/{name}: credits ${credits:g} not on "
                           f"page (dropped credit claim)")
            credits = None
        p["api_credits_monthly_usd"] = credits
        q = (p.get("quote") or "").strip()
        if q and _norm_quote(q) not in norm_src:
            q = ""  # fabricated or paraphrased quote: drop it, keep the plan
        if not q:
            dropped.append(f"{provider}/{name}: limit quote not on page "
                           f"(clarity -> undisclosed)")
        p["price_monthly_usd"] = price
        p["quote"] = q
        p["clarity"] = clarity_of(p)
        for k in ("limit_reference", "models_note", "note",
                  "limit_window", "limits_detail"):
            p[k] = p.get(k) or None
        kept.append(p)
    return kept, dropped


def main() -> None:
    from pathlib import Path
    root = Path(__file__).resolve().parent
    sources = json.loads((root / "data" / "sources.json").read_text())
    args = sys.argv[1:]
    only = args[args.index("--only") + 1] if "--only" in args else None

    # free-model gate: delisted/no-longer-free -> skip straight to 1min.ai
    free_ok = True
    try:
        with urllib.request.urlopen("https://openrouter.ai/api/v1/models",
                                    timeout=30) as r:
            models = json.load(r)["data"]
        m = next((x for x in models if x.get("id") == LLM_FREE_MODEL), None)
        if m is None:
            free_ok = False
            print(f"WARN: {LLM_FREE_MODEL} no longer listed; using 1min.ai",
                  file=sys.stderr)
        else:
            pr = m.get("pricing", {})
            if float(pr.get("prompt", 1) or 1) > 0 or \
                    float(pr.get("completion", 1) or 1) > 0:
                free_ok = False
                print(f"WARN: {LLM_FREE_MODEL} no longer free; using 1min.ai",
                      file=sys.stderr)
    except Exception as e:
        print(f"WARN: free-model price check failed: {e}", file=sys.stderr)

    providers, warns = [], []
    for src in sources["providers"]:
        name, url = src["name"], src["url"]
        if only and only not in name:
            continue
        text = ""
        fresh = False
        try:
            try:
                html, fresh = fetch(url, ua=BROWSER_UA)
                text = page_text(html)
            except Exception as e:
                warns.append(f"{name}: static fetch failed ({e}); trying render")
                print(f"WARN: {name}: static fetch failed ({e}); trying render",
                      file=sys.stderr)
            if len(text) < 400:
                text = render_fetch(url)  # JS-rendered / bot-blocked page
                html = ""
            # no pricing evidence -> don't extract at all. Extracting from a
            # price-free page (bot wall, cookie consent) yields hallucinated
            # plans; an empty result honestly flushes any previous garbage.
            if len(re.findall(r"\$\s*\d", text)) < 3:
                raise NoPricingEvidence(url)
            window = price_window(text)
            plans = llm_extract(window)
            plans, dropped = validate(plans, text, name)
            for d in dropped:
                warns.append(d)
            providers.append({
                "provider": name,
                "source_url": url,
                "as_of": time.strftime("%Y-%m-%d"),
                "plans": plans,
            })
            print(f"{name}: {len(plans)} plans "
                  f"({sum(1 for p in plans if p['clarity'] == 'explicit')} explicit, "
                  f"fresh={fresh})")
        except NoPricingEvidence as e:
            providers.append({"provider": name, "source_url": url,
                              "as_of": time.strftime("%Y-%m-%d"),
                              "plans": []})
            print(f"{name}: 0 plans ({e})", file=sys.stderr)
        except Exception as e:
            warns.append(f"{name}: FAILED {type(e).__name__}: {e}")
            print(f"WARN: {name}: {type(e).__name__}: {e}", file=sys.stderr)

    if not providers and not (root / "data" / "plans.json").exists():
        die("all providers failed and no previous data — exit 1")

    # merge with previous data: fresh results replace their provider only;
    # failed providers keep the last good extraction (cellsite pattern)
    out_path = root / "data" / "plans.json"
    fresh_by_name = {p["provider"]: p for p in providers}
    providers = []
    if out_path.exists():
        try:
            prev = json.loads(out_path.read_text())
            for p in prev["providers"]:
                providers.append(fresh_by_name.pop(p["provider"], p))
        except (ValueError, KeyError, json.JSONDecodeError):
            pass  # corrupt previous: fresh write wins
    providers.extend(fresh_by_name.values())
    providers.sort(key=lambda p: p["provider"].lower())

    data = {
        "_meta": {
            "sources": sources["providers"],
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00",
                                        time.gmtime()),
            "counts": {
                "providers": len(providers),
                "plans": sum(len(p["plans"]) for p in providers),
                "explicit": sum(1 for p in providers for pl in p["plans"]
                                if pl["clarity"] == "explicit"),
                "relative": sum(1 for p in providers for pl in p["plans"]
                                if pl["clarity"] == "relative"),
                "undisclosed": sum(1 for p in providers for pl in p["plans"]
                                   if pl["clarity"] == "undisclosed"),
            },
        },
        "providers": providers,
    }
    out_js = ("// generated by fetch_plans.py — do not edit\n"
              "window.PLANS_DATA = "
              + json.dumps(data, separators=(",", ":")) + ";\n")
    new_hash = hashlib.sha256(out_js.encode()).hexdigest()
    old = root / "site" / "plans.js"
    status = "unchanged" if old.exists() and hashlib.sha256(
        old.read_bytes()).hexdigest() == new_hash else "changed"
    if status == "changed":
        (root / "data").mkdir(exist_ok=True)
        (root / "data" / "plans.json").write_text(
            json.dumps(data, indent=1))
        old.write_text(out_js)

    for w in warns:
        print("WARN-LOG:", w)
    print(f"providers: {len(providers)}, "
          f"plans: {data['_meta']['counts']['plans']}")
    print(f"STATUS:{status}")


if __name__ == "__main__":
    main()
