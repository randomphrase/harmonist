# Security

Harmonist holds a real credential, the Bandcamp login cookies, and exposes
actions that change a whole library: syncing, tagging, forgetting albums,
erasing sidecars. It is designed for one person on a private network, usually
behind a reverse proxy that handles login.

The attacks worth defending against follow from that:

- **Accidental exposure.** Harmonist listens only on the local machine unless
  told otherwise. Docker defaults to all container interfaces so the bridge
  can reach it. Host-side port publishing controls which host addresses
  accept connections. A configured address must agree with the listener so
  a loopback setting cannot hide a network exposure warning.
- **Cross-site requests** from a malicious page open in a browser that can also
  reach Harmonist. Every request that changes anything must carry the header
  HTMX sends. A browser can't add that header to a cross-origin request without
  a CORS preflight, which Harmonist doesn't answer. The request's origin is also
  checked, as a second layer.
- **DNS rebinding**, where a hostile hostname is pointed at Harmonist's address.
  Only listed hostnames are answered, once a list is set. The list is open by
  default so a fresh install works, and a startup warning says so when Harmonist
  is listening on the network.

The built-in password is **defence in depth for users without a proxy**, not a
replacement for one. It's off by default, and meaningless without HTTPS.

Checking a password deliberately costs CPU time. Verification has its own
bounded capacity so a burst of requests leaves the event loop and health
checks available. A disconnected request releases its slot only when the
calculation finishes.

Multi-user access is out of scope: there is one library and one owner.

## Verified proxy identity

In a proxy-only installation the network boundary carries the entire access
decision. For [Tailscale PAM](https://tailscale.com/docs/privileged-access-management/how-to/access-http-service#verify-identity-headers),
signed requests also let Harmonist reject direct access to the backend.
Isolation still matters because the signature leaves the body unsigned.

The key set serves many services. A valid signature establishes who sent a
request, while the owner decision requires an exact provider, signed service
host and signed subject. The host scopes the subject to this deployment and
must agree with the browser for cross-site protection. PAM gives an example
subject but makes no promise of permanence across changes of account or
service. A changed subject therefore needs a new explicit choice. A name or
email can change or be reassigned and is suitable only for display. Even a
trusted proxy's ordinary identity headers cannot substitute for this proof.

Only PAM knows the owner's subject before the first visit. An explicit
setup mode lets the administrator delegate that initial choice to a PAM
grant limited to one person. Ordinary authentication with a missing subject
must still fail closed. A health check or link preview cannot make the
choice, so the write needs its own signed, same-origin browser request.
The subject comes from that request alone, never its unsigned body.

Keeping the library offline until a restart separates setup from normal
access. The mode and subject belong in one atomic file change so a failed
write cannot leave authentication half configured. A saved owner takes
precedence over a lingering setup request because a NAS can restart the
container with exactly the same environment.

The [upstream verifier](https://github.com/tailscale-dev/pam-recipes/blob/main/02-http-identity-headers/whoami/main.go)
binds the method, decoded path, raw query and selected headers. It leaves
session expiry outside the signature and sets no replay policy. PAM owns
session expiry. Harmonist requires fresh evidence on every request, including
HTMX and static files, because a local login session could outlive the grant.
The signed timestamp bounds how long a captured request can work. Remembering
signed request IDs for that window also prevents reuse within the running
process. A full replay cache must refuse new requests while all entries are
live. Eviction would make an earlier request reusable.

A PAM grant can expire while the browser still has a copy of an image.
The browser may keep artwork and static files privately, but it must
revalidate them through PAM before reuse. Even an immutable URL identifies
only the content and says nothing about current access. A successful check
can save the transfer of the file. Pages and API responses stay uncached.

Keys come only from the published signing endpoint. Bounding their lifetime
limits exposure to retired keys, including during outages. A shared refresh
interval permits rotation without letting arbitrary key IDs drive unbounded
network requests.
