# Security

Harmonist holds your Bandcamp login cookies and can rewrite tags across your
whole library. It's built for one person on a private network, and is **not
safe to expose directly to the internet**.

## What's built in

- **Cross-site request protection.** Another website can't make your browser
  change anything in Harmonist.
- **Hostname checking**, once `allowed_hosts` is set (below).
- **An optional password**, for setups with nothing better (below).
- **Optional Tailscale PAM verification** for a single owner.

## Behind a reverse proxy

The recommended way to reach Harmonist from other machines is through a reverse
proxy with its own hostname, HTTPS, and a login. Caddy, nginx, Traefik and
Tailscale Serve are all options. If you already use Authelia or Authentik,
they can handle sign-in at the proxy. Native OpenID Connect (OIDC) support
in Harmonist is still a proposal.

## Tailscale PAM

With a [PAM HTTP service](https://tailscale.com/docs/privileged-access-management/how-to/access-http-service),
the browser signs in to Tailscale over HTTPS. No separate identity provider
is needed for Harmonist. There are two ways to use it.

- **Proxy only** leaves Harmonist's authentication off (the default). Everyone
  who reaches the backend has full control, including anyone who bypasses PAM.
- **Verified owner** also checks each request in Harmonist. Only the configured
  person's signed requests for this service get through. There's no second
  password. The verified name (or email if there's no name) appears in the
  page footer and under **Settings → Server**.

With owner verification, the browser can keep a private copy of artwork,
fonts, stylesheets and scripts. It checks with Harmonist through PAM before
reusing a file. A `304 Not Modified` in the access log means the browser
can reuse its copy without downloading the file again.

### Setting up the service

Create an **HTTP (Web App)** service in Tailscale or edit an existing one.
Select the connector that can reach Harmonist.

- **Upstream Hostname or IP**, **Port** and **Scheme** tell the connector
  how to reach Harmonist privately. If the service already works, keep
  these values. On a private Docker bridge, for example, a service named
  `harmonist` uses `harmonist`, `8000` and `HTTP` with no published port.
- **Host header** must match the hostname in the [PAM browser URL](https://tailscale.com/docs/privileged-access-management/how-to/access-http-service#verify-identity-headers).
  For `https://music-example.border0.io/`, enter `music-example.border0.io`.
  Leave out the scheme, port and path. The service's `ts.net` **Full domain**
  is a different name.

Limit the PAM HTTP grant to your account and this service. Check for broader
grants too. Keep the backend reachable only by the connector, even with
verification enabled. PAM signs the identity and request target but leaves
the body unsigned. Across hosts, use HTTPS with certificate verification
and restrict the backend port to the connector.

For proxy-only access, set [allowed_hosts](#limiting-the-hostnames-it-answers-to)
to the browser hostname and restart Harmonist. For verified access, continue
below.

### Verifying the owner

**The first person to complete setup becomes the library owner.** Only your
account should have access. The library stays offline until setup finishes.

1. **Stop Harmonist.** Find `harmonist.toml` in the [config folder](configuration.md#paths).
   In Docker, use the host folder mounted at `/config`. The whole folder
   must be writable and persist across restarts. Use one worker.
2. **Edit the file.** Keep your other settings. Use these exact lowercase
   sections, updating each in place if it already exists. Replace
   `music-example.border0.io` with your **Host header**.

   ```toml
   [server]
   allowed_hosts = ["music-example.border0.io"]

   [auth]
   mode = "tailscale_pam_setup"
   ```

   Omit `pam_owner_subject` entirely. Harmonist discovers it for you.
   Setup cannot replace an existing owner. Remove Basic credentials and
   `enabled = true`. Check for [environment overrides](configuration.md#auth).
3. **Start Harmonist.** At the default log level, look for
   `Tailscale PAM setup is waiting for the library owner` followed by
   `Application startup complete.` To check readiness without enrolling,
   open `https://music-example.border0.io/healthz` with your hostname
   and wait for `{"status":"ok"}`.
4. **Open the PAM home page** (e.g. `https://music-example.border0.io/`)
   in a browser with JavaScript enabled. Sign in if prompted. Wait for
   **Library owner saved. Reopen this page after Harmonist restarts.**
   The log says `Saved Tailscale PAM owner in harmonist.toml`. Harmonist
   saves `pam_owner_subject` and changes `mode` to `"tailscale_pam"` in
   one update, then stops.
5. **Wait for the restart.** Start Harmonist once if it stays stopped.
   Look for `Tailscale PAM owner verification enabled` and a new
   `Application startup complete.` Reload the home page. In **Settings →
   Server**, check for `tailscale_pam` under **Authentication mode** and
   your name or email under **Verified owner**.

For a [502 during startup](troubleshooting.md#502-bad-gateway-during-startup)
or a [failed sign-in](troubleshooting.md#tailscale-pam-refuses-access),
see troubleshooting.

### After setup

PAM controls session lifetime. After expiry, opening the service again lets
you sign in and retry. Harmonist keeps no login session. It requires a clock
within a minute of PAM's and rejects reused request IDs within that window
in the running server process. Run one worker. Restarting clears that memory.
If PAM changes the subject, access stops until the owner is verified again
and the configuration is updated.

Harmonist needs outbound HTTPS to [PAM's public signing keys](https://signing.border0.io/keys).
It reuses keys for up to five minutes. A new key ID can trigger an earlier
refresh, at most once every 30 seconds. During an outage only unexpired
cached keys work. See [troubleshooting](troubleshooting.md#tailscale-pam-refuses-access).

## Limiting the hostnames it answers to

By default Harmonist answers to any hostname. Once it's reachable from other
machines, `allowed_hosts` should list the names used to reach it. This blocks
[DNS rebinding](https://en.wikipedia.org/wiki/DNS_rebinding), where a malicious
website tricks your browser into talking to Harmonist.

```toml
[server]
allowed_hosts = ["harmonist.example.com", "nas.local"]
```

In Docker, the same list can go in `HARMONIST_ALLOWED_HOSTS=harmonist.example.com,nas.local`.
`localhost` and `127.0.0.1` always work, so health checks keep running. Harmonist
logs a warning at startup while this is left open on a network-facing address.

## Built-in password

Without a reverse proxy, Harmonist can ask for a username and password itself.
The password is stored as a hash, which this command generates:

```bash
docker exec -it harmonist python -m harmonist.web.security
```

The hash then goes in `harmonist.toml`, and takes effect after a restart:

```toml
[auth]
enabled = true
username = "alice"
password_hash = "pbkdf2_sha256$600000$...$..."
```

Without HTTPS the password crosses the network in plain text, so this is only
safe alongside HTTPS, from a proxy or a Tailscale tunnel.
