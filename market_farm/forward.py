"""One immutable decision per symbol/reference session. Only append settled outcomes."""
from __future__ import annotations
import json
import math
from collections import Counter
from datetime import datetime, timedelta, time
from pathlib import Path
from zoneinfo import ZoneInfo

from .discovery import scan
from .learning import (VERSION, HORIZONS, PROXIES, Case, archive, bridge,
                       decide, sign, stamp)
from .point_in_time import daily_available_at

ROOT = Path("data/cards/v2")
JST = ZoneInfo("Asia/Tokyo")


def closed(df, symbol, now):
    return df.loc[[daily_available_at(t, symbol) <= now for t in df.index]].sort_index()


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2)+"\n", encoding="utf8")
    tmp.replace(path)


def deadline(date, sym):
    # Keep a margin before the target close. Unknown overseas close times use
    # an earlier cutoff than the next-noon feature availability buffer.
    day = datetime.fromisoformat(date).date()
    if sym.endswith(".T"):
        return datetime.combine(day, time(15), JST)
    return datetime.combine(day+timedelta(days=1), time(0), JST)


def settle(card, bars, now):
    sym, day = card["symbol"], card["anchor"]
    created = stamp(card["frozen_at"])
    dates = [i.date().isoformat() for i in bars.index]
    if day not in dates or len(set(dates)) != len(dates):
        return False
    start = dates.index(day)
    basis = float(bars.Close.iloc[start])
    if not math.isfinite(basis) or basis <= 0:
        return False
    changed = False
    for h, (step, band) in HORIZONS.items():
        j = start + step
        if h in card["outcomes"] or j >= len(dates):
            continue
        target = dates[j]
        if daily_available_at(target, sym) > now:
            continue
        if created >= deadline(target, sym):
            card["outcomes"][h] = {"status": "LATE", "target": target}
        else:
            # Rebase both closes together to avoid false jumps on splits.
            price = float(bars.Close.iloc[j])
            if not math.isfinite(price) or price <= 0:
                continue
            change = price / basis - 1
            actual = sign(change, band)
            prediction = card["forecasts"][h]
            card["outcomes"][h] = {
                "status": "SETTLED", "target": target, "observed_at": now.isoformat(),
                "basis_adjusted": basis, "target_adjusted": price, "change": change, "actual": actual,
                "correct": None if prediction["direction"] is None else prediction["direction"] == actual,
                "shadow_correct": None if not prediction["candidate"] else prediction["candidate"] == actual,
            }
        changed = True
    return changed


def prior_cases(symbol, bars, cases, now, persist):
    history = []
    for path in sorted((ROOT / symbol).glob("*.json")):
        card = json.loads(path.read_text(encoding="utf8"))
        created = stamp(card["frozen_at"])
        if card["version"] != VERSION or created >= now:
            continue
        if persist and len(card["outcomes"]) < 3 and settle(card, bars, now):
            save(path, card)
        for h, outcome in card["outcomes"].items():
            if outcome["status"] != "SETTLED":
                continue
            known = stamp(outcome["observed_at"])
            if not created < known <= now or not card["market_inputs_valid"]:
                continue
            forecast = card["forecasts"][h]
            cases[symbol, h].append(Case(card["anchor"], created, known,
                tuple(forecast["context"]), outcome["actual"], "forward",
                card["v1"]["direction"] if card["v1"]["decision"] == "FORECAST" else None,
                forecast["candidate"], forecast["direction"]))
            if h == "one_month":
                history.append(card)
    return history


def review_channels(routes, history):
    # One observation per non-overlapping 20-session window, grouped by whether
    # price had already run up. No change to a numerical forecast from a single headline.
    for route in routes:
        counts, control = Counter(), Counter()
        last = ""
        for c in history:
            if c["anchor"] < last or c["run_up"] != route["run_up"]:
                continue
            y = c["outcomes"]["one_month"]
            rr = c["discovery"]
            matched = next((x for x in rr["routes"] if x["id"] == route["id"]), None)
            if rr["feeds"].get(route["id"]) != "OK":
                continue
            if matched and matched["test"] == "UP_20D":
                counts[y["actual"]] += 1
            elif not matched:
                control[y["actual"]] += 1
            else:
                continue
            last = y["target"]
        n, m = sum(counts.values()), sum(control.values())
        status = "COLLECT"
        if n >= 10 and m >= 10:
            status = "INVESTIGATE" if counts["UP"]/n > control["UP"]/m else "DEPRIORITIZE"
        route["history"] = {"event": dict(counts), "without": dict(control), "priority": status}


def apply(cfg, results, frames, market_frames, persist=False, external=True, clock=None):
    from .backtest import feature_frame
    scan(results, datetime.now(JST) if clock is None else clock, external)
    now = clock or datetime.now(JST)
    cases, _ = archive(now)
    markets = {k: (cfg["market_proxies"][k], feature_frame(df)) for k, df in market_frames.items()}
    dates = {k: df.index[-1].date().isoformat() for k, df in market_frames.items()}
    for r in results:
        sym = r["symbol"]
        if r.get("price") is None:
            r["forecast_qualification"] = {"decision": "ABSTAIN", "reason": "no_data"}
            continue
        bars = frames[sym]
        day = r["market_date"]
        path = ROOT / sym / (day + ".json")
        history = prior_cases(sym, bars, cases, now, persist)
        # Mark labels observed during this run before making a new decision.
        cutoff = clock or datetime.now(JST)
        if path.exists():
            card = json.loads(path.read_text(encoding="utf8"))
            if stamp(card["frozen_at"]) > cutoff:
                raise ValueError("cannot read a future forecast")
        else:
            problems = []
            if set(markets) != PROXIES:
                problems.append("missing_proxy")
            else:
                for h, values in bridge(r, bars, markets, now).items():
                    cases[sym, h].extend(values)
            if any(now-daily_available_at(d, cfg["market_proxies"][k]) > timedelta(days=6)
                   for k, d in dates.items()) or now-daily_available_at(day, sym) > timedelta(days=6):
                problems.append("stale_market")
            valid = not problems
            if r["news_status"] not in ("OK", "EMPTY"):
                problems.append("news_unavailable")
            run_up = bool(r["momentum5"] >= .05)
            for route in r["discovery"]["routes"]:
                route["run_up"] = run_up
            review_channels(r["discovery"]["routes"], history)
            forecasts = decide(r, cases, cutoff, problems)
            if not valid:
                for f in forecasts.values():
                    f["candidate"] = None
            card = dict(version=VERSION, symbol=sym, anchor=day, frozen_at=(clock or datetime.now(JST)).isoformat(),
                        reference_price=r["price"], proxy_dates=dates, market_inputs_valid=valid,
                        training_cutoff=cutoff.isoformat(), news_score=r["news_score"],
                        run_up=run_up, price_score=r["price_score"], macro_score=r["macro_score"],
                        news_status=r["news_status"], discovery=r["discovery"],
                        v1=dict(**r["forecast_qualification"], meter=r["probability_up"]),
                        forecasts=forecasts, outcomes={})
            if persist:
                save(path, card)
        frozen = path.exists()
        r["learning"] = {k: card[k] for k in ("version", "anchor", "frozen_at", "v1", "forecasts", "proxy_dates")}
        r["learning"]["record"] = str(path) if frozen else None
        r["learning"]["status"] = "FROZEN" if frozen else "PREVIEW"
        r["frozen_discovery"] = card["discovery"]
        r["learning"]["frozen_inputs"] = {k: card[k] for k in (
            "price_score", "macro_score", "news_status", "news_score", "reference_price")}
        for route in r["discovery"]["routes"]:
            route["run_up"] = bool(r["momentum5"] >= .05)
        review_channels(r["discovery"]["routes"], history)
        f = card["forecasts"]["next_day"]
        direction = f["direction"] if frozen else None
        r["action"] = direction or "NO_FORECAST"
        r["forecast_qualification"] = {
            "direction": direction, "decision": "FORECAST" if direction else "ABSTAIN",
            "reason": None if direction else (",".join(f["blocks"]) if frozen else "preview_only"),
            "policy": VERSION, "evidence_n": f["analog_n"],
        }
    if persist:
        save(ROOT / "latest.json", overview(results, now))


def overview(results, at):
    counts = {}
    for h in HORIZONS:
        counts[h] = Counter()
    latest = {}
    for path in sorted(ROOT.glob("*/*.json")):
        d = json.loads(path.read_text(encoding="utf8"))
        if d["version"] != VERSION:
            continue
        for h, f in d["forecasts"].items():
            y = d["outcomes"].get(h)
            c = counts[h]
            c["registered"] += 1
            if not y or y["status"] != "SETTLED":
                c["late" if y else "pending"] += 1
                continue
            c["settled"] += 1
            c["issued" if f["direction"] else "abstained"] += 1
            if y["correct"] is not None:
                c["hits"] += int(y["correct"])
                c["constant_" + y["actual"]] += 1
            if y["shadow_correct"] is not None:
                c["trial_n"] += 1
                c["trial_hits"] += int(y["shadow_correct"])
                c["trial_constant_" + y["actual"]] += 1
                if d["v1"]["decision"] == "FORECAST":
                    c["paired_n"] += 1
                    c["paired_v1_hits"] += int(y["actual"] == d["v1"]["direction"])
                    c["paired_trial_hits"] += int(y["shadow_correct"])
    for r in results:
        info = r.get("learning") or {}
        latest[r["symbol"]] = {"path": info.get("record"), "error": r.get("error"),
                              "reference": info.get("anchor"), "by_horizon": {
            h: {"trial": f["candidate"], "issued": f["direction"], "blocks": f["blocks"],
                "analogs": f["analog_n"], "paired_tests": f["walk_forward"]["n"],
                "lead_hits": f["walk_forward"]["lead_hits"], "sources": f["sources"]}
            for h, f in info.get("forecasts", {}).items()}}
    return {"version": VERSION, "run_started": at.isoformat(), "forward_by_horizon": counts,
            "records": latest, "note": "Missing counters are zero. Trials include abstentions with a candidate. No trades."}
