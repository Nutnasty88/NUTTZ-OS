# NUTTZ-OS

**A local-first software platform for structured work, local AI and practical reporting.**

Python · FastAPI · SQLite · React · Ollama

[Development branch](https://github.com/Nutnasty88/NUTTZ-OS/tree/v2-foundation) · [Project case study](https://github.com/Nutnasty88/jasonschlagel/blob/main/projects/NUTTZ-OS.md) · [Technical portfolio](https://github.com/Nutnasty88/jasonschlagel)

> Independent development project. Not a production-supported service.

## Overview

NUTTZ-OS is a locally hosted software project developed by **Jason Schlagel (Nutnasty88)**. The project combines a web dashboard, structured task records, local-model integration and report generation. Its development emphasizes reliability, human review, bounded execution and reproducible validation.

## Engineering focus

| Area | Focus |
| --- | --- |
| Backend | Python services, FastAPI interfaces and SQLite state |
| Frontend | React dashboard and clear workflow status |
| Local AI | Local model integration rather than reliance on hosted model providers |
| Reliability | Transactional consistency, process lifecycle safeguards and recovery audit records |
| Review | Explicit approval boundaries and evidence-based reporting |
| Quality assurance | Regression testing and documented development checkpoints |

## Repository navigation

| Branch | Purpose |
| --- | --- |
| [main](https://github.com/Nutnasty88/NUTTZ-OS/tree/main) | Original dashboard foundation and repository entry point |
| [v2-foundation](https://github.com/Nutnasty88/NUTTZ-OS/tree/v2-foundation) | Ongoing development; contains the more recent engineering work |

Development status differs between branches. Do not assume a feature from the development branch is available on main.

## Architecture

```mermaid
flowchart LR
    A[React dashboard] --> B[Local FastAPI interface]
    B --> C[Structured records and SQLite state]
    B --> D[Local AI integration]
    C --> E[Status and evidence views]
    E --> A
```

Conceptual architecture; exact capabilities vary by branch.

## Getting started

**[Read the detailed local development and verification walkthrough](GETTING_STARTED.md).** It covers the reviewed public snapshot, dependencies, the backend regression suite, frontend build, local preview, health verification, and troubleshooting.

## Verified public CI evidence

[GitHub Actions run #84](https://github.com/Nutnasty88/NUTTZ-OS/actions/runs/38364566741) completed successfully on October 13, 2026 for development commit [f4cc7a5](https://github.com/Nutnasty88/NUTTZ-OS/commit/f4cc7a5471c24e7ff1c7c937dc3756baa1382ca2). Its test job recorded **341 passed, 2 warnings in 6.31 seconds**.

![Public CI run status: success](ci-status.jpg)

![Public CI test result: 341 passed, 2 warnings](ci-regression.jpg)

These are screenshots of actual public CI evidence, not of the running dashboard. A verified local dashboard capture is still needed.

## Evidence and limitations

A prior December 2026 local test run recorded 478 passing backend tests; this is a recorded checkpoint, not a new CI result or a claim of complete security. See the [portfolio case study](https://github.com/Nutnasty88/jasonschlagel/blob/main/projects/NUTTZ-OS.md) for context.

The project is under active development. It has not undergone independent production assurance. Local tests and version-control review are used to assess changes.

## Related work

- [SPOT GraphQL Security Lab](https://github.com/Nutnasty88/SPOT-GraphQL-Security-Lab) — local defensive API security education and regression testing.
- [HAT TRICKS case study](https://github.com/Nutnasty88/jasonschlagel/blob/main/projects/HAT-TRICKS.md) — local-first research documentation and evidence organization.
- [Jason Schlagel's technical portfolio](https://github.com/Nutnasty88/jasonschlagel)

## License

The [LICENSE](LICENSE) file is currently an empty placeholder; no license terms are specified here.
