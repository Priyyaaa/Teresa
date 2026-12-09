# Incident write-up: 503s on artifact fetches through the 8443 CONNECT tunnel

**Status:** understood, not yet fixed. **Impact:** plaintext HTTP/1.1 artifact fetches through the TLS Connect bind on 8443 get 503. **Do not ship the approved patch** -- it is a no-op (see "Proposed remediation that will not work").

## TL;DR for whoever is paged next

One routine owns this: `normalize_uri` in `crates/agentgateway/src/proxy/httpproxy.rs`. It labels a schemeless request https whenever the TLS connection record handed to it is present, and http whenever it is absent -- that is, it keys off the record existing, not off whether the listener that accepted the request terminated HTTPS. A plaintext request that comes back in on the internal plain-HTTP bind out of the 8443 tunnel still has the outer record beneath it, so it is stamped https, and a port-less Host then resolves to 443 instead of 80. Restarting will not help and the queued patch will not help.

## What the user-visible failure is

HTTP/1.1 origin-form requests (`GET /v1/ping` with `Host: artifacts.build.internal`, i.e. no authority and no scheme in the URI) whose Host carries no port, arriving through a Connect bind that terminates TLS and routed to a dynamic backend that has no target expression. Those requests get dialled on port 443. Nothing is listening on artifacts.build.internal:443, the upstream call fails, and the gateway returns 503. The access log shows that 443 target as the endpoint.

## Where it starts

`normalize_uri` strips the Host header and, only when the request URI has no authority, moves the Host value into the URI authority. In that case, if the URI has a path and no scheme, it sets the scheme -- https when the TLS record is present, http when it is not. Origin-form HTTP/1.1 requests hit this branch exactly.

Its input is supplied by `HTTPProxy::prepare_request` in `crates/agentgateway/src/proxy/httpproxy.rs`, which stores the request's `TLSConnectionInfo` in `log.tls_info` and passes that record into `normalize_uri`. Important nuance for anyone tempted to blame the plumbing: the record is truthful. Those bytes really did arrive inside TLS terminated on 8443. `normalize_uri` is the first routine that converts a correct input into a wrong output -- a request that claims https even though the internal listener is plain HTTP.

## Timeline of the request path

1. **TLS termination on 8443.** `Gateway::handle_tunnel` in `crates/agentgateway/src/proxy/gateway.rs` spots the Connect tunnel on a TLS bind and calls `Gateway::maybe_terminate_tls` before serving CONNECT. Termination lands in `Socket::from_tls_with_identity` in `crates/agentgateway/src/transport/stream.rs`, which inserts the `TLSConnectionInfo` (client identity, server name, negotiated ALPN) into the outer connection's attributes.
2. **CONNECT served.** `Gateway::terminate_connect_tunnel` in `crates/agentgateway/src/proxy/gateway.rs` copies the outer attributes, answers 200, and picks the inner bind from the port in the CONNECT authority -- 80 -- falling back to the internal wildcard bind since nothing is bound on 80. It does not pick 443.
3. **Inner connection built.** `Socket::from_upgraded` in `crates/agentgateway/src/transport/stream.rs` creates the inner attributes with `Extension::wrap`, a new empty layer over the outer connection's attributes, and inserts only a `TCPConnectionInfo` with the tunnel target as the local address. It inserts no TLS record itself.
4. **Visibility, not copying.** `Extension::get` in `crates/agentgateway/src/transport/stream.rs`, on a wrapped extension, looks in its own layer and then falls back to the wrapped outer attributes when the type is missing there. That is how the outer `TLSConnectionInfo` is visible on the inner connection without being copied.
5. **Dispatch.** `Gateway::proxy_bind` treats the internal bind as an HTTP bind, so `Gateway::proxy` in `crates/agentgateway/src/proxy/gateway.rs` runs with no selected listener (None) -- HTTP binds are dispatched without one -- and builds the `HTTPProxy` on that empty listener.
6. **Record onto the request.** `HTTPProxy::proxy` in `crates/agentgateway/src/proxy/httpproxy.rs` copies the `TLSConnectionInfo` from the connection's attributes onto the request's extensions with `Extension::copy`, which reads through `Extension::get`.
7. **Scheme set.** `HTTPProxy::prepare_request` hands the record to `normalize_uri`, which sets https.
8. **Target resolution.** The backend is dynamic with no target expression and no in-process override, so `resolve_dynamic_backend_target` in `crates/agentgateway/src/proxy/httpproxy.rs` falls back to `target_from_request`.
9. **Port.** `target_from_request` in `crates/agentgateway/src/proxy/httpproxy.rs` takes the port from the URI, and with none present uses 443 for scheme https and 80 otherwise -- so artifacts.build.internal:443.
10. **Failure.** Nothing listens on 443; upstream fails; 503.

## Components investigated and cleared

- `Socket::from_upgraded` (`crates/agentgateway/src/transport/stream.rs`): copies nothing, sets the inner local address correctly. Clear.
- `Extension::wrap` and `Extension::get` (`crates/agentgateway/src/transport/stream.rs`): clear. Layering the outer attributes under the inner connection is what lets the CONNECT headers and the client identity reach inner requests at all.
- `Gateway::terminate_connect_tunnel` (`crates/agentgateway/src/proxy/gateway.rs`): clear. It uses port 80 from the CONNECT authority.
- `HTTPProxy::proxy` (`crates/agentgateway/src/proxy/httpproxy.rs`) copying the record onto the request: correct and required, because logging, external authorization and identity read it there.
- `target_from_request` (`crates/agentgateway/src/proxy/httpproxy.rs`): clear. 443 is the correct default for a request that genuinely is https; it acts correctly on the scheme it is given.
- `resolve_dynamic_backend_target` (`crates/agentgateway/src/proxy/httpproxy.rs`): clear. It only applies its documented precedence.

## Why the neighbouring traffic is fine

- **Via 3128:** that bind terminates no TLS, so no `TLSConnectionInfo` exists anywhere under the inner connection. `normalize_uri` sets http, and `target_from_request` uses port 80.
- **cache.build.internal:8080:** escapes the 503 because the Host names port 8080 explicitly and `target_from_request` uses it. Its scheme is still https.
- **In-house uploader:** its request line carries the full URL, so the URI already has an authority and the scheme http; `normalize_uri` sets no scheme, and `target_from_request` uses port 80.
- **HTTP/2 clients (observation 6):** they escape the 503 because an HTTP/2 request brings its own `:scheme` (http) and `:authority`, so the URI already has an authority; `normalize_uri` sets no scheme and the port comes out 80.

## The other symptoms, same root condition

- **Observation 5 (403s).** The CEL value `request.scheme` reads the request URI's scheme after `normalize_uri` has run, so it is https for every origin-form curl request through 8443. The rule `request.scheme == "http"` therefore refused all of them with 403, the cache.build.internal:8080 requests included -- the explicit port saved them from the 443 dial but not from the https scheme. Through 3128 the scheme is http and the rule allowed them.
- **Observation 6 (version downgrade).** `HTTP::apply` in `crates/agentgateway/src/types/backend.rs` runs on every backend call: with no HTTP backend policy configured, `apply_backend_policies` in `crates/agentgateway/src/proxy/httpproxy.rs` still invokes it, handing it a default `HTTP`. With no version configured it forces HTTP/1.1 when the request carries a `TLSConnectionInfo` -- hence HTTP/2 traffic through 8443 reaching the store as HTTP/1.1. With the record present it still keeps HTTP/2 for a gRPC content type, hence the gRPC health client arriving as HTTP/2.0 through either port. With no record (3128) it sets no version, so the request's own HTTP/2 is kept. The trigger is the record's presence, not the negotiated ALPN.
- **Observation 7 (metric label).** `Gateway::proxy` in `crates/agentgateway/src/proxy/gateway.rs` labels the downstream connection metric with protocol https whenever the stream has a `TLSConnectionInfo`, http otherwise. Through the `Extension::get` fall-back, every connection tunnelled over 8443 counts as https on the internal bind.

## Why the restart did nothing

Nothing is cached or stored. `normalize_uri`, `HTTP::apply` and `Gateway::proxy` all decide afresh, per request or per connection, from that connection's TLS record. A restart reproduces the same results exactly.

## Proposed remediation that will not work

The colleague's reading fails at its first step: the hand-off copies no TLS session. `Socket::from_upgraded` only wraps the outer attributes, and the outer record is subsequently read back through `Extension::get`.

The approved patch -- removing the TLS entry from the inner connection's own attributes at the CONNECT hand-off -- would not stop the 503 responses, because `Extension::remove` in `crates/agentgateway/src/transport/stream.rs` on a wrapped extension removes only from its own local layer, which holds no TLS record; the outer record remains visible through `Extension::get`. Said without hedging: the approved patch would change nothing about observations 1, 5, 6 and 7, and neither would its blank-entry variant. Writing a blank `TLSConnectionInfo` into the local layer still leaves a record present, and `normalize_uri`, `HTTP::apply` and `Gateway::proxy` all test only for presence, so the outcome stays https, HTTP/1.1 and protocol https.

There is also a regression risk if the TLS details genuinely were made to disappear from the inner connection: the planned client-identity checks would lose that identity, since the source context's identity (`source.identity`) is assembled by `Gateway::proxy` out of the record's `src_identity`, leaving authorization rules on the client certificate identity with nothing to match. External authorization would lose it too -- `peer_principal` in `crates/agentgateway/src/http/ext_authz.rs` reads the principal it sends from the record's `src_identity`.

## Prior art in our own code

`HTTPProxy::proxy` in `crates/agentgateway/src/proxy/httpproxy.rs` already draws the distinction correctly: for a request with an actor identity it sets `EgressRequestProtocol::Https` only if the selected listener's protocol is HTTPS, and `EgressRequestProtocol::Http` otherwise, without looking at the TLS record. That value is then what the dynamic backend branch uses in deciding on re-originated TLS.

## Action items for a real fix

1. Make the scheme depend on whether the listener that accepted the request terminated HTTPS -- the `HTTPProxy`'s selected listener has protocol HTTPS -- and not on whether a TLS record is present.
2. Apply the same treatment to the two other readers of that presence test: the HTTP version choice in `HTTP::apply` (`crates/agentgateway/src/types/backend.rs`) and the transport protocol label in `Gateway::proxy` (`crates/agentgateway/src/proxy/gateway.rs`). Fixing `normalize_uri` alone is insufficient.
3. Keep the TLS record on the inner connection so client identity, external authorization and the access log's TLS fields keep working.
4. Verify that a request accepted by an HTTPS listener -- including an inner bind that terminates TLS a second time -- still comes out https.