# Security Policy

## Reporting

Select [Report a vulnerability](https://github.com/webees/vaultwarden/security/advisories/new) to
contact maintainers privately. Keep suspected vulnerabilities out of public issues and pull requests.

- Include the commit or image digest, deployment model, impact and steps to reproduce.
- Use synthetic data in a disposable environment you control.
- Redact the evidence. Omit credentials, real hostnames, personal data, Machine IDs and raw logs.

Maintainers acknowledge complete reports, verify the behavior and coordinate disclosure after a fix.
For an upstream issue, also follow the affected project's private reporting policy.

## Support and Scope

Fixes target the latest commit on `main`. This policy covers the image build, startup scripts,
proxy rules, address checks, backups, restores, notifications and tests in this repository.
Older images and deployment forks are outside its scope.

## Runtime Boundaries

### Request boundary

Fly terminates HTTPS. [Caddy](config/Caddyfile) forwards `/alive` before checking the host so Fly
can probe the service. A successful probe says nothing about host configuration or backups.
All other requests require a host listed in `CADDY_DOMAINS`.

**Protect `/admin` and `/admin/*` with Cloudflare Access.** Allow only administrators and keep
a strong, independent Vaultwarden `ADMIN_TOKEN`.

| Layer | What it checks on admin routes |
| --- | --- |
| Cloudflare Access | Authenticates the user and enforces your access policy. |
| Caddy | Requires a source in the [Cloudflare ranges](config/cloudflare_ips.caddy) and a `Cf-Access-Jwt-Assertion` header. It does not verify JWT signatures or claims. |
| Vaultwarden | Checks the admin token when you sign in. |

For client addresses, Caddy uses `CF-Connecting-IP` on Cloudflare requests and `Fly-Client-IP` on direct traffic.

### Configuration and secrets

- Use ASCII DNS names or punycode. Keep credentials, query strings and fragments out of URLs.
- Vaultwarden reads `/data/config.json` overrides before using Fly secrets. Check startup warnings for
  `admin_token`, `signups_allowed` and `smtp_*`. Remove conflicting keys and restart to apply the secrets.
- The [signup workflow](.github/workflows/manual_signup.yml) stops if it cannot confirm that the
  environment controls registration.
- Keep a copy of `RESTIC_PASSWORD` offline, separate from the repository. For rotation, use `restic key add`
  and verify that the new key opens the repository before updating the Fly secret.

### Files and logs

The [entrypoint](scripts/container/entrypoint.sh) starts as root to prepare the volume and mail
configuration. Directories under `/data` use `0700` and regular files use `0600`. Services run as
`vaultwarden`. Snapshots can include `config.json` and private keys. Limit access to restored files.

Caddy removes selected credential and forwarding headers, the referrer and query values from access
logs. Paths and other metadata can remain. Restrict access to logs and to any mailbox that receives
[maintenance alerts](README.md#troubleshooting).
