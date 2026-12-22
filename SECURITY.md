# Security policy

## Reporting a vulnerability

Please report security problems privately through GitHub: open this repository's **Security** tab and choose **Report a vulnerability** ([direct link](https://github.com/ry-ops/k3s-mcp-server/security/advisories/new)). Please don't open a public issue for anything that could be abused.

Helpful to include: what you found, how to reproduce it, the version or commit you tested, and what an attacker could do with it.

You can expect an acknowledgement within a few days. Once a fix ships you'll be credited in the advisory, unless you'd rather not be.

## Supported versions

Only the latest release (or the `main` branch, for projects without releases) gets security fixes.

## How this repository protects itself

- `main` is a protected branch: it can't be force-pushed or deleted.
- Workflows run with read-only tokens by default, and their actions are pinned to full commit SHAs and kept current by Dependabot.
- Secret scanning with push protection, Dependabot alerts and security updates, and code scanning are on.
