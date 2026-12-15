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
  password. The name in the header comes from the verified request, with the
  verified email as a fallback.

### Setting up the service

1. On a dedicated machine with the connector, publish Docker's port as
   `127.0.0.1:8000:8000` and use `http://127.0.0.1:8000` as the upstream.
   Other local processes can also reach loopback. For separate containers, a
   private Docker network shared only by the connector and Harmonist needs no
   published port. Across machines, use HTTPS with certificate verification
   and restrict the backend firewall to the connector. Keep this isolation
   in both modes. The signature doesn't cover the request body.
2. Create an HTTP (Web App) service using that connector. Restrict the PAM
   HTTP grant to the owner and this service. Check for broader grants that
   also apply.
3. Set the connector's **Host header** explicitly to the hostname in the
   browser's HTTPS URL, for example `music-example.border0.io`. Use the same
   name in `harmonist.toml`, without a scheme, path or port. The upstream
   address can be different. The signed host and the browser's Origin or
   Referer need to agree. Leave the path, query and identity headers intact.

   ```toml
   [server]
   allowed_hosts = ["music-example.border0.io"]
   ```

4. Restart Harmonist. With the default authentication settings, this gives
   proxy-only access. Check that the private backend can't be reached from
   another client. For a first test, demo mode with a separate config folder
   lets you save a setting and check it survives a reload without touching
   the library.

### Verifying the owner

1. Obtain the owner's exact `X-Auth-Subject` from a **verified** request through
   this service. One way is to temporarily point the isolated upstream at
   Tailscale's [whoami example](https://github.com/tailscale-dev/pam-recipes/tree/main/02-http-identity-headers).
   Sign in as the owner and check that the signature verifies and the signed
   email is yours. Copy the subject from the signed fields. Keep the full
   request private. Restore the Harmonist upstream.
2. Keep the single exact hostname above. Remove any Basic credentials and
   `enabled = true` from the config and environment. Add the following,
   replacing the example subject, and restart.

   ```toml
   [auth]
   mode = "tailscale_pam"
   pam_owner_subject = "1234abcd-56ef-78ab-1111-abcd1234efab"
   ```

3. Check that the owner's browser can load pages and save a change in the
   demo. A direct request to `/` on the private upstream should now return
   401. Only `GET /healthz` remains open and returns `{"status":"ok"}`.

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
