# Security Policy

## Reporting a Vulnerability

Please report security vulnerabilities, accidental credential exposure, or probe/sanitizer flaws **privately** to:

- Email: **ops@rpcvitals.com**
- Security manifest: <https://rpcvitals.com/.well-known/security.txt>

Please **do not** open a public GitHub issue or pull request for security vulnerabilities or sensitive key material. We acknowledge reports within 72 hours and publish coordinated remediation notes once fixed.

## Scope & Safeguards

- Paid-tier API test keys are submitted privately to `submit@rpcvitals.com`, never committed to git, and never printed in logs or public evidence.
- All probe HTTP/WebSocket traffic enforces TLS 1.3 and strips credentials before writing any `.jsonl` artifact.
