#!/usr/bin/env python3
"""Fetch AI model catalog + per-token pricing into data/models.json + site/data.js.

Two public structured sources (no scraping, no keys):
  1. OpenRouter GET /api/v1/models   — ids, context length, $/token in/out/cache,
                                       modalities, supported parameters, open-weight flag
  2. LiteLLM model_prices_and_context_window.json (GitHub raw) — capability flags
                                       (vision/tools/reasoning/caching/pdf), max output
                                       tokens, deprecation dates; merged by normalized name.

Fails loudly (exit 1, nothing written) if either source is down or the data
fails validation — this runs unattended and must never emit garbage over good
data. Prints STATUS:changed|unchanged for update.sh.
"""
import hashlib
import json
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone

OR_URL = "https://openrouter.ai/api/v1/models"
LITELLM_URL = ("https://raw.githubusercontent.com/BerriAI/litellm/main/"
               "model_prices_and_context_window.json")
UA = "aisite/0.1 (model price survey)"
CACHE_DIR = "data/cache/endpoints"     # gitignored; hash-gated, 7-day TTL
CACHE_TTL_DAYS = 7
EPS_SHOW = 25                          # providers listed per row (rest counted)

VENDOR_DISPLAY = {
    "anthropic": "Anthropic", "openai": "OpenAI", "google": "Google",
    "meta-llama": "Meta", "deepseek": "DeepSeek", "moonshotai": "Moonshot AI",
    "qwen": "Qwen", "mistralai": "Mistral AI", "x-ai": "xAI", "z-ai": "Z.ai",
    "amazon": "Amazon", "microsoft": "Microsoft", "cohere": "Cohere",
    "minimax": "MiniMax", "nvidia": "NVIDIA", "tencent": "Tencent",
    "alibaba": "Alibaba", "baichuan": "Baichuan", "ai21": "AI21",
    "liquid": "Liquid", "openrouter": "OpenRouter", "nousresearch": "Nous",
    "switchpoint": "Switchpoint", "arcee": "Arcee", "sinaptik": "Sinaptik",
}

MIN_MODELS = 350          # sanity floor — OR had 491 on 2026-12-30
MAJOR_VENDORS = ("anthropic", "openai", "google", "meta-llama")


def http_json(url: str) -> object:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def model_hash(m: dict) -> str:
    """Gate for endpoint refetching: only when the model's priced shape changed."""
    basis = {"p": m.get("pricing"), "c": m.get("context_length"),
             "s": m.get("supported_parameters")}
    return hashlib.sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()[:16]


def fetch_endpoints(or_id: str) -> list[dict]:
    """Serving providers behind an OpenRouter listing: who you actually buy
    through, each with its own price. OpenRouter remains the billing
    connector; provider_name is the human label for majors but a raw slug
    for some vendors, where e.name ('Vendor | slug') carries the label."""
    req = urllib.request.Request(
        f"https://openrouter.ai/api/v1/models/{or_id}/endpoints",
        headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.load(r)["data"]
    eps = []
    for e in data.get("endpoints") or []:
        p = e.get("pricing") or {}
        ep_in = price_per_m(p.get("prompt"))
        if ep_in is None:
            continue
        label = e.get("provider_name") or ""
        if "/" in label:
            label = (e.get("name") or "").split(" | ")[0] or label
        eps.append({
            "name": label,
            "in_1m": ep_in,
            "out_1m": price_per_m(p.get("completion")),
            "ctx": e.get("context_length") or 0,
        })
    eps.sort(key=lambda e: (e["in_1m"], e["out_1m"] or 0))
    return eps


def agg_providers(eps: list[dict]) -> list[dict]:
    """One entry per serving provider: its cheapest endpoint plus the range
    and endpoint count. Multiple endpoints per provider are quantization /
    service tiers, not distinct vendors."""
    by: dict[str, dict] = {}
    for e in eps:
        b = by.setdefault(e["name"], {
            "name": e["name"], "in_1m": e["in_1m"], "out_1m": e["out_1m"],
            "ctx": e["ctx"], "n": 0, "in_max": e["in_1m"]})
        b["n"] += 1
        if e["in_1m"] < b["in_1m"]:
            b["in_1m"], b["out_1m"], b["ctx"] = e["in_1m"], e["out_1m"], e["ctx"]
        if e["in_1m"] > b["in_max"]:
            b["in_max"] = e["in_1m"]
    out = sorted(by.values(), key=lambda b: (b["in_1m"], b["out_1m"] or 0))
    for b in out:
        if b["in_max"] <= b["in_1m"]:
            del b["in_max"]  # single price: no range to show
    return out


def load_endpoints(or_id: str, m: dict, only_live: bool) -> tuple[list | None, bool]:
    """Cache-first endpoint fetch; returns (eps, was_live). None = unavailable."""
    from pathlib import Path
    cache = Path(__file__).resolve().parent / CACHE_DIR / f"{or_id.replace('/', '__')}.json"
    h = model_hash(m)
    if not only_live and cache.exists():
        try:
            c = json.loads(cache.read_text())
            age_days = (datetime.now(timezone.utc)
                        - datetime.fromisoformat(c["fetched_at"])).days
            if c.get("hash") == h and age_days < CACHE_TTL_DAYS:
                return c["endpoints"], False
        except (ValueError, KeyError, json.JSONDecodeError):
            pass  # corrupt/old cache: refetch
    try:
        eps = fetch_endpoints(or_id)
    except Exception:
        return None, True  # non-fatal: retried next run
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "hash": h, "endpoints": eps}))
    return eps, True


def price_per_m(raw) -> float | None:
    """$/token string from OpenRouter -> $/1M tokens, or None when absent/invalid."""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    if v < 0:
        return None
    return round(v * 1_000_000, 6)


def normalize_name(s: str) -> str:
    """Match key: lowercase, dots/underscores -> dashes."""
    return re.sub(r"[._]", "-", s.lower())


def strip_date_suffix(name: str) -> str:
    """'gpt-4o-2024-08-13' -> 'gpt-4o'; leaves undated names alone."""
    return re.sub(r"-\d{4}-\d{2}-\d{2}$", "", name)


def build_litellm_index(raw: dict) -> tuple[dict, dict]:
    """Index LiteLLM entries by normalized name, split dated/undated."""
    undated, dated = {}, {}
    for key, entry in raw.items():
        if not isinstance(entry, dict) or "litellm_provider" not in entry:
            continue  # format blocks etc.
        if entry.get("mode") not in ("chat", "completion", None):
            continue  # embeddings/image/audio cost rows: out of scope for v1
        n = normalize_name(key)
        (dated if re.search(r"\d{4}-\d{2}-\d{2}$", n) else undated)[n] = entry
    return undated, dated


def litellm_lookup(or_id: str, undated: dict, dated: dict) -> dict | None:
    base = or_id.split("/")[-1].split(":")[0]
    candidates = [normalize_name(base), strip_date_suffix(normalize_name(base))]
    for c in candidates:
        if c in undated:
            return undated[c]
    for c in candidates:  # dated-only fallback: newest variant
        hits = {k: v for k, v in dated.items() if k == c or k.startswith(c + "-20")}
        if hits:
            return hits[max(hits)]
    return None


def derive_row(m: dict, undated: dict, dated: dict) -> dict | None:
    pricing = m.get("pricing") or {}
    p_in = price_per_m(pricing.get("prompt"))
    p_out = price_per_m(pricing.get("completion"))
    if p_in is None or p_out is None:
        return None  # no usable pricing -> not a row (yet)
    vid, _, slug = m["id"].partition("/")
    arch = m.get("architecture") or {}
    params = set(m.get("supported_parameters") or [])
    in_mods = arch.get("input_modalities") or ["text"]
    lit = litellm_lookup(m["id"], undated, dated)
    caps = {
        "vision": "image" in in_mods,
        "audio": "audio" in in_mods,
        "tools": bool({"tools", "tool_choice"} & params),
        "reasoning": bool({"reasoning", "include_reasoning", "reasoning_effort"} & params),
        "structured": bool({"structured_outputs", "response_format"} & params),
    }
    row = {
        "id": m["id"],
        "name": m.get("name") or slug,
        "vendor": vid,
        "vendor_display": VENDOR_DISPLAY.get(vid, vid.lstrip("~").replace("-", " ").title()),
        "variant": m["id"].split(":")[-1] if ":" in m["id"] else "",
        "context": m.get("context_length") or 0,
        "in_1m": p_in,
        "out_1m": p_out,
        "cache_read_1m": price_per_m(pricing.get("input_cache_read")),
        "cache_write_1m": price_per_m(pricing.get("input_cache_write")),
        "free": p_in == 0 and p_out == 0,
        "open_weights": bool(m.get("is_open_weight")),
        "cutoff": m.get("knowledge_cutoff") or "",
        "mods_in": in_mods,
        "mods_out": arch.get("output_modalities") or ["text"],
        "caps": caps,
    }
    if lit:
        row["litellm"] = {
            "matched": True,
            "max_out": lit.get("max_output_tokens"),
            "vision": lit.get("supports_vision"),
            "pdf": lit.get("supports_pdf_input"),
            "caching": lit.get("supports_prompt_caching"),
            "tools": lit.get("supports_function_calling"),
            "reasoning": lit.get("supports_reasoning"),
            "structured": lit.get("supports_native_structured_output"),
            "deprecated": lit.get("deprecation_date"),
        }
    else:
        row["litellm"] = {"matched": False}
    return row


def validate(rows: list[dict]) -> None:
    problems = []
    if len(rows) < MIN_MODELS:
        problems.append(f"only {len(rows)} models (< floor {MIN_MODELS})")
    ids = [r["id"] for r in rows]
    dups = {i for i in ids if ids.count(i) > 1}
    if dups:
        problems.append(f"duplicate ids: {sorted(dups)[:5]}")
    vendors = {r["vendor"] for r in rows}
    for v in MAJOR_VENDORS:
        if v not in vendors:
            problems.append(f"major vendor missing: {v}")
    for r in rows:
        if not isinstance(r["context"], int) or r["context"] <= 0:
            problems.append(f"{r['id']}: bad context {r['context']!r}")
        for k in ("in_1m", "out_1m"):
            if r[k] is None or r[k] < 0:
                problems.append(f"{r['id']}: bad {k} {r[k]!r}")
    if problems:
        print("VALIDATION FAILED:", file=sys.stderr)
        for p in problems[:25]:
            print(f"  - {p}", file=sys.stderr)
        sys.exit(1)


def main() -> None:
    or_data = http_json(OR_URL)["data"]
    litellm_raw = http_json(LITELLM_URL)
    undated, dated = build_litellm_index(litellm_raw)

    rows, skipped = [], 0
    or_map = {}
    for m in or_data:
        row = derive_row(m, undated, dated)
        if row:
            rows.append(row)
            or_map[row["id"]] = m
        else:
            skipped += 1
    rows.sort(key=lambda r: r["id"])
    validate(rows)

    # endpoint-connector pass: who serves each model behind OpenRouter's
    # price. Cache-first and best-effort (cellsite price-tier pattern):
    # failures leave eps empty and are retried next run.
    only = None
    args = sys.argv[1:]
    if "--only" in args:
        only = args[args.index("--only") + 1]
    live = cached = failed = 0
    for r in rows:
        r["src"] = "openrouter"
        if only and only not in r["id"]:
            continue
        eps, was_live = load_endpoints(r["id"], or_map[r["id"]], False)
        if was_live:
            live += 1
            time.sleep(0.05)
            if eps is None:
                failed += 1
        else:
            cached += 1
        if eps:
            provs = agg_providers(eps)
            r["eps"] = provs[:EPS_SHOW]
            if len(provs) > EPS_SHOW:
                r["eps_n"] = len(provs)

    matched = sum(1 for r in rows if r["litellm"]["matched"])
    data = {
        "_meta": {
            "sources": {
                "openrouter": OR_URL,
                "litellm": LITELLM_URL,
                "litellm_entries": len(litellm_raw),
            },
            # free-variant account limits, provider-official
            # (https://openrouter.ai/docs/api-reference/limits, checked
            # 2026-12-30): 20 req/min for :free models; daily requests 50
            # below $10 lifetime credit purchases, 1000 at >= 10 credits.
            "free_limits": {
                "rpm": 20,
                "rpd_low": 50,
                "rpd_high": 1000,
                "threshold_usd": 10,
                "source": "https://openrouter.ai/docs/api-reference/limits",
                "checked": "2026-12-30",
            },
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "counts": {
                "models": len(rows),
                "skipped_no_pricing": skipped,
                "free": sum(1 for r in rows if r["free"]),
                "open_weights": sum(1 for r in rows if r["open_weights"]),
                "litellm_matched": matched,
                "vendors": len({r["vendor"] for r in rows}),
                "endpoints_live": live,
                "endpoints_cached": cached,
                "endpoints_failed": failed,
                "with_endpoints": sum(1 for r in rows if r.get("eps")),
            },
        },
        "models": rows,
    }

    out_json = json.dumps(data, indent=1, sort_keys=False)
    out_js = "// generated by fetch_models.py — do not edit\nwindow.AI_DATA = " \
             + json.dumps(data, separators=(",", ":")) + ";\n"
    new_hash = hashlib.sha256(out_js.encode()).hexdigest()

    from pathlib import Path
    site = Path(__file__).resolve().parent / "site"
    old = site / "data.js"
    status = "unchanged" if old.exists() and hashlib.sha256(
        old.read_bytes()).hexdigest() == new_hash else "changed"

    if status == "changed":
        (Path(__file__).resolve().parent / "data").mkdir(exist_ok=True)
        (Path(__file__).resolve().parent / "data" / "models.json").write_text(out_json)
        site.mkdir(exist_ok=True)
        old.write_text(out_js)

    print(f"models: {len(rows)} ({skipped} skipped, {matched} litellm-matched, "
          f"{data['_meta']['counts']['vendors']} vendors)")
    print(f"endpoints: {live} live / {cached} cached / {failed} failed, "
          f"{data['_meta']['counts']['with_endpoints']} rows listed")
    print(f"STATUS:{status}")


if __name__ == "__main__":
    main()
