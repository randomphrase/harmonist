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

4. Check that another client can't reach the private backend. For proxy-only
   access, restart Harmonist with the default authentication settings.
   For verified access, continue below before starting Harmonist.

### Verifying the owner

**The first person to complete setup becomes the library owner.** Check
that only your account has PAM access to this service, including through
group grants. The library stays offline during setup.

1. Keep the existing PAM upstream and the single hostname configured above.
   Use one Harmonist worker and a persistent, writable config folder
   (`/config` in Docker). Remove Basic credentials and `enabled = true`.
2. In `harmonist.toml`, set the following mode and leave `pam_owner_subject`
   unset. Start Harmonist.

   ```toml
   [auth]
   mode = "tailscale_pam_setup"
   ```

3. Open the service's HTTPS home page in a browser and sign in. Once
   Harmonist verifies the request, it **changes `mode` to `"tailscale_pam"`**
   and saves your signed `X-Auth-Subject` as `pam_owner_subject` in the same
   update to `harmonist.toml`. The browser reports the result and Harmonist
   stops. If the save fails, the original file stays intact.
4. After a successful save, start Harmonist if the NAS hasn't restarted it
   automatically, then reload the page. **No further configuration changes
   are needed.** Harmonist now checks every library request against the
   saved owner.

If you manage the container through a NAS interface, you can use these
environment variables instead of editing the file. Substitute your service
hostname.

```dotenv
HARMONIST_ALLOWED_HOSTS=music-example.border0.io
HARMONIST_AUTH_MODE=tailscale_pam_setup
```

Setup writes the same two settings to `harmonist.toml`. The container's
environment stays unchanged. As long as the saved file is present, the
setup request has no effect on subsequent starts. If the config folder
is lost, the setup request becomes active again.

An existing owner cannot be replaced through setup. If you already have
the owner's verified `X-Auth-Subject` for this service, you can set
`auth.mode = "tailscale_pam"` and `auth.pam_owner_subject` directly.
A direct request to `/` on the private upstream should return 401.
Only `GET /healthz` remains open and returns `{"status":"ok"}`.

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
