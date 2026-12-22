# Security Policy

## Support and Scope

Security fixes target the latest commit on `main`. Support covers this repository's image build,
startup and supervision scripts, proxy rules, address checks, backups, restores, notifications and tests.
Older images and deployment forks are outside this scope.

## Reporting

Use the repository's private GitHub Security Advisory form for suspected vulnerabilities.
Keep details out of public issues and pull requests. Exclude credentials, production identifiers,
personal data and raw logs from reports.

Include the commit or image digest, deployment model, reproduction steps, impact and minimal
redacted evidence. Prefer a disposable deployment. Test only systems and data you have permission to use.
Maintainers acknowledge complete reports, validate them and coordinate disclosure after a fix.

Report upstream Vaultwarden issues privately to that project as well. Follow each dependency's
security policy for issues in its code.

## Runtime Boundaries

The entrypoint starts as root to prepare the volume and mail configuration. It sets directories
under `/data` to `0700` and regular files to `0600`. Services run as `vaultwarden`.

Protect `/admin` and `/admin/*` with Cloudflare Access and set a strong, independent `ADMIN_TOKEN`.
Caddy requires a source in the [Cloudflare ranges](config/cloudflare_ips.caddy) and checks
`Cf-Access-Jwt-Assertion` for presence only. Cloudflare Access must authenticate users and enforce policy.
Caddy uses `CF-Connecting-IP` for Cloudflare traffic and `Fly-Client-IP` for direct Fly traffic.

The [Caddyfile](config/Caddyfile) defines response headers and access log filters. The filters
remove selected credential and forwarding headers, the referrer and query values. Paths and other
request metadata can remain. Restrict access to logs and to the mailbox that receives run logs.
