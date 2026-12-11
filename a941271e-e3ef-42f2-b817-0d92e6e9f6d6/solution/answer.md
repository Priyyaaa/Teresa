# The tunnel copies nothing; the scheme is chosen from the mere presence of the outer TLS record, and the approved patch is a no-op

## Summary

The earliest routine whose own action sets up the 503 is `normalize_uri` in `crates/agentgateway/src/proxy/httpproxy.rs`. `normalize_uri` gives a request with no scheme the scheme https whenever the request carries a TLS connection record (`tls.is_some()`), and http otherwise. It decides from the presence of that record, not from whether the listener that accepted the request terminated HTTPS. A plaintext HTTP/1.1 request that re-enters the internal HTTP bind from the 8443 tunnel still carries the outer TLS record, so it is labelled https. `target_from_request` in `crates/agentgateway/src/proxy/httpproxy.rs` then turns a Host without a port into port 443. The dynamic backend dials artifacts.build.internal:443, where nothing listens, and the request answers 503.

The colleague's reading fails. The hand-off copies no TLS session: `Socket::from_upgraded` in `crates/agentgateway/src/transport/stream.rs` only wraps the outer connection's attributes. The approved patch removes nothing that any reader sees, so it would change none of observations 1, 5, 6 or 7, and neither would the blank-entry variant. Three places read the same presence test: `normalize_uri` (observations 1 and 5), `HTTP::apply` in `crates/agentgateway/src/types/backend.rs` (observation 6) and `Gateway::proxy` in `crates/agentgateway/src/proxy/gateway.rs` (observation 7). `HTTPProxy::proxy` in `crates/agentgateway/src/proxy/httpproxy.rs` already makes the right distinction, from the selected listener's protocol, for its egress protocol.

## 1. Where it originates

- `normalize_uri` in `crates/agentgateway/src/proxy/httpproxy.rs` removes the Host header and, only when the request URI has no authority, moves the Host into the URI authority. In that case, if the URI has a path and no scheme, it sets the scheme to https when the TLS record it was given is present, and to http otherwise.
- An HTTP/1.1 request such as `GET /v1/ping` with `Host: artifacts.build.internal` has an origin-form URI with no authority and no scheme, so it takes exactly this branch.
- `HTTPProxy::prepare_request` in `crates/agentgateway/src/proxy/httpproxy.rs` stores the request's `TLSConnectionInfo` in `log.tls_info` and passes that record to `normalize_uri`.
- The record it passes is a correct description of the connection: the bytes did arrive inside TLS terminated on 8443. `normalize_uri` is the first routine that turns that correct input into a wrong result, a request that claims https although the internal listener is plain HTTP.

## 2. From the TLS on 8443 to the dial on port 443

1. `Gateway::handle_tunnel` in `crates/agentgateway/src/proxy/gateway.rs` sees the Connect tunnel on a TLS bind and calls `Gateway::maybe_terminate_tls` before serving CONNECT. The TLS termination ends in `Socket::from_tls_with_identity` in `crates/agentgateway/src/transport/stream.rs`, which inserts a `TLSConnectionInfo` (client identity, server name, negotiated ALPN) into the outer connection's attributes.
2. `Gateway::terminate_connect_tunnel` in `crates/agentgateway/src/proxy/gateway.rs` takes a copy of the outer connection's attributes, answers the CONNECT with 200, and picks the inner bind from the CONNECT authority's port (80). With no bind on port 80, it falls back to the internal wildcard bind. It never chooses port 443.
3. After the upgrade, `Gateway::terminate_connect_tunnel` builds the inner connection with `Socket::from_upgraded` in `crates/agentgateway/src/transport/stream.rs`. `Socket::from_upgraded` creates its attributes with `Extension::wrap`, a new empty layer over the outer connection's attributes. Into that layer it inserts only a `TCPConnectionInfo` with the tunnel target as local address. It inserts no TLS record.
4. `Extension::get` in `crates/agentgateway/src/transport/stream.rs`, on a wrapped extension, looks in its own layer first and then falls back to the wrapped outer attributes. So the outer `TLSConnectionInfo` is visible on the inner connection without being copied.
5. `Gateway::proxy_bind` dispatches the internal bind as an HTTP bind. It calls `Gateway::proxy` in `crates/agentgateway/src/proxy/gateway.rs` with no selected listener (None), and `Gateway::proxy` builds the `HTTPProxy` with that empty listener.
6. `HTTPProxy::proxy` in `crates/agentgateway/src/proxy/httpproxy.rs` copies `TLSConnectionInfo` from the connection's attributes onto the request with `Extension::copy`, which reads through `Extension::get`, so the request carries the outer record.
7. `HTTPProxy::prepare_request` passes the record to `normalize_uri`, which sets the scheme to https (section 1).
8. For a dynamic backend with no target expression and no in-process override, `resolve_dynamic_backend_target` in `crates/agentgateway/src/proxy/httpproxy.rs` falls back to `target_from_request`.
9. `target_from_request` in `crates/agentgateway/src/proxy/httpproxy.rs` takes the port from the URI. With no port it uses 443 for scheme https and 80 otherwise, so it yields artifacts.build.internal:443. That target is what the access log records as the endpoint.
10. Nothing listens on port 443, the upstream call fails, and the gateway answers 503.

### Why each suspect is or is not at fault

- `Socket::from_upgraded` (`crates/agentgateway/src/transport/stream.rs`) is not at fault: it copies nothing and sets the inner local address correctly.
- `Extension::wrap` and `Extension::get` (`crates/agentgateway/src/transport/stream.rs`) are not at fault: layering the outer attributes under the inner connection is what lets the CONNECT headers and the client identity reach inner requests.
- `Gateway::terminate_connect_tunnel` (`crates/agentgateway/src/proxy/gateway.rs`) is not at fault: it uses port 80 from the CONNECT authority.
- `HTTPProxy::proxy` (`crates/agentgateway/src/proxy/httpproxy.rs`) copying the record onto the request is correct, because logging, external authorization and identity read it there.
- `target_from_request` (`crates/agentgateway/src/proxy/httpproxy.rs`) is not at fault: 443 is the right default for a request that really is https. It acts correctly on the scheme it is given.
- `resolve_dynamic_backend_target` (`crates/agentgateway/src/proxy/httpproxy.rs`) is not at fault: it only applies its documented precedence.

## 3. What is exposed and what escapes

- Exposed are HTTP/1.1 origin-form requests whose Host has no port, arriving through a Connect bind that terminates TLS and routed to a dynamic backend without a target expression. They are dialled on port 443.
- Observation 2 escapes because the 3128 bind terminates no TLS, so no `TLSConnectionInfo` exists anywhere under the inner connection. `normalize_uri` then sets http and `target_from_request` uses port 80.
- Observation 3 escapes the 503 because its Host carries the explicit port 8080, which `target_from_request` uses. Its scheme is still https.
- Observation 4 escapes because a request line with the full URL gives the URI an authority and a scheme (http). `normalize_uri` therefore leaves the scheme alone, and `target_from_request` uses port 80.
- The HTTP/2 requests of observation 6 escape the 503 because an HTTP/2 request carries its own `:scheme` (http) and `:authority`, so its URI already has an authority. `normalize_uri` sets no scheme, and `target_from_request` uses port 80.

## 4. Observation 5: the scheme rule

- The CEL value `request.scheme` reads the request URI's scheme after `normalize_uri` has run, so it is https for every origin-form curl request through 8443.
- That includes the cache.build.internal:8080 requests: their explicit port saved them from the 443 dial, but their scheme is still https, so the rule refused them with 403.
- Through 3128 the scheme is http, and the rule allowed them.

## 5. Observation 6: the HTTP version

- `HTTP::apply` in `crates/agentgateway/src/types/backend.rs` runs for every backend call: `apply_backend_policies` in `crates/agentgateway/src/proxy/httpproxy.rs` calls it with a default `HTTP` when no HTTP backend policy is configured.
- With no version configured, `HTTP::apply` forces HTTP/1.1 when the request carries a `TLSConnectionInfo`. That is why the HTTP/2 requests through 8443 reach the store as HTTP/1.1.
- When the record is present, `HTTP::apply` keeps HTTP/2 for a gRPC content type. That is why the gRPC health client arrives as HTTP/2.0 through either port.
- Without a TLS record (3128), `HTTP::apply` sets no version, so the request's own HTTP/2 is kept.
- The decision depends on the presence of the record, not on its negotiated ALPN.

## 6. Observation 7: the connection counter

- `Gateway::proxy` in `crates/agentgateway/src/proxy/gateway.rs` labels the downstream connection metric with protocol https whenever the stream has a `TLSConnectionInfo`, and with http otherwise. Through `Extension::get`, every connection tunnelled through 8443 is counted as https on the internal bind.

## 7. Why the restart did not help

- Nothing on these paths is cached or stored. `normalize_uri`, `HTTP::apply` and `Gateway::proxy` decide afresh for each connection or request from that connection's TLS record, so a restart reproduces the same results.

## 8. The colleague's reading and the approved patch

- The reading fails at its first step. Nothing is copied at the hand-off: `Socket::from_upgraded` wraps the outer attributes, and the outer record is reached through `Extension::get`.
- The approved patch would not stop the 503 responses. `Extension::remove` in `crates/agentgateway/src/transport/stream.rs`, on a wrapped extension, removes only from its own local layer, which holds no TLS record. The outer record stays visible through `Extension::get`.
- For the same reason, the approved patch would leave observations 1, 5, 6 and 7 all unchanged.
- The variant would not help either. Writing a blank `TLSConnectionInfo` into the local layer still makes the record present. `normalize_uri`, `HTTP::apply` and `Gateway::proxy` all test only whether a record is present, so the outcome stays https, HTTP/1.1 and protocol https.
- If the TLS details really disappeared from the inner connection, the planned client-identity checks would lose that identity. `Gateway::proxy` builds the source context's identity (`source.identity`) from the record's `src_identity`, so authorization rules on the client certificate identity would see none.
- They would also lose it at the external authorization service. `peer_principal` in `crates/agentgateway/src/http/ext_authz.rs` reads the principal sent to external authorization from the record's `src_identity`.

## 9. The place that already gets it right

- `HTTPProxy::proxy` in `crates/agentgateway/src/proxy/httpproxy.rs`, when the request has an actor identity, sets `EgressRequestProtocol::Https` only if the selected listener's protocol is HTTPS, and `EgressRequestProtocol::Http` otherwise. It does not look at the TLS record. The dynamic backend branch uses that value to decide whether to re-originate TLS.

## 10. What a sufficient correction must do

- It must key the scheme on whether the listener that accepted the request terminated HTTPS: the `HTTPProxy`'s selected listener has protocol HTTPS. It must not key on whether a TLS record is present.
- It must cover the other two readers of the same presence test, the HTTP version choice in `HTTP::apply` (`crates/agentgateway/src/types/backend.rs`) and the transport protocol label in `Gateway::proxy` (`crates/agentgateway/src/proxy/gateway.rs`), not only `normalize_uri`.
- It must keep the TLS record on the inner connection, so that the client identity, external authorization and the access log's TLS fields keep working.
- A request accepted by an HTTPS listener, including an inner bind that terminates TLS again, must still be https.

## 11. Short answers

- Earliest routine: `normalize_uri` in `crates/agentgateway/src/proxy/httpproxy.rs`.
- Port 443: `target_from_request` in `crates/agentgateway/src/proxy/httpproxy.rs`, from scheme https with no port.
- Observation 5: `request.scheme` is https after `normalize_uri`, the :8080 requests included.
- Observation 6: `HTTP::apply` in `crates/agentgateway/src/types/backend.rs` forces HTTP/1.1 when a TLS record is present and keeps HTTP/2 for gRPC.
- Observation 7: `Gateway::proxy` in `crates/agentgateway/src/proxy/gateway.rs`.
- Restart: no effect, because the decision is made per request.
- Approved patch and variant: no effect on observations 1, 5, 6 or 7.
- Correct sibling: `HTTPProxy::proxy`'s `EgressRequestProtocol` choice.

Evidence: every statement was checked by reading the source at `5e2e8da4731f0d8ab72406a29cc56fe9340a39f7`, both upstream and after the task's sanitizing. It was also checked against the merged upstream fix, agentgateway PR #4546 (merge `f51e340d831234d3852c780fd60c9e194e82be46`). That fix replaces the TLS-record test in exactly these three places (`normalize_uri`, `HTTP::apply` and `Gateway::proxy`) with the selected listener's HTTPS protocol, and leaves `TLSConnectionInfo` on the connection. Its tests assert that an inner plaintext request through an outer-TLS CONNECT keeps `request.scheme == "http"`, and that the normalized scheme maps to default port 80 or 443. The code was not executed for this task.
