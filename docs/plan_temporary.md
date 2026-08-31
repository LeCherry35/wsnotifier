Expose the MCP server at wsdb.finmon.uk

 Context

 The MCP server runs in a second compose stack on the same droplet. finmon's nginx already
 owns :443, so it must do the routing — the other stack's Caddy can't also bind it.

 The cert question is answered: there's no certbot. docker-compose.yml:52-54 mounts
 ./nginx/certs; default.conf:17-18 reads origin.pem/origin.key. Per DEPLOY.md Step
 5.3 that's a Cloudflare Origin Certificate for finmon.uk, *.finmon.uk, Cloudflare
 proxied in Full (strict). The wildcard already covers wsdb.finmon.uk — no cert work.
 Automatic issuance, the one thing Caddy gave you, isn't needed.

 Chosen: nginx server block, shared external edge network, new wsdb.conf, no auth gate.
 Transport returns plain JSON, so the proxy config is vanilla.

 Step 0 — Check on the server first

 openssl x509 -in /root/opt/finmon/nginx/certs/origin.pem -noout -text \
   | grep -A1 "Subject Alternative Name"          # expect DNS:*.finmon.uk
 docker ps --format '{{.Names}}\t{{.Ports}}' | grep -iE 'mcp|caddy'

 If no wildcard: Cloudflare → SSL/TLS → Origin Server → Create Certificate for
 finmon.uk, *.finmon.uk, replace both files in nginx/certs/ (gitignored, server-only).

 Fill <MCP_SERVICE>, <MCP_PORT>, <MCP_DIR> from that output.

 Step 1 — nginx/conf.d/wsdb.conf (new)

 server {
     listen 80;
     server_name wsdb.finmon.uk;
     return 301 https://$host$request_uri;
 }

 server {
     listen 443 ssl;
     http2 on;
     server_name wsdb.finmon.uk;

     ssl_certificate     /etc/nginx/certs/origin.pem;
     ssl_certificate_key /etc/nginx/certs/origin.key;

     location / {
         # Resolve per-request: with a literal hostname nginx resolves at startup and
         # refuses to boot if the MCP container is down — taking finmon.uk with it.
         # A variable defers that, but then $request_uri must be appended explicitly.
         resolver 127.0.0.11 valid=10s ipv6=off;
         set $mcp http://<MCP_SERVICE>:<MCP_PORT>;
         proxy_pass $mcp$request_uri;

         proxy_set_header Host              $host;
         proxy_set_header X-Real-IP         $remote_addr;
         proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
         proxy_set_header X-Forwarded-Proto $scheme;
         proxy_read_timeout 3600s;
     }
 }

 Auto-included by the nginx image's conf.d/*.conf glob.

 Step 2 — docker-compose.yml (nginx service only)

   nginx:
     networks: [default, edge]      # naming any network disables the implicit default

 networks:                          # top-level, alongside `volumes:`
   edge:
     external: true

 Step 3 — MCP stack (<MCP_DIR>, outside this repo)

 - Same networks: [default, edge] + networks: {edge: {external: true}}.
 - Drop Caddy's ports: (or the service) — if it publishes 80/443 it's colliding with
   finmon-nginx today.
 - Don't publish the MCP port to the host; nginx reaches it over edge.

 Step 4 — Cloudflare DNS

 A record wsdb → droplet IPv4, Proxied. No firewall change; 443 is already open.

 Step 5 — Deploy

 docker network create edge
 cd /root/opt/finmon && git pull && docker compose up -d
 cd <MCP_DIR> && docker compose up -d

 Step 6 — Docs

 One row in DEPLOY.md's Infrastructure Overview table (wsdb.finmon.uk + edge network,
 docker network create edge as a prerequisite) and one line in CLAUDE.md's Deployment
 section. No VERSIONS.md entry — finmon's own behaviour doesn't change.

 Verification

 docker compose exec nginx nginx -t
 curl -sI http://wsdb.finmon.uk | head -1        # 301
 curl -sS https://wsdb.finmon.uk/ -H 'Content-Type: application/json' \
   -H 'Accept: application/json, text/event-stream' \
   -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilitie 
 s":{},"clientInfo":{"name":"curl","version":"1"}}}'
 curl -sI https://finmon.uk | head -1            # 200 — nothing broken

 # MCP stack down must not take finmon.uk down
 cd <MCP_DIR> && docker compose stop
 curl -sI https://finmon.uk | head -1            # 200 (not 502)
 docker compose start

 Then point a real MCP client at https://wsdb.finmon.uk.

 Caveat: Cloudflare's free plan caps requests at 100s — a slower tool call returns 524
 regardless of proxy_read_timeout.