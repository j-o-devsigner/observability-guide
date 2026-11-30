# 24 · Payload capture: request and response bodies, masked, linked to the trace

> **In 30 seconds:** when a trace shows an error, the next question is *what was sent and what came back*. Capture the
> request and response body and allow-listed headers of every incoming request and every outgoing call (suppliers
> like Sabre or Hotelbeds included), **mask them inside the process** (card: last 4 digits; CVV: removed; tokens:
> partial; personal data: removed), write one log record per body linked to the span, and keep them in their own
> pipeline, security context and retention. Prove the masking in CI and alert if anything sensitive ever lands.

Measured in the reference lab (.NET 8/10, Dynatrace, OTel collectors): **0** card numbers, **0** CVVs, **0** emails in
1,444 stored records; 100 % of requests covered; 1 MB bodies accepted by Dynatrace; ≈ 56 KB of payload per purchase.

## Why masking happens in the process

| If the app writes a raw CVV… | it is already stored here, before any collector runs |
|---|---|
| Container log file on the node (`/var/log/pods`) | until rotation; node admins and backups can read it |
| `kubectl logs` | anyone with pod-log permission |
| The agent's disk queue during an outage | hours |

**PCI DSS 3.3.1:** card validation codes may not be stored after authorization, in any form, even encrypted. Only the
process can mask *before the first write*. The app also understands the content (a Hotelbeds holder name vs a hotel
name) and can mask before truncating. The collector stays as the second layer.

| Layer | Masks | Role |
|---|---|---|
| 1. In process (platform library) | By field name for JSON and XML, then patterns: Luhn-valid card numbers, emails, JWTs | Mandatory: nothing sensitive is ever written |
| 2. Gateway `transform/redact` | Same patterns on traces, logs **and metrics**, plus card validation codes | Catches services without the library (in the lab it masked a card number a legacy pod logged) |
| 3. Leak detector alert | CVV patterns and unmasked card numbers in any stored log | Proves layers 1–2 work, every minute |
| 4. Dynatrace | `dt.security_context = payload-<team>`, short-retention bucket | Only the owning team's on-call can read payloads |

### Masking rules

| Data | Rule | Example |
|---|---|---|
| CVV / CVC / `SeriesCode` / PIN / password, and any field whose name **ends** in cvv/cvc/securitycode | Removed | `"cardCVC":"***"`, `SeriesCode="***"` |
| Card number (by field name, inside a card object, or any Luhn-valid 13–19 digits) | Last 4 kept | `************1111` |
| Tokens, API keys, `BinarySecurityToken`, `Authorization` | First 4 + last 4 | `tok_...1706` |
| Traveller / customer data (email, phone, passport, birth date, address; names inside holder / passenger / card objects) | Removed | `"holder":{"name":"***"}` |
| Not masked | Hotel / room names, rate keys, prices, flight numbers, order IDs | Needed to debug |

Field names differ per supplier, so they live in **provider profiles** (one file per supplier: `hotelbeds.yaml`,
`sabre.yaml`, `payments.yaml`) that extend the built-in rules without a library release.

## How it is delivered: a central platform library

| Who | Does |
|---|---|
| Service team | References the platform package once (best: in the service template). **No code** |
| Platform | Turns it on and configures it per namespace with env vars generated from the catalog (.NET: `ASPNETCORE_HOSTINGSTARTUPASSEMBLIES=Platform.Observability`, a standard hosting-startup mechanism; settings `Observability__*`) |
| Library | Middleware for incoming requests, a handler on every `IHttpClientFactory` client for outgoing calls, masking, one log record per body |

A service **without** the package ignores the env var (tested), so the platform can set it for a whole namespace.
Clients that bypass `IHttpClientFactory` (some WCF/SOAP clients) need their own hook.

## What each record carries

| Field | Example |
|---|---|
| Body (log content) | The masked request or response, up to 1 MB |
| `payload.kind` · `payload.side` | `request`/`response` · `server` (incoming) / `client` (outgoing) |
| `http.request.method`, `url.path` / `url.full`, `http.response.status_code` | |
| `payload.headers` | Allow-listed headers, masked (never `Authorization`, `Cookie`) |
| `payload.size_bytes`, `payload.truncated`, `payload.duration_ms` | Original size, truncation flag |
| `dependency.name` · `dependency.type` · `dependency.operation` | Every outgoing call: `provider` · `external` · `OTA_AirLowFareSearchRQ` (SOAP message) or `/hotels/availability` (REST path, ids as `{id}`) |
| `dependency.error_code` · `dependency.business_error` | Error code read from the response body; `true` when the HTTP status was < 400 (Sabre answers `200 OK` with `<Errors>`) |
| `supplier.name` | Only when a catalog rule matches the host (friendly name for alerts, SLOs, business events) |
| trace ID / span ID | Incoming: the server span. Outgoing: the **HTTP client span** of that call, so selecting the call in the trace shows its payload |

## Size: limits found by testing

| Limit | Default | Rule |
|---|---|---|
| Collector chart container parser | **100 KB per log line**, silently cut | Raise to 4 MiB (body limit + JSON escaping) |
| Collector file receiver | 1 MiB | Raise with it |
| Body after masking (library) | – | 1 MB, `payload.truncated = true`; mask **before** cutting |
| Dynatrace log body | 10 MB (current docs; an older OTLP page says 64 KB) | 1 MB bodies stored intact in the lab |

Route payload records into **their own collector pipeline** (routing connector on `payload.kind`) with their own queue
and gzip exporter, so a 3 MB supplier response never delays normal telemetry.

## Cost

Dynatrace bills log ingest per GiB **uncompressed**. Payload GiB/day ≈ requests/s × bytes per request (all bodies of
all calls) × 86,400 / 2³⁰. The lab: ≈ 56 KB per purchase, ≈ 5 GiB/day at ~1 purchase/s; payloads were 99.5 % of log
volume. Measure your own average before enabling it everywhere; options: all supplier calls + errors, a sample of own
API calls, or full copies in blob storage with a link. Switch off per namespace without a deploy.

## From payloads to business events

Raw bodies stay in logs. An OpenPipeline rule extracts **`supplier.call`** (supplier, operation, status, duration,
response size, error code, business error, trace ID: never the body) and app-specific events (`order.placed`) at
ingest, with no code. These drive the supplier alerts and SLOs ([11](11-alerting.md)) and the dashboards ([14](14-dashboards.md)).

## Prove it

| Check | How |
|---|---|
| CI masking test | Sample payloads per supplier (Hotelbeds booking, payment request/decline, Sabre AirBook SOAP) masked with each namespace's merged profiles; the build fails if any listed secret survives. In the lab it caught `cardCVC` and a cardholder name inside a card object |
| Planted leak | A pod without the library logs a test card + CVV: the gateway must mask it, the leak alert must see what slips through |
| Leak detector alert | Monaco template `alert-sensitive-data-leak` |

## Common mistakes

| ❌ | ✅ |
|---|---|
| Masking only in the collector | In process first (PCI), collector second |
| Logging full bodies with the framework's HTTP logging in production | The platform library: allow-listed headers, masking, size limit |
| HTTP status as the only error signal for suppliers | Read error codes from the body; business errors inside HTTP 200 |
| Payloads in the same pipeline and bucket as everything else | Own pipeline, security context and retention |
| Trusting the rules without a test | CI masking test + leak detector |

## Sources

- [PCI SSC FAQ: storage of sensitive authentication data after authorization](https://www.pcisecuritystandards.org/faqs/1154/) ✅ · PCI DSS requirements 3.3–3.5 (PAN display/storage, SAD) ⚠️ check the version you are assessed against
- [Dynatrace: Log Management and Analytics default limits](https://docs.dynatrace.com/docs/analyze-explore-automate/logs/lma-limits) ✅ 2026-11-30
- [Dynatrace: Processing in OpenPipeline](https://docs.dynatrace.com/docs/platform/openpipeline/concepts/processing) · [Business events from logs and spans](https://docs.dynatrace.com/docs/observe/business-observability/bo-events-capturing/bo-events-capturing-logs-and-spans) ✅
- [Microsoft: Use hosting startup assemblies in ASP.NET Core](https://learn.microsoft.com/en-us/aspnet/core/fundamentals/host/platform-specific-configuration) ✅
- Lab measurements: reference implementation (otel-dynatrace-baseline, docs/payload-capture.md) ✅ measured
