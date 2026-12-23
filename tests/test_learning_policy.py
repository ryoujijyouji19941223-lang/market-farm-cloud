import json
from datetime import datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import numpy as np
import pandas as pd

from market_farm import discovery, engine, forward, learning, ledger, morning_brief
from market_farm.dashboard import render
from market_farm.newspaper import render_newspaper

NOW = datetime(2026, 12, 23, 20, tzinfo=forward.JST)


def cases(invert=False):
    seq = []
    for i in range(320):
        at = NOW - timedelta(days=330-i)
        key = ("UP" if i % 2 else "DOWN", "UP")
        actual = "DOWN" if (i % 2) != invert else "UP"
        seq.append(learning.Case(at.date().isoformat(), at, at+timedelta(hours=18),
                                 key, actual, "replay"))
    return seq


def test_learning_changes_current_decision_and_blocks_when_no_edge():
    row = {"symbol":"X", "price_score": .2, "macro_score": .1}
    def predict(rows, issues=None):
        return learning.decide(row, {("X", "next_day"): rows}, NOW, issues or [])["next_day"]
    win = predict(cases())
    assert win["direction"] == "DOWN"
    assert win["walk_forward"]["hits"]["trial"] == win["walk_forward"]["n"]
    assert predict(cases(True))["decision"] == "ABSTAIN"  # ties simple momentum
    assert predict(cases(), ["missing_proxy"])["direction"] is None
    assert predict(cases()[:8])["candidate"] is None


def test_excludes_duplicates_future_outcomes_and_overlapping_tests():
    base = cases()
    key = base[0].key
    a = learning.assess(base, key, NOW)
    b = learning.assess(base * 2 + [learning.Case("extra", NOW-timedelta(days=2), NOW, key, "UP", "forward")], key, NOW)
    assert a == b
    longer = [learning.Case(c.anchor, c.at, c.at+timedelta(days=20), key, c.actual, c.source) for c in base]
    assert learning.assess(longer, key, NOW)["walk_forward"]["n"] <= 11


def test_frozen_misses_can_stop_model():
    seq = cases()
    for i, c in enumerate(seq[-20:], len(seq)-20):
        seq[i] = learning.Case(c.anchor, c.at, c.known, c.key, c.actual, "forward", trial=c.key[0])
    result = learning.assess(seq, seq[0].key, NOW)
    assert "forward_brake" in result["blocks"]
    assert result["forward"]["shadow_hits"] == 0


def test_replay_excludes_unknown_timestamps_and_no_news_as_feature(tmp_path):
    t = NOW-timedelta(days=10)
    x = dict(price_data_through=t.date().isoformat(), information_cutoff_jst=t.isoformat(),
             price_available_at=t.isoformat(), macro_status="OK", news_status="ERROR",
             replay_version="replay-v2-news-availability", price_score=.8, macro_score=-.2,
             proxy_available_at={k:t.isoformat() for k in learning.PROXIES},
             horizons={"next_day":dict(target_date="2026-12-14", direction="UP", change=.1,
                                       available_at=(t+timedelta(days=1)).isoformat())})
    path = tmp_path / "2026-12.json"
    def read():
        path.write_text(json.dumps(dict(replay_version=x["replay_version"],
                                         assets={"X.T":{"snapshots":[x]}})))
        return learning.archive(NOW, tmp_path)[0]["X.T", "next_day"]
    assert len(read()) == 1 and read()[0].old is None
    x["proxy_available_at"]["oil"] = NOW.isoformat()
    assert not read()
    x["proxy_available_at"]["oil"] = t.isoformat()
    x["horizons"]["next_day"]["available_at"] = NOW.isoformat()
    assert not read()


def test_daily_cutoff_first_session_and_late_prediction():
    frame = pd.DataFrame({"Close":[100., 110., 85.]},
                         index=pd.to_datetime(["2026-12-18","2026-12-21","2026-12-22"]))
    def make(t):
        return dict(anchor="2026-12-18", symbol="A.T", frozen_at=t.isoformat(), outcomes={},
                    forecasts={h:dict(direction=None, candidate="UP") for h in learning.HORIZONS})
    before = NOW.replace(day=21,hour=12)
    assert len(forward.closed(frame, "A.T", before)) == 1
    card = make(before)
    assert not forward.settle(card, frame, before)
    assert forward.settle(card, frame, NOW)
    assert card["outcomes"]["next_day"]["target"] == "2026-12-21"
    assert card["outcomes"]["next_day"]["correct"] is None
    assert card["outcomes"]["two_days"]["shadow_correct"] is False
    assert not forward.settle(card, frame, NOW)
    late = make(before.replace(hour=16))
    forward.settle(late, frame, NOW)
    assert late["outcomes"]["next_day"]["status"] == "LATE"


def test_discovery_keeps_counterevidence_and_drops_stale_headlines():
    def article(title, age):
        return {"title":title, "published_at":format_datetime(NOW-timedelta(hours=age)), "link":"https://example.org"}
    r = {"symbol":"1736.T", "news":[article("データセンター新設【1234】",1), article("データセンター中止",1),
                                     article("データセンター増設",100), article("データセンター増強",-1)]}
    discovery.scan([r], NOW, external=False)
    x = r["discovery"]["routes"][0]
    assert x["issuer_leads"] == ["1234"]
    assert len(x["evidence"]) == len(x["counterevidence"]) == 1
    assert x["test"] == "CONFLICT_OR_REVERSAL"


def test_full_flow_freezes_before_reusing_and_preserves_cash(tmp_path, monkeypatch):
    cfg = engine.load_config()
    cfg["assets"] = [cfg["assets"][4]]
    monkeypatch.chdir(tmp_path)
    today = datetime.now(forward.JST)
    index = pd.bdate_range(end=today.date(), periods=360)
    df = pd.DataFrame({"Close": 100+np.sin(np.arange(360)/5)*8}, index=index)
    monkeypatch.setattr(engine, "fetch_history", lambda *args:df)
    monkeypatch.setattr(engine, "fetch_asset_news", lambda asset:([],0.))
    monkeypatch.setattr(discovery, "google_news_rss", lambda *args, **kwargs:[])
    regime, preview = engine.analyze(cfg)
    assert preview[0]["action"] == "NO_FORECAST" and not forward.ROOT.exists()
    regime, results = engine.analyze(cfg, persist=True)
    row = results[0]
    path = Path(row["learning"]["record"])
    original = path.read_bytes()
    assert row["learning"]["forecasts"]["next_day"]["train_n"] > 200
    df.iloc[-6, 0] = 500.
    engine.analyze(cfg, persist=True)
    assert path.read_bytes() == original
    state = engine.save_run("morning",cfg,regime,results)
    ledger.create_live_cards(cfg,regime,results)
    assert json.loads(Path("data/cards_index.json").read_text())["cards_total"] == 1
    brief = morning_brief.build_morning_brief(cfg,regime,results,state=state)
    assert len(brief["ai_review"]["decisions"]) == 3
    assert state["paper"]["history"] == []
    render(cfg,regime,results,state)
    render_newspaper(cfg,regime,results)
    render(cfg,regime,state["runs"][-1]["results"],state)


def test_concurrent_newspaper_preview_cannot_replace_handoff(tmp_path, monkeypatch):
    from market_farm import newspaper
    cfg = engine.load_config()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(engine, "load_config", lambda:cfg)
    monkeypatch.setattr(engine, "analyze", lambda cfg:({}, [{"learning":{"status":"PREVIEW"}}]))
    monkeypatch.setattr(newspaper, "render_newspaper", lambda *args:None)
    previous = Path("data/morning_brief.json")
    previous.parent.mkdir()
    previous.write_text("confirmed")
    newspaper.main()
    assert previous.read_text() == "confirmed"
