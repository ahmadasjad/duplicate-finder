# Security Policy

## Supported Versions

Security updates are applied to the latest release and the `master` branch:

| Version | Supported          |
| ------- | ------------------ |
| 0.1.x   | :white_check_mark: |
| < 0.1   | :x:                |

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues.**

Instead, please report them privately using GitHub's Private Vulnerability Reporting:

1. Navigate to the **Security** tab of this repository: `https://github.com/ahmadasjad/duplicate-finder/security`
2. Click **Report a vulnerability** (or go directly to `https://github.com/ahmadasjad/duplicate-finder/security/advisories/new`).
3. Provide a clear description of the issue and steps to reproduce it.

### What to Include in Your Report

To help us investigate and resolve the issue quickly, please include as much of the following as possible:

- Type of vulnerability (e.g., XSS, path traversal, credential exposure, dependency issue)
- Affected file(s), component(s), or configuration
- Step-by-step reproduction instructions or a proof-of-concept
- Potential impact and any suggested remediation

### Response Timeline

- **Acknowledgment:** We aim to acknowledge receipt of your report within **72 hours**.
- **Assessment & Updates:** We will evaluate the report, confirm the scope, and keep you updated on progress toward a fix.
- **Disclosure:** Please allow reasonable time to investigate and release a patch before disclosing the vulnerability publicly.

## Security Best Practices for Users

- **Network Exposure:** By default, Streamlit is intended for local use. Avoid exposing port `8501` directly to untrusted networks without authentication and TLS termination (e.g., via a reverse proxy).
- **Credentials & Tokens:** Keep `.env`, `.local/credentials.json`, `.local/token.json`, and `.local/.cache/` private and never commit them to version control.
- **Docker Mounts:** Keep host volume mounts read-only (`:ro`) when scanning if you do not intend for the container to modify or delete host files.
