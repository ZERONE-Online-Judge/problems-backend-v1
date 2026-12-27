# Optional shared language service

This source change does not provision a VM or change the running service.
`LSP_ENABLED` defaults to false. Once the separate language-service gateway is
provisioned and its language profiles are validated, configure these **unprefixed**
environment settings:

- `LSP_ENABLED=true`
- `LSP_SIGNING_KEY`: a random, dedicated secret of at least 32 bytes, shared only
  with the gateway's `problems` issuer verifier. It must differ from SSO, judge,
  Editor bridge and administrator credentials, and from Contest's LSP key.
- `LSP_WS_URL`: the fixed full WebSocket URL, for example
  `wss://lsp.zoj.kr/lsp/ws`. Production requires HTTPS/WSS and forbids credentials,
  query tokens and fragments.

`PROBLEMS_SITE_ORIGIN` supplies the fixed browser Origin. The frontend CSP must
allow only the approved gateway origin before `VITE_LSP_ENABLED` is enabled.
The browser connects directly to that gateway; the Problems API never proxies
typing events or starts a language server.

Analysis requires an active judge profile supported by `zoj_lsp_auth` 1.1.0.
Unsupported profiles do not affect ordinary editing, drafts or submission.

`POST /api/auth/general/problems-template-lsp` handles account templates.
Both the web proxy and the blue-green edge must allow this exact route through
the identity proxy. The general `/problems-api/` proxy strips cookies. Each
request checks the Problems Origin, shared SSO session and matching
`X-ZOJ-Account` before issuing a template-only lease. It takes the same JSON
selector as the problem endpoint and grants no access to problem submissions.

`POST /api/problems/{problem_id}/language-service/session` (browser route
`/problems-api/problems/{problem_id}/language-service/session`) accepts at most
2 KiB of JSON containing only `profileId` and an optional 32-lowercase-hex
`sessionId`. It requires a currently valid Problems bearer identity and exact
Origin. Only approved, editable/judgeable public problems and their allowed active
language profiles can issue a ticket. Every renewal rechecks identity, visibility
and language permissions; source text is not part of this request.

The raw response contains a 30-second signed connection ticket, generated document
URI, approved gateway URL, 60-second authorization lease and 30-second renewal
hint. The gateway enforces the actual remaining lease. Send the ticket in the
WebSocket's first authentication message, not in its URL. Disabled/unavailable LSP
must preserve ordinary editing, drafts and submission.

Both Problems and Contest install the identical deterministic `zoj_lsp_auth`
wheel built from the common Core source; the ticket implementation is not copied
between services. No DB migration, queue mutation or judge resource change is
needed for this ticket issuer.
