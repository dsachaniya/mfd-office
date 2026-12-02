"""RTA level 2: registrar mail that arrives on its own, imported without an upload.

Two ways in, one path after that:
- a provider webhook (POST /api/inbound/hooks/{provider}) for mail the agent forwards to the firm's
  own address `<slug>-<token>@INBOUND_DOMAIN` (app.integrations.inbound_providers verifies and unpacks it);
- IMAP polling of a mailbox the agent owns, every 15 minutes (`imap_poll`).

Both call `service.receive` (keep the raw MIME, one row per Message-ID per firm) and then
`service.process` (sender allowlist and SPF/DKIM verdict, forwarding confirmations, attachments →
stored_files → `pipeline.ingest_stored_file`). See `service` for the details.

This package's __init__ imports nothing, so the provider adapters may import `mime` without a cycle.
"""
