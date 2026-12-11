# A file-by-file account

The one-line answer before the tour: the earliest routine whose own action sets the 503 up is `normalize_uri` in `crates/agentgateway/src/proxy/httpproxy.rs`. Everything below is grouped by the file it lives in rather than by the order in which it runs.

## `crates/agentgateway/src/proxy/httpproxy.rs`

- **`normalize_uri`** -- the culprit. It deletes the Host header and, exclusively when the incoming URI carries no authority, promotes the Host value into the URI authority. In that same no-authority case, if the URI has a path but no scheme, it supplies one: https if the TLS connection record it was given is present, http if it is not. The choice is made from the mere presence of that record and not from whether the listener that accepted the request terminated HTTPS. An HTTP/1.1 origin-form request -- `GET /v1/ping` with `Host: artifacts.build.internal` -- has neither authority nor scheme and so takes exactly this branch. A plaintext request that re-enters the internal plain-HTTP bind from the 8443 tunnel is thereby declared https.
- **`HTTPProxy::prepare_request`** -- the feeder. It keeps the request's `TLSConnectionInfo` in `log.tls_info` and passes that record to `normalize_uri`. The record it passes is a faithful description of the connection: the bytes did arrive inside TLS terminated on 8443. `normalize_uri` is the first routine that turns this correct input into a wrong result.
- **`HTTPProxy::proxy`** -- two separate roles, both blameless. First, it copies the `TLSConnectionInfo` from the connection's attributes onto the request's extensions using `Extension::copy`, which reads through `Extension::get`; that is correct behaviour, since logging, external authorization and identity all read the record from the request. Second, and this is the part that already gets the distinction right, when a request has an actor identity it sets `EgressRequestProtocol::Https` only if the selected listener's protocol is HTTPS and `EgressRequestProtocol::Http` otherwise, never consulting the TLS record; the dynamic backend branch then leans on that value when deciding about re-originating TLS.
- **`target_from_request`** -- where the port 443 comes from, and still not the cause. It lifts the port out of the request URI; when the URI has no port it uses 443 for scheme https and 80 for anything else. Fed scheme https and a port-less Host, it yields artifacts.build.internal:443, the endpoint the access log records. It is not at fault: 443 is the correct default for a request whose scheme really is https, and it acts correctly on the scheme handed to it. Nothing listens on 443, so the upstream call fails and the gateway answers 503.
- **`resolve_dynamic_backend_target`** -- not at fault; it simply applies its documented precedence. With no target expression and no in-process override on the dynamic backend, it falls back to `target_from_request`.
- **`apply_backend_policies`** -- relevant only because it calls `HTTP::apply` with a default `HTTP` whenever no HTTP backend policy is configured, which is why that routine runs on every backend call.

The escapes are all decided by the pair in this file:

- The cache.build.internal:8080 requests avoid the 503 because their Host states port 8080 outright and `target_from_request` uses it; their scheme is nonetheless https.
- The in-house uploader avoids it because a request line holding the full URL already gives the URI an authority and the scheme http, so `normalize_uri` assigns no scheme and `target_from_request` lands on port 80.
- The HTTP/2 requests of observation 6 avoid the 503 because HTTP/2 carries its own `:scheme` (http) and `:authority`, so the URI arrives with an authority; `normalize_uri` sets no scheme and the port resolves to 80.
- The requests through 3128 avoid it because no TLS is terminated there, so no `TLSConnectionInfo` exists under the inner connection; `normalize_uri` sets http, and that gives port 80.

The exposed population, then, is HTTP/1.1 origin-form requests whose Host has no port, arriving through a Connect bind that terminates TLS and routed to a dynamic backend with no target expression.

Observation 5 also reduces to `normalize_uri`: the CEL value `request.scheme` reads the request URI's scheme after `normalize_uri` has run, so it is https for every origin-form curl request through 8443. The rule `request.scheme == "http"` consequently refused all of them with 403, cache.build.internal:8080 included, while through 3128 the scheme is http and the rule allowed them.

## `crates/agentgateway/src/proxy/gateway.rs`

- **`Gateway::handle_tunnel`** -- notices the Connect tunnel on a TLS bind and calls `Gateway::maybe_terminate_tls` before CONNECT is served. That is where the outer TLS record is created, by the routine in `stream.rs` named below.
- **`Gateway::terminate_connect_tunnel`** -- takes a copy of the outer connection's attributes, answers the CONNECT with 200, and selects the inner bind from the port in the CONNECT authority, 80 here; with nothing bound on 80 it falls back to the internal wildcard bind. It does not choose port 443. Not at fault.
- **`Gateway::proxy_bind`** -- dispatches the internal bind as an HTTP bind, and an HTTP bind is dispatched with no listener.
- **`Gateway::proxy`** -- serves that internal HTTP bind with no selected listener (None) and builds the `HTTPProxy` on the empty listener. It is also the source of observation 7: it labels the downstream connection metric with protocol https whenever the stream has a `TLSConnectionInfo`, and http otherwise, which is why connections tunnelled through 8443 are counted as https on the internal bind. And it is where the identity would be lost if the TLS details genuinely went away: it builds the source context's identity (`source.identity`) from the record's `src_identity`, so authorization rules on the client certificate identity would see none.

## `crates/agentgateway/src/transport/stream.rs`

- **`Socket::from_tls_with_identity`** -- the end of the 8443 TLS termination, reached from `Gateway::handle_tunnel`. It inserts the `TLSConnectionInfo` (client identity, server name, negotiated ALPN) into the outer connection's attributes.
- **`Socket::from_upgraded`** -- builds the inner connection after the upgrade. Its attributes are created with `Extension::wrap`, a new empty layer over the outer connection's attributes, into which it inserts only a `TCPConnectionInfo` whose local address is the tunnel target. It inserts no TLS record itself. Not at fault: it copies nothing and sets the inner local address correctly.
- **`Extension::wrap` / `Extension::get`** -- `Extension::get`, on a wrapped extension, searches its own layer first and falls back to the wrapped outer attributes when the type is absent there, which is exactly how the outer `TLSConnectionInfo` is visible on the inner connection without ever being copied. Neither is at fault: layering the outer attributes under the inner connection is what lets the CONNECT headers and the client identity reach inner requests in the first place.
- **`Extension::remove`** -- the reason the approved patch is inert. On a wrapped extension it removes only from its own local layer, and that layer contains no TLS record, so the outer record goes on being visible through `Extension::get`. The patch would therefore not stop the 503 responses.

## `crates/agentgateway/src/types/backend.rs`

- **`HTTP::apply`** -- the whole of observation 6. It runs for every backend call (see `apply_backend_policies` above). With no version configured it forces HTTP/1.1 when the request carries a `TLSConnectionInfo`, which is why the HTTP/2 requests through 8443 reach the store as HTTP/1.1. When the record is present it nevertheless keeps HTTP/2 for a gRPC content type, which is why the gRPC health client arrives as HTTP/2.0 through either port. With no TLS record, as through 3128, it sets no version, so the request's own HTTP/2 is kept. The decision depends on whether a record is present, not on the negotiated ALPN.

## `crates/agentgateway/src/http/ext_authz.rs`

- **`peer_principal`** -- reads the principal sent to the external authorization service from the TLS record's `src_identity`, so if the TLS details really vanished from the inner connection that identity would be lost at the external authorization service too.

## Cross-file conclusions

- **The colleague's reading.** It fails at its first step: the hand-off copies no TLS session. `Socket::from_upgraded` merely wraps the outer attributes, and the outer record is afterwards just looked up through `Extension::get`.
- **The approved patch and its variant.** Neither would change anything about observations 1, 5, 6 and 7. The removal touches only the inner local layer, which holds no record; the variant that writes a blank `TLSConnectionInfo` into that layer leaves a record present, and `normalize_uri`, `HTTP::apply` and `Gateway::proxy` all test presence alone, so the results stay https, HTTP/1.1 and protocol https.
- **The restart.** No effect, because nothing is cached or stored: the scheme, the version and the metric label are each computed anew per request or per connection from that connection's TLS record.
- **A sufficient correction.** Key the scheme on whether the listener that accepted the request terminated HTTPS -- the `HTTPProxy`'s selected listener has protocol HTTPS -- rather than on a TLS record being present. Apply the same change to the other two readers of that presence test, the version choice in `HTTP::apply` (`crates/agentgateway/src/types/backend.rs`) and the protocol label in `Gateway::proxy` (`crates/agentgateway/src/proxy/gateway.rs`), not only to `normalize_uri`. Keep the TLS record on the inner connection so the client identity, external authorization and the access log's TLS fields keep working. And a request accepted by an HTTPS listener, including an inner bind that terminates TLS again, must still be https.