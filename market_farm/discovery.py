"""Collect traceable supply-chain hypotheses, never turn an RSS hit into a buy signal."""
from datetime import timedelta
from email.utils import parsedate_to_datetime
import re
from .news import google_news_rss, _story_key

# Each edge is a testable exposure hypothesis. Symbol inclusion is not evidence of orders.
ROUTES = {
    "compute": ("データセンター OR 生成AI", r"データセンター|生成AI|AIサーバー",
                {"285A.T": "ストレージ需要 → NAND出荷", "1736.T": "空調設備 → 制御機器の受注"},
                "顧客別受注と稼働時期を確かめる。関連受注なし、単価下落なら棄却"),
    "grid": ("送電網 OR 変圧器 OR 電力不足", r"送電|変圧器|電力不足|電力網",
             {"5401.T": "送配電投資 → 電磁鋼板の需要"}, "設備発注と電磁鋼板の受注を確認。延期・在庫増なら棄却"),
    "labor": ("人手不足 OR 物流自動化", r"省人化|人手不足|物流自動化",
              {"6522.T": "省人化投資 → 読取機器導入"}, "採用案件と出荷を確認。実証実験止まりなら棄却"),
    "rates": ("日銀 利上げ", r"日銀.{0,24}(?:利上げ|金利.{0,12}引き上げ)",
              {"8316.T": "政策金利 → 貸出利回りと預金費用の差"}, "利ざやと与信費用を確認。調達費用や貸倒増で相殺なら棄却"),
}
PRESSURE = re.compile(r"不足|増設|拡大|上昇|受注|逼迫|ひっ迫|長期化|増産|値上げ|建設|新設|投資|採用|利上げ|引き上げ|増強|契約|納期")
CONTRA = re.compile(r"解消|延期|中止|縮小|撤回|見送り|減産|過剰|否定|下方修正|反落")


def scan(results, now, external=True):
    pool = [a for row in results for a in row.get("news", [])]
    status = {}
    if external:
        for code, (query, *_) in ROUTES.items():
            try:
                pool.extend(google_news_rss(f"({query}) when:3d", limit=15))
                status[code] = "OK"
            except Exception as exc:
                status[code] = type(exc).__name__
    fresh = {}
    for a in pool:
        try:
            t = parsedate_to_datetime(a["published_at"])
            if not t.tzinfo or not now-timedelta(hours=72) <= t <= now:
                continue
            title = a["title"].strip()
            if not title or not a.get("link", "").startswith(("https://", "http://")):
                continue
            fresh[_story_key(title)] = dict(title=title[:220], link=a["link"], at=t.isoformat(),
                                             publisher=a.get("source_url", ""))
        except (TypeError, ValueError, KeyError, OverflowError):
            continue
    for r in results:
        r["discovery"] = {"feeds": status, "routes": [], "unverified": True}
        for code, (_, pattern, targets, check) in ROUTES.items():
            if r["symbol"] not in targets:
                continue
            hits = [a for a in fresh.values() if re.search(pattern, a["title"])
                    and (PRESSURE.search(a["title"]) or CONTRA.search(a["title"]))]
            if not hits:
                continue
            opposing = [a for a in hits if CONTRA.search(a["title"])]
            support = [a for a in hits if a not in opposing]
            r["discovery"]["routes"].append({
                "id": code, "possible_channel": targets[r["symbol"]], "verify_or_reject": check,
                "evidence": support[:2], "counterevidence": opposing[:2],
                "already_moved_5d": r.get("momentum5"), "priced_in": "UNKNOWN",
                "test": "UP_20D" if support and not opposing else "CONFLICT_OR_REVERSAL",
                "issuer_leads": sorted({m for a in hits for m in re.findall(
                    r"(?:<|＜|【|\(|（)([1-9][0-9]{2}[0-9A-Z])(?:>|＞|】|\)|）)", a["title"])})[:6],
            })
