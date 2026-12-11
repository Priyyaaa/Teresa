# Questions and answers

**Q: Which routine, taken on its own, is the earliest one that sets up the 503?**

A: `normalize_uri` in `crates/agentgateway/src/proxy/httpproxy.rs`. When it is handed a request that has no scheme, it writes the scheme https if the TLS connection record given to it is present, and http if that record is absent. It decides from whether a record exists, not from whether the listener that accepted the request terminated HTTPS. A plaintext HTTP/1.1 request that comes back in on the internal plain-HTTP bind from the 8443 tunnel still has the outer record underneath it, so it ends up labelled https.

**Q: Does it do that to every request?**

A: No. It only sets a scheme for a request whose URI has no authority. It removes the Host header, and in the no-authority case it moves the Host value into the URI authority; then, where the URI has a path and no scheme, it supplies the scheme. An HTTP/1.1 origin-form request with a Host header -- `GET /v1/ping`, `Host: artifacts.build.internal` -- is precisely that case.

**Q: Who hands it the record?**

A: `HTTPProxy::prepare_request` in `crates/agentgateway/src/proxy/httpproxy.rs`. It stores the request's `TLSConnectionInfo` in `log.tls_info` and passes that record to `normalize_uri`.

**Q: Is the record itself wrong?**

A: Not at all. It describes the connection accurately -- the bytes did come in inside TLS terminated on 8443. `normalize_uri` is simply the first routine that converts that correct input into a wrong result: a request asserting https while the internal listener speaks plain HTTP.

**Q: How did the record come to exist, and how does it reach the inner request?**

A: In order:

1. Noticing the Connect tunnel on a TLS bind, `Gateway::handle_tunnel` in `crates/agentgateway/src/proxy/gateway.rs` calls `Gateway::maybe_terminate_tls` ahead of serving the CONNECT. The termination finishes in `Socket::from_tls_with_identity` in `crates/agentgateway/src/transport/stream.rs`, which inserts a `TLSConnectionInfo` -- client identity, server name, negotiated ALPN -- into the outer connection's attributes.
2. `Gateway::terminate_connect_tunnel` in `crates/agentgateway/src/proxy/gateway.rs` copies the outer attributes, answers the CONNECT with 200, and selects the inner bind from the port in the CONNECT authority, which is 80; with nothing bound on 80 it falls back to the internal wildcard bind. It does not select port 443.
3. `Socket::from_upgraded` in `crates/agentgateway/src/transport/stream.rs` builds the inner connection's attributes with `Extension::wrap`, a new empty layer over the outer connection's attributes, and puts only a `TCPConnectionInfo` there, with the tunnel target as local address. It inserts no TLS record itself.
4. `Extension::get` in `crates/agentgateway/src/transport/stream.rs`, on a wrapped extension, searches its own layer and falls back to the wrapped outer attributes when the type is not present there -- which is how the outer `TLSConnectionInfo` is visible on the inner connection without being copied.
5. `Gateway::proxy_bind` dispatches the internal bind as an HTTP bind, and an HTTP bind is dispatched without a listener, so `Gateway::proxy` in `crates/agentgateway/src/proxy/gateway.rs` serves it with no selected listener (None) and builds the `HTTPProxy` on that empty listener.
6. `HTTPProxy::proxy` in `crates/agentgateway/src/proxy/httpproxy.rs` copies the `TLSConnectionInfo` from the connection's attributes onto the request's extensions with `Extension::copy`, which reads through `Extension::get`.
7. `HTTPProxy::prepare_request` passes it to `normalize_uri`, and the scheme becomes https.

**Q: And how does https become port 443?**

A: The backend is dynamic with no target expression and no in-process override, so `resolve_dynamic_backend_target` in `crates/agentgateway/src/proxy/httpproxy.rs` falls back to `target_from_request`. `target_from_request` in `crates/agentgateway/src/proxy/httpproxy.rs` takes the port from the request URI, and when the URI has no port it uses 443 for scheme https and 80 otherwise. So the target is artifacts.build.internal:443 -- the endpoint shown in the access log. Nothing listens there, the upstream call fails, and the gateway answers 503.

**Q: So is `target_from_request` to blame for the 443?**

A: No. 443 is the correct default port for a request whose scheme really is https, and the routine acts correctly on the scheme it is given. It is not at fault.

**Q: What about the other suspects?**

A: Cleared, each for its own reason. `Socket::from_upgraded` (`crates/agentgateway/src/transport/stream.rs`) copies nothing and sets the inner local address correctly. `Extension::wrap` and `Extension::get` (`crates/agentgateway/src/transport/stream.rs`) are not at fault: layering the outer attributes under the inner connection is exactly what lets the CONNECT headers and the client identity reach inner requests. `Gateway::terminate_connect_tunnel` (`crates/agentgateway/src/proxy/gateway.rs`) is not at fault, since it works from port 80 in the CONNECT authority. `HTTPProxy::proxy` (`crates/agentgateway/src/proxy/httpproxy.rs`) copying the record onto the request is correct, because logging, external authorization and identity read it from there. `resolve_dynamic_backend_target` (`crates/agentgateway/src/proxy/httpproxy.rs`) is not at fault: it only applies its documented precedence.

**Q: Which requests are actually exposed?**

A: HTTP/1.1 origin-form requests whose Host has no port, arriving through a Connect bind that terminates TLS, routed to a dynamic backend without a target expression. They are the ones dialled on port 443.

**Q: Why did the requests through 3128 not fail?**

A: Because that bind terminates no TLS, so no `TLSConnectionInfo` exists anywhere under the inner connection. `normalize_uri` therefore sets the scheme http, and that gives port 80.

**Q: Why did the cache.build.internal:8080 requests avoid the 503?**

A: Their Host carries the explicit port 8080, and `target_from_request` uses that port. Their scheme, however, is still https.

**Q: And the in-house uploader?**

A: Its request line holds the full URL, which gives the URI both an authority and the scheme http. `normalize_uri` therefore sets no scheme at all, and `target_from_request` uses port 80.

**Q: And the HTTP/2 clients in observation 6?**

A: They escape the 503 because an HTTP/2 request carries its own `:scheme` (http) and `:authority`, so its URI already has an authority. `normalize_uri` sets no scheme, and the port works out to 80.

**Q: Then why were requests through 8443 refused by the `request.scheme == "http"` rule (observation 5)?**

A: Because the CEL value `request.scheme` reads the request URI's scheme after `normalize_uri` has run, which is https for every origin-form curl request through 8443. The rule refused all of them with 403, including the cache.build.internal:8080 ones: their explicit port spared them the 443 dial, but their scheme is still https. Through 3128 the scheme is http, so there the rule allowed them.

**Q: What downgraded HTTP/2 to HTTP/1.1 (observation 6)?**

A: `HTTP::apply` in `crates/agentgateway/src/types/backend.rs`. It runs on every backend call, since `apply_backend_policies` in `crates/agentgateway/src/proxy/httpproxy.rs` hands it a default `HTTP` whenever no HTTP backend policy has been configured. With no version configured it forces HTTP/1.1 whenever the request carries a `TLSConnectionInfo`, which is why the HTTP/2 requests through 8443 arrive at the store as HTTP/1.1.

**Q: Then why did the gRPC health client stay on HTTP/2?**

A: Because when the record is present `HTTP::apply` still keeps HTTP/2 for a gRPC content type -- which is why that client shows up as HTTP/2.0 through either port. And with no TLS record at all, as through 3128, `HTTP::apply` sets no version, so the request's own HTTP/2 is kept. The decision rests on the record being present, not on the ALPN that was negotiated.

**Q: Why is the internal bind counting https connections (observation 7)?**

A: `Gateway::proxy` in `crates/agentgateway/src/proxy/gateway.rs` labels the downstream connection metric with protocol https whenever the stream has a `TLSConnectionInfo`, and with http otherwise. Thanks to the `Extension::get` fall-back, every connection tunnelled through 8443 is counted as https on the internal bind.

**Q: Why did restarting the gateway change nothing?**

A: Because nothing is cached or stored. `normalize_uri`, `HTTP::apply` and `Gateway::proxy` each decide afresh for every request, or every connection, from that connection's own TLS record -- so a restart simply reproduces the same results.

**Q: Will the approved patch stop the 503s?**

A: No. The reading behind it fails at its first step, since nothing is copied at the hand-off: `Socket::from_upgraded` wraps the outer attributes and the outer record is reached via `Extension::get`. And `Extension::remove` in `crates/agentgateway/src/transport/stream.rs`, on a wrapped extension, removes only from its own local layer, which contains no TLS record, so the outer record stays visible through `Extension::get`. To put it plainly: the approved patch would change nothing about observations 1, 5, 6 and 7.

**Q: Would the blank-entry variant help?**

A: No. Writing a blank `TLSConnectionInfo` into the local layer still means a record is present, and `normalize_uri`, `HTTP::apply` and `Gateway::proxy` test only for presence -- so the outcome remains https, HTTP/1.1 and protocol https. Neither the approved patch nor this variant would alter observations 1, 5, 6 or 7.

**Q: Would there be harm in actually stripping the TLS details from the inner connection?**

A: Yes. The planned client-identity checks would lose that identity, since `Gateway::proxy` derives the source context's identity (`source.identity`) from the record's `src_identity`; rules authorizing on the client certificate identity would be left with none. The external authorization service would lose it too: `peer_principal` in `crates/agentgateway/src/http/ext_authz.rs` reads the principal it sends from the record's `src_identity`.

**Q: Does anywhere in the code already get this distinction right?**

A: Yes. `HTTPProxy::proxy` in `crates/agentgateway/src/proxy/httpproxy.rs`, when a request has an actor identity, sets `EgressRequestProtocol::Https` only if the selected listener's protocol is HTTPS, and `EgressRequestProtocol::Http` otherwise; it does not consult the TLS record. The dynamic backend branch reads that value when it decides whether TLS should be re-originated.

**Q: What must a sufficient correction do?**

A: Four things. It must key the scheme on whether the listener that accepted the request terminated HTTPS -- the `HTTPProxy`'s selected listener has protocol HTTPS -- and not on whether a TLS record is present. It must also cover the other two readers of the same presence test, the HTTP version choice in `HTTP::apply` (`crates/agentgateway/src/types/backend.rs`) and the transport protocol label in `Gateway::proxy` (`crates/agentgateway/src/proxy/gateway.rs`), not only `normalize_uri`. It must keep the TLS record on the inner connection, so the client identity, external authorization and the access log's TLS fields keep working. And it must leave a request accepted by an HTTPS listener -- including an inner bind that terminates TLS again -- still https.