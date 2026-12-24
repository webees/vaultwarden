# Security Policy

## Reporting

[Report a vulnerability privately](https://github.com/webees/vaultwarden/security/advisories/new). Do not post suspected vulnerabilities in public issues or PRs.

Include the affected commit or image digest, deployment model, impact and steps to reproduce.
Use synthetic data in your own disposable environment. Omit credentials, real hostnames,
personal data, Machine IDs and raw logs. For upstream issues, follow the upstream project's reporting policy too.

Maintainers acknowledge complete reports, verify the behavior and coordinate disclosure after a fix.

## Support and Scope

Fixes target the latest `main` commit. This policy covers this repository's build, runtime, proxy,
address checks, backups, restores, notifications and tests. It excludes older images and forks.

## Runtime Boundaries

### Request boundary

Fly terminates HTTPS and forwards HTTP to [Caddy](config/Caddyfile). Caddy checks the host against
`CADDY_DOMAINS` except on `/alive`. A passing probe confirms that route responds. Check public access
and [backup status](README.md#check-a-backup) separately.

**Protect both `/admin` and `/admin/*` with Cloudflare Access.** Restrict access to administrators.
Keep a strong, independent Vaultwarden `ADMIN_TOKEN`.

| Layer | Boundary on admin routes |
| --- | --- |
| Cloudflare Access | Authenticates the user and enforces the access policy at the edge. |
| Caddy | Checks the [source range](config/cloudflare_ips.caddy) and presence of `Cf-Access-Jwt-Assertion`. It does not validate the JWT signature or claims. |
| Vaultwarden | Checks `ADMIN_TOKEN` when you sign in to the admin page. |

Caddy trusts `CF-Connecting-IP` only from listed Cloudflare ranges and uses `Fly-Client-IP` for direct traffic.

### Configuration and secrets

**Saved settings override Fly secrets.** Check startup warnings for `admin_token`,
`signups_allowed` and `smtp_*`. Remove conflicting keys from `/data/config.json` and restart.
[Manual Signup](.github/workflows/manual_signup.yml) stops if it cannot confirm that the environment controls registration.

- Use ASCII DNS names or punycode. Keep credentials, queries and fragments out of URLs.
- Keep a copy of `RESTIC_PASSWORD` offline, separate from the repository. For rotation, use `restic key add`
  and verify that the new key opens the repository before updating the Fly secret.

### Files and logs

- **Startup.** The [entrypoint](scripts/container/entrypoint.sh) runs as root to prepare the volume and mail settings.
  It sets `/data` directories to `0700` and regular files to `0600`. Services run as `vaultwarden`.
- **Snapshots.** Restrict access to restored data. It can contain private keys and `config.json`.
- **Logs.** Caddy removes selected request headers, the referrer and query strings. Paths and other metadata can remain.
  Restrict access to logs and [maintenance email](README.md#operations-and-alerts).
