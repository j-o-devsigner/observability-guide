"""Validate every deployed alert with Dynatrace's own analyzer before it reaches the tenant.

Why: a detector whose query Dynatrace rejects stays `enabled: true` in settings, fails a few times, and is then silently
no longer executed. Found in the 2026-11-30 game day: 10 of 21 alerts were dead ("Query re-writes timeframe" for
`from:`, "Query does not return 1-minute interval").

    python3 -I check_alerts.py            # needs DT_ENVIRONMENT and DT_MONACO_TOKEN (scope davis:analyzers:execute)

Static rules (offline):  no from:/to: in the query · interval:1m · dealertingSamples <= slidingWindow ·
                         every {dims:x} used in the event template survives the query's final `fields`
Live rule (tenant):      the analyzer executes the query with the alert's settings: status must be COMPLETED, no errors.
Also prints whether the alert would be firing right now ("Simulated alert" annotation).
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from check import render  # noqa: E402

ANALYZER = "/platform/davis/analyzers/v1/analyzers/{}:execute?timeout-seconds=60"
NUMERIC = {"threshold", "violatingSamples", "slidingWindow", "dealertingSamples"}


def alerts():
    files = sorted((HERE / "projects").rglob("config.yaml")) + [HERE / "platform" / "config.yaml"]
    for f in files:
        for c in yaml.safe_load(f.read_text())["configs"]:
            tpl = (f.parent / c["config"]["template"]).resolve()
            doc = json.loads(render(tpl.read_text(), {"name": c["config"]["name"], **c["config"].get("parameters", {})}))
            if "analyzer" in doc:
                yield c["id"], doc


def static_errors(doc):
    inp = {i["key"]: i["value"] for i in doc["analyzer"]["input"]}
    q, errs = inp["query"], []
    if re.search(r"\b(from|to):", q):
        errs.append("query sets from:/to: (the detector sets the timeframe)")
    if "interval:1m" not in q.replace(" ", ""):
        errs.append("query must use interval:1m")
    used = set(re.findall(r"\{dims:([\w.]+)\}", json.dumps(doc["eventTemplate"])))
    kept = re.findall(r"\|\s*fields\s+([^|]+)$", q.strip())
    if kept:
        missing = sorted(d for d in used if d not in kept[-1])
        if missing:
            errs.append("event uses {dims:%s} but the query's last `fields` drops it" % ",".join(missing))
    if int(inp.get("dealertingSamples", 0)) > int(inp.get("slidingWindow", 0)):
        errs.append("dealertingSamples > slidingWindow")
    return inp, errs


def execute(doc_input):
    body = {k: (float(v) if k in NUMERIC and k == "threshold" else int(v) if k in NUMERIC else v) for k, v in doc_input.items()}
    req = urllib.request.Request(os.environ["DT_ENVIRONMENT"].rstrip("/") + ANALYZER.format(
        "dt.statistics.ui.anomaly_detection.StaticThresholdAnomalyDetectionAnalyzer"),
        data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": "Bearer " + os.environ["DT_MONACO_TOKEN"], "Content-Type": "application/json"})
    try:
        r = json.load(urllib.request.urlopen(req, timeout=60))["result"]
    except urllib.error.HTTPError as e:
        return [f"HTTP {e.code}: {e.read()[:200]!r}"], False
    errs = []
    if r.get("executionStatus") != "COMPLETED":
        errs.append("execution " + str(r.get("executionStatus")))
    for log in r.get("logs", []) + [l for o in r.get("output", []) for l in o.get("analysisLogs", [])]:
        if log.get("level") in ("SEVERE", "ERROR"):
            errs.append(log.get("message", "")[:160])
    firing = any(a.get("title") == "Simulated alert" for o in r.get("output", []) for a in o.get("timeseriesAnnotations", []) or [])
    for o in r.get("output", []):
        if o.get("analysisStatus") not in (None, "OK", "SUCCESS"):
            errs.append("analysis " + str(o.get("analysisStatus")))
    return errs, firing


def main():
    live = bool(os.environ.get("DT_ENVIRONMENT") and os.environ.get("DT_MONACO_TOKEN")) and "--offline" not in sys.argv
    bad = 0
    for cid, doc in alerts():
        inp, errs = static_errors(doc)
        firing = False
        if live and not errs:
            e, firing = execute(inp)
            errs += e
        mark = "❌" if errs else ("🔥" if firing else "✅")
        print(f"{mark} {cid:48} {'firing now' if firing and not errs else ''}{'; '.join(errs)}")
        bad += bool(errs)
    print(f"{bad} alert(s) would be rejected by Dynatrace" if bad else "all alerts valid" + (" (live)" if live else " (offline)"))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
