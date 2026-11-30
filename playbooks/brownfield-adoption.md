# Playbook · Brownfield adoption: monoliths, custom log shipping, existing business events

| | |
|---|---|
| Status | draft (patterns from the reference lab applied to cases it does not reproduce) |
| Symptom | "Our estate doesn't look like the lab": a monolith, logs shipped through a broker, business events sent by API, services with their own instrumentation |
| Goal | Get the same base layer (RED/USE, traces, logs with trace ID, dashboards, alerts, payloads) without rewriting the apps |

## Monolith

The zero-code agent works the same in a monolith: RED per route (`http.route`), DB and broker spans, payloads, logs with
trace IDs. What a monolith lacks is **ownership per part**.

| Step | How |
|---|---|
| Map routes to modules and teams in the catalog | `modules: [{ name: booking, team: team-booking, routes: ["/booking/*", "/availability/*"] }, …]` |
| Per-module SLOs and alerts | Generated from the map: SLO queries filter `matchesValue(endpoint.name, "*/booking/*")` |
| Per-module dashboard view | The Service dashboard's endpoint table + a module column derived from the same map |
| Ownership | Dynatrace teams per module; alerts routed by module, not by service |

## Logs shipped through a broker (e.g. RabbitMQ)

Masking, enrichment, security context and business-event extraction only happen if logs pass through the platform's
collectors. There is no standard OpenTelemetry Collector receiver that consumes log messages from RabbitMQ queues.

| Option | Effort | When |
|---|---|---|
| **Write logs to stdout** (structured JSON) and let the agent collect them | Low: a logging config change | Default for anything running in Kubernetes |
| The existing consumer forwards to the gateway over **OTLP** | Small change in the consumer | When the broker path must stay (buffering, other consumers) |
| Keep sending directly to Dynatrace's log API | None | Not recommended: skips masking and the catalog labels; at least apply OpenPipeline masking |

## Business events sent by API

| Situation | Choice |
|---|---|
| The event already exists as a log line (order placed, booking confirmed) | **Derive it from logs** with an OpenPipeline business-event processor: no code, one place to change fields |
| The event has data no log carries, or must be sent even when logging is reduced | Keep the API, but send through a single platform client (same field names, same security context) |
| Supplier calls | Derived from payload records (`supplier.call`, [24](../standard/24-payload-capture.md)) |

## Services with their own instrumentation

See [broken traces](broken-traces.md): opt them out of auto-injection, export to the node agent, align propagators.

## OneAgent and OpenTelemetry side by side

| Rule | Why |
|---|---|
| One agent per process | Two CLR profilers / instrumentations conflict or duplicate |
| Namespaces opt in to one or the other (catalog) | Clear ownership, no surprises |
| Same `service.name`, `k8s.cluster.uid` and W3C context | Traces cross from OneAgent services to OTel services; Dynatrace links them |
