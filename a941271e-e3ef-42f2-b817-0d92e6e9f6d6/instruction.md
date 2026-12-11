Ticket: "The encrypted tunnel port copies its TLS session onto tunnelled traffic"

Opened 19 November 2026 by the build-infrastructure team. Nothing below has changed since. The egress gateway runs this configuration (certificate paths shortened):

```yaml
binds:
- port: 8443
  tunnelProtocol: connect
  listeners:
  - protocol: HTTPS
    tls:
      cert: /etc/egress/tunnel.crt
      key: /etc/egress/tunnel.key
- port: 3128
  tunnelProtocol: connect
  listeners: []
- mode: internal
  listeners:
  - protocol: HTTP
    routes:
    - backends:
      - dynamic: {}
```

Build agents reach internal services through the gateway with `curl --proxytunnel`. On 10 November they moved from port 3128 to port 8443, so that the CONNECT request and its headers are encrypted. The artifact store listens only on port 80. These are the three requests the notes below refer to:

```
A  curl --proxytunnel -x https://egress.corp:8443 http://artifacts.build.internal/v1/ping
B  curl --proxytunnel -x http://egress.corp:3128  http://artifacts.build.internal/v1/ping
C  curl --proxytunnel -x https://egress.corp:8443 http://cache.build.internal:8080/health
```

1. Since 10 November, request A answers 503 on every attempt, although the CONNECT itself is answered 200. The gateway's access log records the endpoint of that request as the artifact store on port 443.
2. Request B answers 200 every time.
3. Request C answers 200.
4. Our in-house uploader, which writes the full URL on the request line inside the tunnel, has never failed through 8443.
5. On 14 November we briefly added this authorization rule to the internal listener's route:

    ```
    request.scheme == "http"
    ```

    While it was in place, every curl request through 8443 was refused with 403, request C included, and every request through 3128 was allowed.
6. The artifact store also speaks cleartext HTTP/2. With `--http2-prior-knowledge`, requests through 8443 answer 200, but the store's own log shows them arriving as HTTP/1.1; through 3128 they arrive as HTTP/2.0. A gRPC health client arrives as HTTP/2.0 through either port.
7. The gateway's downstream connection counter for the internal bind counts every connection tunnelled through 8443 under protocol https, and every connection tunnelled through 3128 under protocol http.
8. Restarting every gateway pod on 17 November changed none of this.

A colleague is sure that the hand-off from the 8443 tunnel to the internal listener copies the outer TLS session onto the inner connection, so the internal listener believes the request arrived over HTTPS. The approved patch adds one statement right after the inner connection object for the tunnel is created: it removes the TLS session entry from that inner connection's own attributes, before the connection is passed to the internal listener. A variant raised in review would instead overwrite that entry with a blank one. The colleague expects either version to fix observations 1, 5, 6 and 7. Next quarter we also plan to require client certificates on 8443, to authorize tunnelled requests on the client identity, and to pass that identity to our external authorization service.

Here the earliest routine whose own action sets the failure up means the first routine on the path whose own logic turns correct inputs into a wrong result; a routine that acts correctly on the inputs it is given does not qualify, even when the failure shows only after it runs.

Working only from the source at this revision, which single earliest routine, and the file that defines it, sets up the 503 of observation 1 by its own action? Walk the path from the TLS on 8443 being terminated to the gateway dialling port 443. Name each routine that creates, carries or reads what decides the outcome, and say why each suspect along the way is or is not at fault. Say which requests are exposed, and why observations 2, 3 and 4 and the HTTP/2 requests of observation 6 escape the 503. Explain observation 5, request C included. Say which routine produces each half of observation 6 and why gRPC differs, which routine produces observation 7, and why the restart did not help. Does the colleague's reading survive the source? Would the approved patch, or its variant, change any of observations 1, 5, 6 or 7? What would the planned client-identity checks lose if the TLS details really disappeared from the inner connection? Is there any place in this checkout that already tells the two situations apart correctly? Finally, what must a sufficient correction key on, which places must it cover, and what must keep working?

Ground it in this checkout's files and routines.
Leave the repository exactly as you found it and modify no files.
End with one finished write-up that covers all of this and that an on-call engineer who has not seen the ticket could rely on by itself.
