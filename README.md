# Pandect

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="ui/static/ui/brand/logo-ivory.png">
  <img src="ui/static/ui/brand/logo-oxblood.png" alt="Pandect logo" width="432">
</picture>

Pandect is an open-source, self-hostable investigation workspace. Organize
evidence in private cases, collaborate, and trace findings to their sources.

## What you can do

- Retain original documents, images, recordings, messages, and location records.
- Invite collaborators with viewer or editor access to each case.
- Organize people and vehicles, and explore recorded events in a chronology.

[Search one case](docs/cloudflare-search.md) for every literal match in its
saved text without AI credentials or a subscription. Configured external
services add related passages,
[model analysis](docs/analysis.md#use-external-ai), and
[cited Evidence chat](docs/analysis.md#evidence-chat). Case owners can
[turn external services off](docs/cases.md#external-ai-and-hosted-search).

Pandect is in active development. See the [roadmap](docs/evidence-analysis-roadmap.md)
for planned features.

## Get started

1. Start Pandect with Docker Compose using the [local setup guide](docs/development.md#first-run).
2. Open [localhost:8000](http://localhost:8000/), create an account, and verify
   your email using the link in the local web logs.
3. Choose **All cases → Create case**. New cases allow configured external
   services by default. Review
   [Case settings → External services](docs/cases.md#external-ai-and-hosted-search)
   before adding evidence.
4. Choose **Evidence → Add evidence** to
   [upload files, add a record, or import records](docs/evidence.md#investigator-workflow).

For hosted deployments, follow the [operations guide](docs/operations.md).

## Learn more

- [Documentation](docs/README.md)
- [Cases and collaboration](docs/cases.md)
- [Evidence collection](docs/evidence.md)
- [Supported analysis and limits](docs/analysis.md)

## Contribute and get help

[Report a bug or request a feature](https://github.com/aaronspindler/pandect/issues).
For contributions, read the [contributor guide](AGENTS.md) and
[validation guide](docs/validation.md), including the repository safeguards.
Keep investigation material, credentials, and private logs out of contributions.

Report vulnerabilities through the [security policy](SECURITY.md).

## License

Copyright (C) 2026 Aaron Spindler. Licensed under [AGPL-3.0-only](LICENSE).
The software license grants no rights to investigation data or uploaded evidence.

Bundled [Tabler icons](ui/static/ui/icons/LICENSE),
[Leaflet](geo/static/geo/vendor/leaflet/LICENSE), [htmx](ui/static/ui/vendor/htmx/LICENSE),
[Hubot Sans](marketing/static/marketing/fonts/hubot-sans-OFL.txt), and
[JetBrains Mono](marketing/static/marketing/fonts/jetbrains-mono-OFL.txt)
retain their own licenses.
