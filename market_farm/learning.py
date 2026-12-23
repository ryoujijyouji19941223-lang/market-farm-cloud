"""Time-ordered, auditable prediction experiments. Never learn from unconfirmed outcomes."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
import json
import math
from pathlib import Path

from .point_in_time import daily_available_at

VERSION = "farm-2.0"
HORIZONS = {"next_day": (1, .002), "two_days": (2, .003), "one_month": (20, .010)}
LABELS = ("UP", "DOWN", "FLAT")
PROXIES = {"oil", "sp500", "vix", "nikkei", "us10y", "dxy"}


def stamp(value):
    t = datetime.fromisoformat(value)
    if not t.tzinfo:
        raise ValueError("unknown timezone")
    return t


def sign(x, band=.04):
    return "UP" if x > band else ("DOWN" if x < -band else "FLAT")


def context(price, macro):
    if not all(math.isfinite(float(v)) for v in (price, macro)):
        raise ValueError("missing feature")
    return (sign(price), sign(macro))


@dataclass(frozen=True)
class Case:
    anchor: str
    at: datetime
    known: datetime
    key: tuple
    actual: str
    source: str
    old: str | None = None
    trial: str | None = None
    issued: str | None = None


def archive(now, root=Path("data/replay")):
    rows = defaultdict(list)
    counts = Counter()
    for path in sorted(root.glob("????-??.json")):
        data = json.loads(path.read_text(encoding="utf8"))
        if data.get("replay_version") != "replay-v2-news-availability":
            counts["legacy_months_held_out"] += 1
            continue
        for sym, asset in data["assets"].items():
            for s in asset.get("snapshots", []):
                try:
                    at = stamp(s["information_cutoff_jst"])
                    anchor = s["price_data_through"]
                    proxies = s["proxy_available_at"]
                    if (s.get("replay_version") != data["replay_version"] or
                            s["macro_status"] != "OK" or set(proxies) != PROXIES or
                            not daily_available_at(anchor, sym) <= stamp(s["price_available_at"]) <= at < now
                            or any(stamp(v) > at for v in proxies.values())):
                        raise ValueError("unverified inputs")
                    key = context(s["price_score"], s["macro_score"])
                    # Missing headlines never enter the price/market model or its benchmark.
                    old = (s.get("prediction_direction") if s.get("news_status") in ("OK", "EMPTY")
                           and s.get("forecast_qualification", {}).get("decision") == "FORECAST" else None)
                except (TypeError, ValueError, KeyError):
                    counts["invalid_inputs"] += 1
                    continue
                for h, (_, band) in HORIZONS.items():
                    try:
                        y = s["horizons"][h]
                        known = stamp(y["available_at"])
                        if (not at < known < now or y["target_date"] <= anchor
                                or known < daily_available_at(y["target_date"], sym)
                                or not math.isfinite(y["change"]) or sign(y["change"], band) != y["direction"]):
                            raise ValueError("invalid outcome")
                        rows[sym, h].append(Case(anchor, at, known, key, y["direction"], "replay", old))
                        counts["market_only_labels"] += 1
                        if s.get("news_status") not in ("OK", "EMPTY"):
                            counts["labels_without_complete_news"] += 1
                    except (TypeError, ValueError, KeyError):
                        counts["invalid_or_pending"] += 1
    return rows, dict(counts)


def majority(counts):
    return max(LABELS, key=lambda d: counts[d])


def estimate(group, total):
    # Shrink sparse buckets towards the expanding same-symbol base rate.
    n = sum(total.values())
    return majority({d: group[d] + 16 * (total[d]+1)/(n+3) for d in LABELS})


def comparisons(rows):
    n = len(rows)
    wins = {k: sum(r[k] == r["actual"] for r in rows)
            for k in ("trial", "majority", "momentum")}
    wins.update({d: sum(r["actual"] == d for r in rows) for d in LABELS})
    paired = [r for r in rows if r.get("old") in LABELS]
    return {"n": n, "hits": wins,
            "lead_hits": wins["trial"] - max(v for k, v in wins.items() if k != "trial"),
            "paired_old": {"n": len(paired), **{k: sum(r[k] == r["actual"] for r in paired)
                                                for k in ("trial", "old")}}}


def assess(cases, key, now):
    # Prefer fixed forward observations over overlapping reconstructed labels.
    unique = {}
    for c in sorted(cases, key=lambda c: (c.source != "forward", c.source != "replay", c.at)):
        if c.at < c.known < now and c.actual in LABELS:
            unique.setdefault(c.anchor, c)
    series = sorted(unique.values(), key=lambda c: c.at)
    ordered = sorted(series, key=lambda c: c.known)
    groups, total = defaultdict(Counter), Counter()
    i, tests, next_at = 0, [], None
    for c in series:
        while i < len(ordered) and ordered[i].known < c.at:
            prior = ordered[i]
            total[prior.actual] += 1
            groups[prior.key][prior.actual] += 1
            i += 1
        if i < 100 or sum(groups[c.key].values()) < 12 or (next_at and c.at < next_at):
            continue
        tests.append(dict(anchor=c.anchor, trial=estimate(groups[c.key], total),
                          majority=majority(total), momentum=c.key[0], actual=c.actual, old=c.old))
        next_at = c.known  # no overlapping evaluation windows
    while i < len(ordered):
        c = ordered[i]
        total[c.actual] += 1
        groups[c.key][c.actual] += 1
        i += 1
    n = sum(groups[key].values())
    trial = estimate(groups[key], total) if n >= 12 and i >= 100 else None
    metrics = comparisons(tests)
    halves = [comparisons(part) for part in (tests[:len(tests)//2], tests[len(tests)//2:])]
    live = [c for c in series if c.source == "forward"]
    scored = [c for c in live if c.issued in LABELS]
    pilot = [c for c in live if c.trial in LABELS]
    recent = pilot[-40:]
    faults = []
    if not trial:
        faults.append("insufficient_analogs")
    if len(tests) < 60:
        faults.append("short_validation")
    if metrics["lead_hits"] < max(1, math.ceil(.02 * len(tests))):
        faults.append("no_baseline_edge")
    if any(x["hits"]["trial"] <= x["hits"]["majority"] for x in halves):
        faults.append("unstable_halves")
    old = metrics["paired_old"]
    if old["n"] >= 30 and old["trial"] <= old["old"]:
        faults.append("no_gain_vs_old")
    if len(recent) >= 20 and sum(c.trial == c.actual for c in recent) <= max(Counter(c.actual for c in recent).values()):
        faults.append("forward_brake")
    hits = lambda rows, field: sum(getattr(c, field) == c.actual for c in rows)
    examples = [c for c in series if c.key == key]
    return {
        "candidate": trial, "blocks": faults, "train_n": i,
        "sources": dict(Counter(c.source for c in series)),
        "last_known": ordered[-1].known.isoformat() if ordered else None,
        "context": list(key), "analog_n": n, "analog_counts": dict(groups[key]),
        "last_cases": [[c.anchor, c.actual, c.source] for c in examples[-3:]],
        "walk_forward": metrics,
        "half_leads_vs_majority": [x["hits"]["trial"]-x["hits"]["majority"] for x in halves],
        "forward": {"settled": len(live), "issued": len(scored), "hits": hits(scored, "issued"),
                    "shadow_n": len(pilot), "shadow_hits": hits(pilot, "trial"),
                    "actual_on_issued": dict(Counter(c.actual for c in scored)),
                    "last_miss": next(([c.anchor, c.trial, c.actual] for c in reversed(pilot)
                                       if c.trial != c.actual), None)}
    }


def bridge(asset, bars, markets, now):
    """Fill recent gaps from adjusted bars without reusing legacy news/macro snapshots."""
    import pandas as pd
    from .backtest import feature_frame, macro_score, clip
    from .point_in_time import align_daily_proxy
    sym = asset["symbol"]
    df = feature_frame(bars)
    times = [daily_available_at(t, sym) for t in df.index]
    for name, (ticker, frame) in markets.items():
        df[name], _ = align_daily_proxy(frame, ticker, times, df.index)
    df["risk_off"] = clip(4*df.vix - 2*df.sp500)
    df["oil_pressure"] = clip(5*df.oil)
    df["usd_rate_pressure"] = clip(4*df.us10y + 3*df.dxy)
    df["macro"] = macro_score(asset, df)
    labels = defaultdict(list)
    mask = df[list(PROXIES) + ["price_score", "macro"]].notna().all(axis=1)
    dates = [pd.Timestamp(t).date().isoformat() for t in df.index]
    prices = df.close.to_list()
    for i, (px, macro) in enumerate(zip(df.price_score, df.macro)):
        if not mask.iloc[i] or not prices[i] > 0:
            continue
        for h, (steps, band) in HORIZONS.items():
            j = i + steps
            if j >= len(times) or times[j] >= now or not math.isfinite(prices[j]):
                continue
            labels[h].append(Case(dates[i], times[i], times[j], context(px, macro),
                                  sign(prices[j]/prices[i]-1, band), "rebuilt"))
    return labels


def audit_legacy(now, root=Path("data/cards")):
    """Legacy cards are controls only. Their proxy publication times were not saved."""
    audit = Counter()
    controls = defaultdict(Counter)
    seen = set()
    for path in sorted(root.glob("????-??-??/*.json")):
        row = json.loads(path.read_text(encoding="utf8"))
        y = row.get("outcome")
        if not y or row.get("model_version") == VERSION:
            continue
        try:
            symbol, anchor = row["symbol"], row["market_data_through"]
            at, known = stamp(row["created_at_jst"]), stamp(y["settled_at_jst"])
            if known >= now:
                continue
            audit["settled"] += 1
            if not (daily_available_at(anchor, symbol) <= at < daily_available_at(y["market_date"], symbol) <= known):
                audit["timing_excluded"] += 1
                continue
            if (symbol, anchor) in seen:
                audit["duplicate"] += 1
                continue
            seen.add((symbol, anchor))
            audit["timing_passed"] += 1
            if y.get("scored_forecast") and row.get("model_version") != VERSION:
                controls[symbol]["n"] += 1
                controls[symbol]["hits"] += int(y["correct"])
        except (KeyError, TypeError, ValueError):
            audit["malformed"] += 1
    return {"counts": dict(audit), "control_only": dict(controls)}


def decide(row, cases, now, blockers):
    key = context(row["price_score"], row["macro_score"])
    out = {}
    for h in HORIZONS:
        m = assess(cases.get((row["symbol"], h), []), key, now)
        m["blocks"].extend(blockers)
        m["decision"] = "ABSTAIN" if m["blocks"] else "FORECAST"
        m["direction"] = None if m["blocks"] else m["candidate"]
        out[h] = m
    return out
