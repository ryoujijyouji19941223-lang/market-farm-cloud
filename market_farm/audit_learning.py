"""Reproduce the launch diagnostic without network access or changes to trading state."""
import argparse
from pathlib import Path
from .learning import VERSION, HORIZONS, archive, assess, audit_legacy, stamp
from .forward import save


def run(cutoff):
    rows, quality = archive(cutoff)
    output = {"version": VERSION, "cutoff": cutoff.isoformat(), "archive": quality,
              "legacy_cards": audit_legacy(cutoff),
              "scope": "Offline walk-forward. Same-symbol adjusted replay only. No current calls, live results or P&L.",
              "by_symbol": {}}
    for sym in sorted({s for s, h in rows}):
        out = output["by_symbol"][sym] = {}
        for h in HORIZONS:
            cases = rows[sym, h]
            if not cases:
                continue
            info = assess(cases, cases[-1].key, cutoff)
            out[h] = {"first": min(c.anchor for c in cases), "last": max(c.anchor for c in cases),
                      **{k: info[k] for k in ("train_n", "walk_forward", "half_leads_vs_majority")},
                      "validation_blocks": [x for x in info["blocks"] if x != "insufficient_analogs"]}
    return output


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--at", required=True)
    ap.add_argument("--output", required=True, type=Path)
    args = ap.parse_args()
    save(args.output, run(stamp(args.at)))
