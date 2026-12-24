# Security policy

## Supported versions

Security fixes go into the latest version on `main`.

## Report a vulnerability

Report it privately through GitHub's [private vulnerability reporting](https://github.com/mprync/proof-harness/security/advisories/new). Do not open a public issue. Leave credentials and private data out of the report.

Include the version or commit, the operating system, the smallest example that shows the problem and what an attacker gains. You will get an acknowledgement, and the fix is coordinated with you before details are published.

## What Proof Harness trusts

Proof Harness runs programs. A manifest names commands, a scenario names servers, a plugin is a program, and `ph adopt` runs a product's own tests. All of them run with the permissions of the person who starts them. Prove only code, manifests and plugins that you trust.

- **It is not a sandbox.** Private folders, clocks and databases keep checks repeatable. They do not contain hostile code.
- **Databases.** A scenario creates and drops databases of its own on the server you name. Point it at a disposable server, never at one with real data.
- **The network.** Proof Harness sends no usage data. `ph plugin add` fetches what you ask for, and applications under proof can open any connection they like.
- **Hashes** in `proof.lock`, bundles and reports detect accidental change. They do not prove who made a file.
