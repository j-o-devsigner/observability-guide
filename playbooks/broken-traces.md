# Playbook · Broken traces

| | |
|---|---|
| Status | tested (detection in the reference lab; causes from real incidents and the OTel docs) |
| Symptom | A request shows up as several traces; a service's spans start new traces; "parent span not found"; trace view ends before the queue consumer or the downstream call |
| Applies to | Mixed estates: auto-instrumented services, services with their own OTel SDK in code, OneAgent, proxies, queues |

## 1. Detect (Dynatrace, DQL)

| Check | Query | Healthy result |
|---|---|---|
| Services that start traces but shouldn't (direct calls, lost context) | `fetch spans, from:now()-1h \| filter transaction.is_root_span == true and isNull(span.parent_id) \| summarize roots = count(), by:{ service.name }` | Only entry points (the frontend's backend, public APIs, schedulers) |
| Producer / client spans with no parent (context lost before an outgoing call or a publish) | `fetch spans, from:now()-1h \| filter isNull(span.parent_id) and span.kind in ("producer", "client") \| summarize n = count(), by:{ service.name, span.name }` | Nothing (outbox relays and jobs: legitimate, add a span link) |
| Orphans: a parent ID that doesn't exist (foreign or forged `traceparent`, dropped spans, mixed sampling) | Entry spans with `span.parent_id` joined against the trace's spans, keep the unmatched | Close to zero; noisy during collector restarts, so use it for investigation, not alerting |

Turn the first one into an alert per internal service: Monaco template `alert-unexpected-entry` (every service not marked
`entry_point: true`). In the lab it caught 15 of 15 direct calls that bypassed the entry service.

## 2. Find the cause

| Cause | How it looks | Fix |
|---|---|---|
| **Mixed propagators** (B3 in one service, W3C `traceparent` in another) | The trace breaks exactly at the boundary between them | One standard: `OTEL_PROPAGATORS=tracecontext,baggage` everywhere; during migration both (`tracecontext,baggage,b3`) on the edge services |
| **Double instrumentation** (OTel SDK in code **and** the injected agent, or OTel + OneAgent on the same process) | Duplicate spans, or spans from one instrumentation with a parent from the other | One instrumentation per process: opt the SDK service out of injection (`instrumentation.opentelemetry.io/inject-dotnet: "false"`), or remove the SDK |
| **Context lost inside the process** (background thread, `Task.Run`, channels, a library that clears `Activity.Current`) | The outgoing call or publish becomes a root span | Start the work under the captured context or add a span link; known case: .NET auto-instrumentation's generic ADO.NET instrumentation (disable it, keep Npgsql/SqlClient spans) |
| **Messaging without propagation** (custom headers, older client libraries, messages re-published by a router) | Consumer spans start new traces | A client version that injects/extracts context, or inject `traceparent` into message headers yourself; consumer spans may also link to the producer |
| **Proxy or gateway strips headers** (`traceparent`, `tracestate`, `baggage`) | The trace breaks at the proxy | Forward the headers unchanged; never modify Dynatrace's `dtr` entry in `tracestate` (RUM ↔ backend linking) |
| **Different head sampling per service** | Child spans missing randomly | `parentbased_*` samplers everywhere (children follow the parent's decision); sample at the gateway (tail) instead |
| **Spans dropped in transit** (collector restart, memory limiter, queue overflow) | Orphans in bursts | Collector self-monitoring alerts ([16](../standard/16-collector-templates.md#self-monitoring)) |

## 3. Brownfield services that already use the OTel SDK in code

| Do | Why |
|---|---|
| Keep their SDK, **opt them out of auto-injection** | Two instrumentations in one process duplicate or split spans |
| Point their exporter to the node agent (OTLP) | Same collectors: masking, enrichment, catalog labels, alerts and dashboards apply unchanged |
| Align propagators, sampler (`parentbased_traceidratio` or always-on) and resource attributes (`service.name`, `service.version` from the image tag) | Consistency with the rest |
| Migrate to zero-code when the service is touched anyway | One owner (platform) for SDK upgrades |

## 4. Verify

The detection queries return only entry points and legitimate roots; a request crossing all services is one trace
(the lab: the entry service was the trace root for 780 of 780 requests, every downstream service continued it).
