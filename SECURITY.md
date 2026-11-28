# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `1.0.x` | Yes |

## Security Model & Best Practices

MCPOrchestrator is designed as a **localhost-only** orchestration service (`127.0.0.1:18421`):

- **Do not expose the backend publicly** without a reverse proxy, TLS, and authentication.
- Enable `MCPORCH_API_TOKEN` when running on shared workstations so local processes cannot access `/tasks`, `/agent/*`, or `/bridge/*` without `X-DevPilot-Token` / `Authorization: Bearer`.
- Keep `backend/*.sqlite3` and extension `lease_token` values private; never commit database files or tokens.
- The browser extension only injects prompts into `https://chatgpt.com/` when a tab is visible and its composer is empty, and never bypasses CAPTCHAs, authentication, or security prompts.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, report security issues privately through GitHub's **Security Advisories** ("Report a vulnerability" on the repository's **Security** tab) with:
- A clear description of the vulnerability and affected component
- Steps to reproduce or a minimal proof of concept
- Any suggested remediation

We will acknowledge receipt and work on a fix promptly.
