# Security policy

## Reporting a vulnerability

Please don't open a public issue. Report it privately through GitHub's
[private vulnerability reporting](https://github.com/thijsvandiessen/scraping-composers/security/advisories/new)
(the **Security** tab → **Report a vulnerability**). Include what is affected,
how to reproduce it, and what an attacker could do with it.

You'll get an answer within a week. Once a fix lands, the advisory is published
with credit to you, unless you'd rather stay anonymous.

## Scope

Only the latest `main` is supported; there are no release branches. In scope:
the APIs, the dashboard, the frontend, the CLI and the CI workflows. Out of
scope: the sites the scrapers read, and findings that need an attacker who
already controls a contributor's machine or the admin API key.
