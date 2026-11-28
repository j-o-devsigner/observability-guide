# 16 · Collector templates and pipelines

> Three tiers, each with one job. The templates in [collector/](../collector/) export to **Dynatrace**; adding a
> second backend is one more exporter in the gateway. All templates pass `otelcol validate` with collector 0.162.0
> and are derived from the aks-observability lab, where their behavior was tested.

## The three tiers

<div data-widget="viz" data-chart="collector-tiers"></div>

| Tier | Runs as | Reads | Job | State | Template |
|---|---|---|---|---|---|
| **Agent** | DaemonSet (every node) | Container logs, kubelet stats, OTLP from local pods | Collect, add pod metadata, parse logs, **buffer on disk** | Persistent queue + log checkpoints | [collector/agent.yaml](../collector/) |
| **Cluster collector** | Deployment, **1 replica** | Kubernetes API (objects, events), synthetic checks | Cluster state, restarts, OOM reason, events | None | [collector/cluster.yaml](../collector/) |
| **Gateway** | Deployment, 2+ replicas, PDB | OTLP from agents and cluster collector | Identity, masking, label allow-list, filtering, delta, export | Memory queue that **blocks** when full | [collector/gateway.yaml](../collector/) |

Why three: the agent must run on every node; the cluster collector must run **once** (it duplicates data otherwise); the gateway applies every rule once and is the only thing that knows the backend.

## Base pipelines

| Tier | Pipeline | Receivers | Processors (in order) | Exporter |
|---|---|---|---|---|
| Agent | metrics | `otlp`, `kubeletstats` | `memory_limiter`, `k8sattributes`, `cumulative_to_delta` | gateway (persistent queue, `round_robin`) |
| Agent | logs | `otlp`, `filelog` | `memory_limiter`, `k8sattributes`, `transform/parse_json_logs` | gateway |
| Agent | traces | `otlp` | `memory_limiter`, `k8sattributes` | gateway |
| Cluster | metrics | `k8s_cluster`, `httpcheck` (+ broker receivers, e.g. `rabbitmq`) | `memory_limiter`, `cumulative_to_delta` | gateway |
| Cluster | logs | `k8sobjects` (events) | `memory_limiter` | gateway |
| Gateway | metrics | `otlp` | `memory_limiter`, `transform/redact`, `resource/cluster`, `transform/metric_labels` | Dynatrace |
| Gateway | logs | `otlp` | `memory_limiter`, `transform/redact`, `resource/cluster` | Dynatrace |
| Gateway | traces | `otlp` | `memory_limiter`, `filter/drop_health_checks`, `transform/redact`, `resource/cluster` | Dynatrace |

Processor order rule: `memory_limiter` first; filters before expensive transforms; identity last. **Delta conversion where the series is born** (agent, cluster collector), so the gateway stays stateless and can be load-balanced and scaled freely.

## Settings that matter (all measured in the lab)

| Setting | Where | Effect measured |
|---|---|---|
| Persistent `sending_queue` on `file_storage` + `storeCheckpoints` | Agent | Log loss in a 10-min backend outage: **83% → 0%** (also 0% when the agent was killed mid-outage) |
| `retry_on_failure.max_elapsed_time: 0` | Agent, gateway | Default gives up after 5 min = data loss |
| Byte batches 1–3 MB | Agent, gateway | Stays under Dynatrace's 4 MB request limit during catch-up |
| `block_on_overflow: true` | Gateway | Backpressure: agents keep data on disk instead of the gateway dropping it |
| `transform/metric_labels` allow-list | Gateway | Labels 50 → 28; series churn on container restart 470 → 18 |
| `transform/redact` on **traces, logs and metrics** | Gateway | No usernames, tokens, emails in Dynatrace (40,892 leaked spans before). Metrics too: Npgsql puts the connection string (`Username=…`) in `db.client.connection.pool.name` on every DB metric; found and fixed in the second lab |
| `cumulative_to_delta` in agents + `round_robin` over a headless Service | Agent, cluster → gateway | Gateway load **48 % / 52 %** (before: one gateway 373 MiB, the other 75 MiB, and memory-limiter refusals). After a gateway rollout, agents reconnected in ~30 s; queues covered the gap |
| `filter/drop_health_checks` | Gateway | Probe spans removed (1 per probe per pod, forever) |

## Self-monitoring

The pipeline can fail silently: if the collector dies, its own alerts die with it. Three rules:

| Rule | Why |
|---|---|
| **Gateway → Dynatrace directly** for its own metrics (`service.telemetry` periodic OTLP reader, own path) | A stuck pipeline must not hide its own failure |
| **Agents / cluster collector → through the gateway** | Simple; if the gateway is down, the next rule covers it |
| **"Collector pods missing" from Kubernetes data that does not flow through OTel** (Dynatrace ActiveGate `kubernetes-monitoring`) | A dead collector cannot report its own death |

```yaml
service:
  telemetry:
    metrics:
      level: detailed
      readers:
        - periodic:
            interval: 30000
            exporter:
              otlp:
                protocol: http/protobuf
                endpoint: ${env:DT_ENDPOINT}/v1/metrics     # agents: http://<gateway-headless>:4318/v1/metrics
                temporality_preference: delta
                headers:
                  - name: Authorization
                    value: ${env:DT_AUTHORIZATION}
```

Alerts as code: `dynatrace/platform/` (Monaco, once per cluster).

| Alert | Signal | Rule ⚠️ | Proven by (lab 2026-11-28) |
|---|---|---|---|
| Collector pods missing | `dt.kubernetes.workload.pods_desired` − `dt.kubernetes.pods` (Running), ActiveGate data | > 0 for 5 of 5 min | Agent DaemonSet rolled to a non-existent image → **fired** for the agent workload |
| Export failing (one alert per signal) | `otelcol_exporter_send_failed_{spans,metric_points,log_records}` | > 0 for 3 of 5 min | Gateway exporter pointed at a wrong path → **all three fired** on both gateways (up to 2,467 failed points/min) |
| Refusing data | `otelcol_receiver_refused_*` | > 0 for 3 of 5 min | Gateway memory limiter squeezed → **fired** on both gateways (up to 24,862 refused items/min) |
| Queue filling | `otelcol_exporter_queue_size / otelcol_exporter_queue_capacity` | > 80 % for 5 of 5 min | Stayed quiet in all three faults, correctly: a 404 is permanent (dropped, not queued) |

Each fault fired its own alert and nothing else; a healthy 12-minute window fired nothing.

| Lesson | Detail |
|---|---|
| **A metric that doesn't exist yet empties the whole query** | `otelcol_exporter_send_failed_*` appears only after the first failure, and a DQL query naming one missing metric returns no records at all, even with other metrics in it. So: one alert per signal; "no data" means healthy |
| Metric names differ by collector version | 0.162: underscores, no `_total` (`otelcol_receiver_refused_spans`). Check `metrics \| filter startsWith(metric.key, "otelcol")` in your tenant |
| Test by breaking | The lab script (`fault-test-selfmon.py`) breaks the pipeline three ways and replays each alert's rule on the stored data |
| Faster than built-in | First lab: collector alerts 4–11 min after a real fault; Dynatrace's built-in "monitoring not available" ~24 min |

## Adapting the templates

| Change | Where |
|---|---|
| Endpoint and token | Gateway env `DT_ENDPOINT`, `DT_API_TOKEN` (direct SaaS, or the in-cluster ActiveGate) |
| Cluster identity | Gateway env `K8S_CLUSTER_NAME`, `K8S_CLUSTER_UID`, `DEPLOY_ENV` |
| Which labels Dynatrace gets | `transform/metric_labels` regex (only stable attributes you filter by) |
| What gets masked | `transform/redact` (the lab repo has the full rule set and a test) |
| Internal synthetic checks | `httpcheck` targets in the cluster collector |
| A second backend | Add an exporter to the gateway pipelines ([collector/gateway-fanout.yaml](../collector/)) |
| Deploy | OTel Collector Helm chart (`mode: daemonset` / `deployment`), the OTel Operator `OpenTelemetryCollector` CR, or Dynatrace's collector distribution |

## Anti-patterns

| ❌ | ✅ |
|---|---|
| Apps export straight to Dynatrace | Apps → agent → gateway: one place for masking, identity and backend changes |
| `k8s_cluster` in the DaemonSet | One cluster collector (DaemonSet = duplicate data per node) |
| Delta conversion in the gateway behind a round-robin balancer | Convert in the agents (stateless gateways); tail sampling: `loadbalancing` exporter by trace ID |
| Redaction only on traces and logs | Metrics carry attributes too (DB pool names with connection strings) |
| Memory-only queues at the edge | Persistent queue on the agent |
| No self-monitoring | Internal metrics → Dynatrace + alerts, tested |
| Contrib image with every component in production | Pinned version; ideally a custom build with only the components you use |

## Sources

- [OTel: Deployment patterns](https://opentelemetry.io/docs/collector/deploy/) · [Agent-to-gateway](https://opentelemetry.io/docs/collector/deploy/other/agent-to-gateway/) · [Gateway](https://opentelemetry.io/docs/collector/deploy/gateway/): tiers, tail sampling on gateways, single writer, k8s_cluster duplicates ✅ 2026-11-20
- [OTel: Internal telemetry](https://opentelemetry.io/docs/collector/internal-telemetry/) · [Scaling](https://opentelemetry.io/docs/collector/scaling/) · [Resiliency](https://opentelemetry.io/docs/collector/resiliency/): queue metrics, 60–70% scaling guidance ✅ 2026-11-20
- [OTel: Collector anti-patterns](https://opentelemetry.io/blog/2024/otel-collector-anti-patterns/) 📚
- [Dynatrace: Collector self-monitoring](https://docs.dynatrace.com/docs/ingest-from/opentelemetry/collector/self-monitoring): level detailed, OTLP periodic reader, delta ✅ 2026-11-20
- [Dynatrace: Monitor Kubernetes with the OTel Collector](https://docs.dynatrace.com/docs/ingest-from/opentelemetry/collector/use-cases/kubernetes/k8s-monitoring): k8s_cluster + kubeletstats + events, hostmetrics overlap ✅ 2026-11-20
- [Dynatrace: Anomaly detection configuration](https://docs.dynatrace.com/docs/dynatrace-intelligence/anomaly-detection/anomaly-detection-configuration) · [via API](https://docs.dynatrace.com/docs/dynatrace-intelligence/anomaly-detection/set-up-anomaly-detectors-via-api): DQL static-threshold custom alerts ✅ 2026-11-20
- Lab: `~/projects/aks-observability` (otel-*-values.yaml, otel-collector-rules.yaml, results/log-loss.md, cardinality.md, pipeline-faults.md) ✅ measured
