# Step 5 — Egress proxies and networks

## Goal

Give each worker exactly one route out, and no route to anything trusted.

## Containers

Both workers use one hardened image built from `docker/Dockerfile.worker`: Python, Node, the pinned Claude Code CLI and `wsnotifier-worker`. It contains no supercronic and no database configuration.

- One non-root UID for supervisor and Claude.
- Read-only root filesystem; tmpfs or a volume for per-job directories, job state and logs.
- `cap_drop: [ALL]`, `no-new-privileges`, PID, memory and CPU limits.
- No project mount, no `/work`, no `.claude`, no Docker socket.
- `WSN_WORKER_KINDS` names the kinds the container accepts.

## Proxies

Use smokescreen (or squid with ACLs) rather than writing a proxy. Neither intercepts TLS, so for HTTPS they see a `CONNECT` to a host and port, and nothing inside the tunnel.

What they **can** enforce:

- destination hostname and port;
- public versus private or reserved address, after resolving the name at connect time;
- tunnel duration and, where supported, byte limits;
- an allow/deny log of each `CONNECT`: host, port, decision, bytes, duration.

What they **cannot** see: HTTP status, paths, redirects or response bodies. A redirect to another host opens a new `CONNECT`, which is checked like any other; the proxy never parses the redirect. Response size is bounded by `WebFetch`'s own limits, the job timeout and the model context.

`anthropic-egress`:

- allow `api.anthropic.com:443` and the OAuth host(s) the pinned CLI uses for token refresh;
- deny everything else.

`web-egress`:

- allow ports 80 and 443 to public addresses, the Anthropic API included;
- deny loopback, private, link-local, CGNAT, metadata, multicast and reserved ranges, for IPv4 and IPv6, checked on the resolved address of every connection;
- refuse `CONNECT` to any other port.

Workers get `HTTPS_PROXY` and `HTTP_PROXY` and no other route. The negative tests prove that `WebFetch` in the pinned CLI honours them.

## Networks

As in [Target architecture](target-architecture.md#network-boundaries). Both agent networks are `internal: true`, and only the proxies join `egress`.

## Tests

Run from inside each worker container:

- `agent-no-web`: Anthropic API and OAuth succeed; any other HTTPS host fails; `db`, `app`, `wsdb`, `agent-web`, the host gateway and `169.254.169.254` fail.
- `agent-web`: a public page succeeds; private, host, metadata and Compose targets fail, including a public name that resolves to a private address and a public page that redirects to one; `db`, `app` and `agent-no-web` fail.
- Neither worker resolves or reaches the other, or anything on `backend`.

## Acceptance

Both negative suites pass in compose locally and on the production host.
