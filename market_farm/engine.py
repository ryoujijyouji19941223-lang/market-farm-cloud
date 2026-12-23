from __future__ import annotations
from datetime import datetime
from zoneinfo import ZoneInfo
import json
from pathlib import Path
from .data_source import fetch_history
from .sensors import price_sensor, market_regime, regime_adjustment, risk_adjust, probability
from .news import fetch_asset_news
from .state import load_state, save_state
from .decision import forecast_qualification
from .news_quality import news_quality


def load_config(path="config.json"):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _load_challengers(path="data/backtest.json"):
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for symbol, row in data.get("assets", {}).items():
        research = row.get("research", {})
        candidate = research.get("candidate", {})
        if research.get("status") != "promising":
            continue
        out[symbol] = {
            "price_coef": candidate.get("price_coef"),
            "macro_coef": candidate.get("macro_coef"),
            "edge": candidate.get("edge"),
            "heldout_accuracy": candidate.get("untouched", {}).get("accuracy"),
            "heldout_signals": candidate.get("untouched", {}).get("signals"),
        }
    return out


def _challenger_signal(symbol, p, macro, challengers):
    ch = challengers.get(symbol)
    if not ch:
        return None
    raw = ch["price_coef"] * p["price_score"] + ch["macro_coef"] * macro
    raw = risk_adjust(raw, p["volatility"])
    prob = probability(raw)
    edge = ch["edge"]
    direction = "UP" if prob >= 0.5 + edge else ("DOWN" if prob <= 0.5 - edge else "FLAT")
    return {
        "probability_up": prob,
        "direction": direction,
        **ch,
    }


def analyze(cfg, *, persist=False):
    from .forward import apply, closed
    enabled = cfg.get("learning_enabled", False)
    cutoff = datetime.now(ZoneInfo(cfg["timezone"]))
    frames, market_frames = {}, {}

    def get_price(sym, bucket, key):
        if not enabled:
            return price_sensor(fetch_history(sym))
        df = closed(fetch_history(sym, "2y"), sym, cutoff)
        if len(df) < 21 or df.index.has_duplicates:
            raise ValueError("insufficient confirmed daily bars")
        sensor = price_sensor(df)
        bucket[key] = df
        return sensor

    challengers = _load_challengers()
    proxies = {}
    for key, sym in cfg["market_proxies"].items():
        try:
            proxies[key] = get_price(sym, market_frames, key)
        except Exception:
            proxies[key] = {}
    regime = market_regime(proxies)

    results = []
    for asset in cfg["assets"]:
        try:
            p = get_price(asset["symbol"], frames, asset["symbol"])
            try:
                news, nscore = fetch_asset_news(asset)
                quality = news_quality(article_count=len(news))
            except Exception as exc:
                news, nscore = [], None
                quality = news_quality(error=str(exc))
            macro = regime_adjustment(asset["symbol"], asset["kind"], regime)
            # Retain the raw research meter, but never publish a full-model
            # forecast when a required input failed to load.
            numeric_news = nscore if nscore is not None else 0.0
            combined = 0.68*p["price_score"] + 0.17*numeric_news + 0.15*macro
            combined = risk_adjust(combined, p["volatility"])
            prob = probability(combined)
            qualification = forecast_qualification(prob, p["price_score"], numeric_news, macro)
            if not quality["usable"]:
                qualification.update(decision="ABSTAIN", reason="news_unavailable")
            # Internal research action follows forecast qualification. A weak
            # signal must never masquerade as a trading instruction.
            if qualification["decision"] == "ABSTAIN":
                action = "NO_FORECAST"
            else:
                action = qualification["direction"]
            challenger = _challenger_signal(asset["symbol"], p, macro, challengers)
            results.append({**asset, **p, "news_score": nscore, "news_status": quality["status"],
                            "news_error": quality["error"], "news_input_quality": quality,
                            "macro_score": macro, "score": combined,
                            "probability_up": prob, "action": action, "forecast_qualification": qualification, "news": news[:5],
                            "challenger": challenger})
        except Exception as e:
            results.append({**asset, "error": str(e), "probability_up": 0.5, "action":"NO_DATA"})
    if enabled:
        apply(cfg, results, frames, market_frames, persist=persist)
    return regime, results


def _settle_prediction_bucket(state, results, prediction_key, score_key):
    current = {
        r["symbol"]: {"price": r.get("price"), "market_date": r.get("market_date")}
        for r in results if r.get("price") is not None
    }
    for day, preds in list(state.get(prediction_key, {}).items()):
        for pred in preds:
            if pred.get("settled") or pred.get("decision") == "ABSTAIN" or pred["symbol"] not in current:
                continue
            ref = pred.get("reference_price")
            now_info = current[pred["symbol"]]
            now = now_info["price"]
            ref_market_date = pred.get("reference_market_date")
            now_market_date = now_info.get("market_date")
            # Do not score a holiday/weekend refresh as a new market outcome.
            if ref_market_date and now_market_date and now_market_date <= ref_market_date:
                continue
            if not ref:
                continue
            change = now/ref - 1
            actual = "UP" if change > 0.002 else ("DOWN" if change < -0.002 else "FLAT")
            pred["actual_direction"] = actual
            pred["actual_price"] = now
            pred["correct"] = actual == pred["direction"]
            pred["settled"] = True
            s = state[score_key].setdefault(pred["symbol"], {"correct":0, "total":0})
            s["total"] += 1
            s["correct"] += int(pred["correct"])


def settle_previous(state, results):
    _settle_prediction_bucket(state, results, "predictions", "scores")
    _settle_prediction_bucket(state, results, "challenger_predictions", "challenger_scores")


def save_run(session, cfg, regime, results, state_path="data/state.json"):
    state = load_state(state_path)
    settle_previous(state, results)
    tz = ZoneInfo(cfg["timezone"])
    now = datetime.now(tz)
    run = {"timestamp": now.isoformat(), "session": session, "regime": regime,
           "results": [{k:v for k,v in r.items() if k not in ("news", "discovery", "frozen_discovery", "learning")} for r in results]}
    for summary, result in zip(run["results"], results):
        if result.get("learning"):
            info = result["learning"]
            summary["learning_record"] = info["record"]
            summary["horizon_actions"] = {h: m["direction"] for h, m in info["forecasts"].items()}
    state["runs"].append(run)
    state["runs"] = state["runs"][-120:]
    if session == "morning":
        key = now.date().isoformat()
        if key in state["predictions"]:
            save_state(state, state_path)
            return state
        state["predictions"][key] = []
        state["challenger_predictions"][key] = []
        for r in results:
            if r.get("price") is None:
                continue
            if r.get("learning") and any(
                x["symbol"] == r["symbol"] and x["reference_market_date"] == r["market_date"]
                and x.get("version") == cfg["model_version"]
                for bucket in state["predictions"].values() for x in bucket
            ):
                continue
            p = r["probability_up"]
            direction = "UP" if p >= .55 else ("DOWN" if p <= .45 else "FLAT")
            if r.get("learning"):
                direction = r["forecast_qualification"]["direction"]
            decision = (r.get("forecast_qualification") or {}).get("decision", "FORECAST")
            state["predictions"][key].append({"symbol": r["symbol"], "name":r["name"], "direction":direction,
                                               "decision": decision, "version":cfg.get("model_version"),
                                               "probability_up":p, "reference_price":r["price"],
                                               "reference_market_date": r.get("market_date"),
                                               "settled":False})
            ch = r.get("challenger")
            if ch:
                state["challenger_predictions"][key].append({
                    "symbol": r["symbol"], "name": r["name"],
                    "direction": ch["direction"],
                    "probability_up": ch["probability_up"],
                    "reference_price": r["price"],
                    "reference_market_date": r.get("market_date"),
                    "settled": False
                })
    save_state(state, state_path)
    return state
