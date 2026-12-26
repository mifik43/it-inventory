# Security operations

This repository is application source, not a certified information system. Use a
separate test environment and test database for security checks.

## Deployment

- Use HTTPS and a correct PUBLIC_ORIGIN, secure cookies, a distinct long SECRET_KEY,
  and dedicated credentials for PostgreSQL, the password vault and integrations.
- Never store operational .env files, database exports, TLS keys, or logs in Git.
  The runtime environment and the database must be backed up outside the checkout.
- Review SQL migrations, make a verified backup, then deploy the tested release.
  The server-side session registry introduced in December 2026 invalidates existing
  browser sessions; users must sign in again and renew optional chat push subscriptions.
- Keep the remote-access gateway restricted to intended networks and enforce known
  SSH server keys. The legacy inventory collector does not accept unknown host keys
  or retry with an insecure password transport.
- The publication center is supported; the unused legacy Twitter/Instagram scheduler
  is not part of the production runtime.

## Dependencies

Run `python -m pip check` and independently audit the installed versions with a
current dependency auditor (for example, pip-audit with OSV). Investigate advisories
rather than assuming the absence of findings proves security.

On 2026-12-26, the upgraded test environment reported one unpatched advisory:
[CVE-2026-137940](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9), affecting
Pillow ImageMath integer arithmetic. The application does not invoke ImageMath,
and image preview decoding is restricted to their allowed formats. Recheck
upstream for a patched release; the advisory remains open until then.

## Verification

Run the SQLite and isolated PostgreSQL test suite, the browser checks, and Docker
smoke tests in CI. Review administrator delegation, organization/document isolation,
session revocation, chat authorization, export and uploads after changes to these
areas. Never run destructive test migrations against a live database.

Regulatory compliance depends on the deployed environment, data, threat model,
operator obligations and organizational measures. Source-code tests alone do not
establish compliance or substitute for independent assessment.

## Supported entry points

Use `app:app` through the authenticated IT Inventory application. The obsolete
`app_backup.py` and standalone KKM runner/factory are disabled. The standalone
KKM modules are excluded from the runtime image. The integrated `/kkm/` remains
available through the normal permission and session checks.

## Network scanning

Only organization-approved, active canonical RFC1918 IPv4 ranges of at most
256 addresses (prefix /24–/32) are accepted. Users may scan existing approved
ranges with the appropriate scanning permission; registering or re-enabling
ranges requires the separate whitelist permission. Old invalid entries remain
visible to authorized administrators but cannot authorize scans. Guacamole
has its own approved remote-access policy. The integrated KKM event stream
revalidates each event and idle heartbeat against the live login session.

### Automated dependency and image checks

The CI pipeline audits the runtime lock/constraints and resolved Python dependencies
with pip-audit on pull requests, main pushes and a weekly schedule. New findings are
blocking, including unpatched Python advisories; the only scoped temporary exception
is Pillow 13.0.0 / GHSA-rr9w-vmjp-9cg9 while no upstream fix exists (the application
does not use ImageMath). Any fix becoming available invalidates that exception.
The built Inventory application image also receives a Trivy OS package scan. All
high/critical findings with vendor fixes are blocking; unpatched high/critical OS
findings are reported in job logs, not silently ignored. Scanner errors, missing
or partial reports stop the check. The image scan covers the actual application
image, not independent Guacamole, database or reverse-proxy images, which must be
maintained separately. Review vulnerability reports after any base image update.
