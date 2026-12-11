# Verdict up front: the scheme comes from the mere existence of a TLS record, and the approved patch fixes nothing

## The conclusion

`normalize_uri` in `crates/agentgateway/src/proxy/httpproxy.rs` is the earliest routine whose own action builds the 503. Given a request with no scheme in its URI, it writes https if the TLS connection record it was handed exists, and http if it does not. The branch therefore keys on whether a record is present, never on whether the listener that accepted the request terminated HTTPS. Plaintext HTTP/1.1 bytes that re-enter the internal plain-HTTP bind out of the 8443 tunnel still sit underneath the outer TLS record, so they get labelled https. Downstream, `target_from_request` in `crates/agentgateway/src/proxy/httpproxy.rs` reads the port out of the URI and, finding none, resolves https to 443. The dynamic backend dials artifacts.build.internal:443, nothing is listening there, and the client gets a 503.

Two things follow at once. The colleague's story is wrong at its first move: no TLS session is copied anywhere. And the approved patch -- deleting the TLS entry at the CONNECT hand-off -- together with its blank-entry variant would change nothing at all about observations 1, 5, 6 and 7.

## Reasoning, step by step

### The routine itself

`normalize_uri` first drops the Host header. Only if the incoming URI has no authority does it lift the Host value into the URI's authority; in that same case, when the URI has a path but no scheme, it assigns a scheme -- https when the TLS record it was given is there, http when it is absent. A request line like `GET /v1/ping` with `Host: artifacts.build.internal` is origin-form: no authority, no scheme, so it lands squarely in that branch. The rule only ever applies to a URI that arrived without an authority.

`HTTPProxy::prepare_request` in `crates/agentgateway/src/proxy/httpproxy.rs` is what feeds it: it keeps the request's `TLSConnectionInfo` in `log.tls_info` and hands that same record to `normalize_uri`. The record is not a lie -- the octets really did arrive inside TLS terminated on 8443. `normalize_uri` is simply the first routine that converts that accurate input into a false output, a request asserting https although the internal listener speaks plain HTTP.

### How the record gets there

1. `Gateway::handle_tunnel` in `crates/agentgateway/src/proxy/gateway.rs` recognises the Connect tunnel on a TLS bind and calls `Gateway::maybe_terminate_tls` before it serves the CONNECT. That termination finishes inside `Socket::from_tls_with_identity` in `crates/agentgateway/src/transport/stream.rs`, which places a `TLSConnectionInfo` -- client identity, server name, negotiated ALPN -- into the outer connection's attributes.
2. `Gateway::terminate_connect_tunnel` in `crates/agentgateway/src/proxy/gateway.rs` clones the outer attributes, replies 200 to the CONNECT, and derives the inner bind from the port in the CONNECT authority, which is 80. No bind owns port 80, so it settles on the internal wildcard bind. At no point does it pick 443.
3. The inner connection is then constructed by `Socket::from_upgraded` in `crates/agentgateway/src/transport/stream.rs`. It builds the attribute set with `Extension::wrap` -- a fresh, empty layer sitting over the outer connection's attributes -- and puts exactly one thing into that layer, a `TCPConnectionInfo` whose local address is the tunnel target. It writes no TLS record itself.
4. `Extension::get` in `crates/agentgateway/src/transport/stream.rs`, when the extension is wrapped, consults its own layer and, if the type is missing there, falls through to the wrapped outer attributes. That fall-through is exactly why the outer `TLSConnectionInfo` is readable on the inner connection although nobody copied it.
5. `Gateway::proxy_bind` treats the internal bind as an HTTP bind, so it invokes `Gateway::proxy` in `crates/agentgateway/src/proxy/gateway.rs` with no selected listener (None) -- an HTTP bind is dispatched without a listener -- and `Gateway::proxy` constructs the `HTTPProxy` around that empty listener.
6. `HTTPProxy::proxy` in `crates/agentgateway/src/proxy/httpproxy.rs` lifts the `TLSConnectionInfo` out of the connection's attributes and onto the request's extensions with `Extension::copy`, which reads through `Extension::get` -- so the request now carries the outer record.
7. `HTTPProxy::prepare_request` passes that record to `normalize_uri`, which sets the scheme https.
8. The backend is dynamic with no target expression and no in-process override, so `resolve_dynamic_backend_target` in `crates/agentgateway/src/proxy/httpproxy.rs` drops back to `target_from_request`.
9. `target_from_request` pulls the port from the URI; with none present it maps scheme https to 443 and anything else to 80, producing artifacts.build.internal:443 -- the endpoint the access log shows.
10. Nothing answers on port 443, the upstream attempt fails, and the gateway returns 503.

### Who is innocent

- `Socket::from_upgraded` (`crates/agentgateway/src/transport/stream.rs`) copies nothing and sets the inner local address correctly; not at fault.
- `Extension::wrap` and `Extension::get` (`crates/agentgateway/src/transport/stream.rs`) are not at fault either: layering the outer attributes beneath the inner connection is the mechanism by which the CONNECT headers and the client identity reach inner requests at all.
- `Gateway::terminate_connect_tunnel` (`crates/agentgateway/src/proxy/gateway.rs`) is clean: it works from port 80 in the CONNECT authority.
- `HTTPProxy::proxy` (`crates/agentgateway/src/proxy/httpproxy.rs`) copying the record onto the request is the right thing to do, since logging, external authorization and identity all read it from there.
- `target_from_request` (`crates/agentgateway/src/proxy/httpproxy.rs`) is not at fault: 443 genuinely is the correct default for a request that really is https, and it behaves correctly on the scheme it is given.
- `resolve_dynamic_backend_target` (`crates/agentgateway/src/proxy/httpproxy.rs`) only follows its documented precedence; not at fault.

### Which requests are exposed, and which get away

Exposed are HTTP/1.1 origin-form requests whose Host carries no port, entering through a Connect bind that terminates TLS and routed to a dynamic backend that has no target expression. Those are the ones dialled on port 443.

- The 3128 traffic of observation 2 is safe because that bind terminates no TLS, so no `TLSConnectionInfo` exists anywhere beneath the inner connection; `normalize_uri` therefore picks http and `target_from_request` uses port 80.
- Observation 3 avoids the 503 because its Host spells out port 8080, and that is the port `target_from_request` takes. Its scheme is nevertheless https.
- Observation 4 avoids it because an absolute-form request line hands the URI both an authority and a scheme (http), so `normalize_uri` leaves the scheme untouched and `target_from_request` lands on port 80.
- The HTTP/2 traffic in observation 6 avoids the 503 because an HTTP/2 request supplies its own `:scheme` (http) and `:authority`, so its URI already has an authority; `normalize_uri` sets no scheme and the port works out to 80.

### Observation 5 -- the CEL rule

`request.scheme` is evaluated against the request URI's scheme after `normalize_uri` has done its work, so it reads https for every origin-form curl request coming through 8443. The cache.build.internal:8080 calls are included: their explicit port rescued them from the 443 dial, but their scheme is still https, so the `request.scheme == "http"` rule turned them down with 403. Via 3128 the scheme is http, and the rule let them through.

### Observation 6 -- the version downgrade

`HTTP::apply` in `crates/agentgateway/src/types/backend.rs` executes on every backend call, because `apply_backend_policies` in `crates/agentgateway/src/proxy/httpproxy.rs` invokes it with a default `HTTP` whenever no HTTP backend policy is configured. With no version pinned, `HTTP::apply` forces HTTP/1.1 if the request carries a `TLSConnectionInfo` -- that is why the HTTP/2 requests through 8443 land at the store as HTTP/1.1. With the record present it still keeps HTTP/2 for a gRPC content type, which is why the gRPC health client shows up as HTTP/2.0 on either port. Without a record, as through 3128, it sets no version at all, so the request's own HTTP/2 survives. What decides is the record's presence, not the ALPN it negotiated.

### Observation 7 -- the counter

`Gateway::proxy` in `crates/agentgateway/src/proxy/gateway.rs` stamps the downstream connection metric with protocol https whenever the stream carries a `TLSConnectionInfo`, and with http when it does not. Because of the `Extension::get` fall-through, every connection tunnelled via 8443 is counted as https on the internal bind.

### Why the restart was pointless

Nothing here is cached or persisted. `normalize_uri`, `HTTP::apply` and `Gateway::proxy` each decide afresh, per request or per connection, from that connection's TLS record -- so a restart simply reproduces the same answers.

### The colleague's patch

The premise collapses at its first step: nothing is copied at the hand-off; `Socket::from_upgraded` wraps the outer attributes and the outer record is reached through `Extension::get`. The approved patch would not stop the 503 responses, because `Extension::remove` in `crates/agentgateway/src/transport/stream.rs` on a wrapped extension deletes only from its own local layer, and that layer holds no TLS record; the outer one stays visible through `Extension::get`. Observations 1, 5, 6 and 7 would therefore all stand unchanged. The variant fares no better: writing a blank `TLSConnectionInfo` into the local layer still means a record is present, and `normalize_uri`, `HTTP::apply` and `Gateway::proxy` all test presence only -- so the outcome stays https, HTTP/1.1 and protocol https. Plainly stated: neither the approved patch nor the variant would alter observations 1, 5, 6 or 7.

If the TLS details really did vanish from the inner connection, the planned client-certificate checks would lose their input: `Gateway::proxy` derives the source context's identity (`source.identity`) from the record's `src_identity`, so authorization rules on the client certificate identity would see none. The same loss hits external authorization, where `peer_principal` in `crates/agentgateway/src/http/ext_authz.rs` takes the principal it sends from the record's `src_identity`.

### The sibling that already does it right

In `crates/agentgateway/src/proxy/httpproxy.rs`, `HTTPProxy::proxy`, when the request has an actor identity, sets `EgressRequestProtocol::Https` only if the selected listener's protocol is HTTPS and `EgressRequestProtocol::Http` otherwise. It never consults the TLS record. Whether TLS is re-originated is then decided by the dynamic backend branch out of that value.

### What an adequate correction needs

- Key the scheme on whether the listener that accepted the request terminated HTTPS -- that is, the `HTTPProxy`'s selected listener has protocol HTTPS -- and not on whether a TLS record is present.
- Cover the other two consumers of the same presence test as well: the HTTP version choice in `HTTP::apply` (`crates/agentgateway/src/types/backend.rs`) and the transport protocol label in `Gateway::proxy` (`crates/agentgateway/src/proxy/gateway.rs`). Patching `normalize_uri` alone is not enough.
- Leave the TLS record on the inner connection, so the client identity, external authorization and the access log's TLS fields keep working.
- A request accepted by an HTTPS listener -- including an inner bind that terminates TLS a second time -- must still come out https.