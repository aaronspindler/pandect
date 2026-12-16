# Analysis on the Pandect host

Pandect runs [native extraction and metadata checks](analysis-extraction.md)
and deterministic analysis on the installation. These work with optional
external services off. Original files still use the installation's
[media backend](operations.md#private-cloudflare-r2-media-storage), which may
be remote. For offline storage and processing, see [air-gap mode](operations.md#air-gap-mode).

Model checks use [AI Gateway](analysis.md#external-ai-configuration) when
[external services](cases.md#external-ai-and-hosted-search) are on. Older local-model results
retain their recorded execution details.
