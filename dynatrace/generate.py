"""Render Monaco configs from each service's observability.yaml (standard/16).

    python3 dynatrace/generate.py            # writes dynatrace/projects/{services,teams}/...

One config per service and per team. Config IDs include the service/team name: Monaco identifies objects by ID, so
reusing one ID for many services would make every deploy overwrite the previous service. The archetype decides which
templates a service gets; the service file only supplies values. Never edit the generated files by hand.
"""
from pathlib import Path
import copy
import shutil
import yaml

HERE = Path(__file__).resolve().parent
SRC, OUT = HERE / "services-src", HERE / "projects"
TPL = "../../../templates"          # from projects/<group>/<name>/config.yaml

ANOMALY = {"settings": {"schema": "builtin:davis.anomaly-detectors", "scope": "environment"}}
WORKFLOW = {"automation": {"resource": "workflow"}}

# Defaults by tier (standard/16): thresholds are rules of thumb, override them in the service file.
TIER = {1: {"burn_threshold": 14.4}, 2: {"burn_threshold": 14.4}, 3: {}}

# Metric names per technology, so templates hold no placeholders. Add a broker or resource here, not in a template.
# Filters are DQL; q() escapes their quotes for the JSON string they end up in.
BROKERS = {
    # OTel Collector rabbitmqreceiver (management API). Queue name is a RESOURCE attribute: keep it in the metric allow-list.
    "rabbitmq": {"ready_metric": "rabbitmq.message.current", "ready_filter": 'state == "ready"',
                 "acked_metric": "rabbitmq.message.acknowledged", "consumers_metric": "rabbitmq.consumer.count",
                 "queue_dim": "rabbitmq.queue.name"},
    # OTel Collector kafkametricsreceiver: lag is the backlog; "acked" = messages consumed (offset growth)
    "kafka": {"ready_metric": "kafka.consumer_group.lag_sum", "ready_filter": "true",
              "acked_metric": "kafka.consumer_group.offset_sum", "consumers_metric": "kafka.consumer_group.members",
              "queue_dim": "topic"},
}
RESOURCES = {
    # OTel semantic conventions db.client.connection.* (Npgsql, SqlClient, JDBC pools...), measured by each CALLER
    "db-connections": {"used_metric": "db.client.connection.count", "used_filter": 'db.client.connection.state == "used"',
                       "limit_metric": "db.client.connection.max"},
}
BATCH_SUCCESS_METRIC = "app.job.last_success_timestamp"     # gauge (unix seconds) the job sets on success (standard/06)


def q(text):
    """Pass DQL fragments RAW: Monaco JSON-escapes parameter values itself when it renders a template.
    (Escaping here too sent `\\"` to DQL: 400 "`\\` isn't allowed here", found on the first deploy.)"""
    return str(text)


def cfg(cid, ctype, name, template, **params):
    return {"id": cid, "type": copy.deepcopy(ctype), "config": {"name": name, "template": f"{TPL}/{template}", "parameters": params}}


def api(s, base):
    out, slo = [], s["slo"]
    out.append(cfg(f"{s['service']}-slo-availability", "slo-v2", f"{s['service']} · availability",
                   "slo-availability.json", **base, target=slo["availability"]))
    if "latency_ms" in slo:
        out.append(cfg(f"{s['service']}-slo-latency", "slo-v2", f"{s['service']} · latency",
                       "slo-latency.json", **base, latency_ms=slo["latency_ms"], target=slo.get("latency_target", 99)))
    out.append(cfg(f"{s['service']}-alert-burn-rate", ANOMALY, f"{s['service']} · SLO fast burn", "alert-burn-rate.json",
                   **base, target=slo["availability"], threshold=s.get("burn_threshold", TIER[s["tier"]].get("burn_threshold", 14.4))))
    if not s.get("entry_point", False):      # internal API: nobody outside should start a trace here (standard/11, security)
        out.append(cfg(f"{s['service']}-alert-unexpected-entry", ANOMALY, f"{s['service']} · unexpected entry point",
                       "alert-unexpected-entry.json", **base))
    if s.get("per_client"):
        out.append(cfg(f"{s['service']}-alert-client-ratio", ANOMALY, f"{s['service']} · error ratio per client",
                       "alert-client-ratio.json", **base, ratio_pct=s.get("client_ratio_pct", 5), min_errors=s.get("client_min_errors", 20)))
    return out


def queue_consumer(s, base):
    """Queue consumer: SLO + fast alert on the estimated wait (Little's law), optional DLQ and capacity alerts."""
    broker = {k: q(v) for k, v in BROKERS[s.get("broker", "rabbitmq")].items()}
    max_wait = s["slo"].get("max_wait_s", s["slo"].get("oldest_message_age_s"))
    qp = dict(base, **broker, queue=s["queue"], max_wait_s=max_wait)
    out = [cfg(f"{s['service']}-slo-queue-wait", "slo-v2", f"{s['service']} · queue wait", "slo-queue-wait.json",
               **qp, target=s["slo"].get("target", 99)),
           cfg(f"{s['service']}-alert-queue-wait", ANOMALY, f"{s['service']} · queue wait", "alert-queue-wait.json", **qp)]
    if s.get("dlq_queue"):
        out.append(cfg(f"{s['service']}-alert-dlq", ANOMALY, f"{s['service']} · DLQ", "alert-dlq.json", **qp, dlq_queue=s["dlq_queue"]))
    if "max_consumers" in s:                  # autoscaled: at max AND backlog growing = capacity problem (standard/13)
        out.append(cfg(f"{s['service']}-alert-backlog-at-max", ANOMALY, f"{s['service']} · backlog at max consumers",
                       "alert-backlog-at-max.json", **qp, max_consumers=s["max_consumers"]))
    return out


def batch(s, base):
    return [cfg(f"{s['service']}-alert-batch-overdue", ANOMALY, f"{s['service']} · batch overdue", "alert-batch-overdue.json",
                **base, max_gap_h=2 * s["schedule_hours"], success_metric=s.get("success_metric", BATCH_SUCCESS_METRIC))]


def platform_service(s, base):
    """Shared platform service (DB, cache, broker): internal SLO from callers' client spans + saturation (standard/09)."""
    out = [cfg(f"{s['service']}-slo-callers", "slo-v2", f"{s['service']} · availability seen by callers",
               "slo-internal-client.json", **base, address=s["address"], target=s["slo"]["availability"],
               consumers=", ".join(s.get("consumers", [])))]
    for sat in s.get("saturation", []):
        metrics = {k: q(v) for k, v in {**RESOURCES.get(sat["resource"], {}), **{k: v for k, v in sat.items() if k.endswith(("_metric", "_filter"))}}.items()}
        # Which callers' pools belong to this service: by default the pool name contains its host (Npgsql: "Host=<host>;...")
        scope = q(sat.get("scope_filter", f'contains(db.client.connection.pool.name, "Host={s["address"].split(":")[0]}")'))
        out.append(cfg(f"{s['service']}-alert-saturation-{sat['resource']}", ANOMALY, f"{s['service']} · {sat['resource']} saturation",
                       "alert-saturation.json", **base, **metrics, scope_filter=scope, resource=sat["resource"], threshold=sat["threshold"]))
    return out


ARCHETYPES = {"api": api, "queue-consumer": queue_consumer, "batch": batch, "platform-service": platform_service}
REQUIRED = ["service", "team", "tier", "archetype", "runbook"]


def main():
    for sub in ("services", "teams"):        # only the folders this script owns (others, e.g. projects/catalog, stay)
        if (OUT / sub).exists():
            shutil.rmtree(OUT / sub)
    teams = {}
    for f in sorted(SRC.glob("*.yaml")):
        s = yaml.safe_load(f.read_text())
        missing = [k for k in REQUIRED if k not in s]
        if missing:                           # the definition of done, enforced in CI
            raise SystemExit(f"{f.name}: missing {missing}")
        if s["archetype"] not in ARCHETYPES:
            raise SystemExit(f"{f.name}: unknown archetype {s['archetype']!r} (use {sorted(ARCHETYPES)})")
        base = {"service": s["service"], "team": s["team"], "runbook": s["runbook"]}
        configs = ARCHETYPES[s["archetype"]](s, base)
        d = OUT / "services" / s["service"]
        d.mkdir(parents=True)
        (d / "config.yaml").write_text("# GENERATED by dynatrace/generate.py from services-src/" + f.name + "\n" +
                                       yaml.safe_dump({"configs": configs}, sort_keys=False, allow_unicode=True))
        teams.setdefault(s["team"], []).append(s["service"])
        print(f"{s['service']:<16} {s['archetype']:<15} {len(configs)} configs")
    for team, services in teams.items():
        d = OUT / "teams" / team
        d.mkdir(parents=True)
        wf = cfg(f"{team}-workflow-route", WORKFLOW, f"Route problems · {team}", "workflow-route-team.json",
                 team=team, channel=f"#oncall-{team}")
        (d / "config.yaml").write_text(f"# GENERATED: routing for {team} ({', '.join(services)})\n" +
                                       yaml.safe_dump({"configs": [wf]}, sort_keys=False, allow_unicode=True))
        print(f"team {team:<11} workflow ({len(services)} services)")


if __name__ == "__main__":
    main()
