# Review a public Telegram channel export

Use this pilot for a channel you are allowed to document. For a single
screenshot, excerpt or PDF, use [Public profile or post](evidence.md#public-profiles-and-posts).
A Telegram post stays part of its original document. It never becomes a
private conversation, a verified account or a message sent by a case person.

## Before uploading

Check the [Telegram terms](https://telegram.org/tos) and
[content licensing restrictions](https://telegram.org/tos/content-licensing),
the source owner's permission and your authority to retain and share **every
field in the file**. Public visibility alone grants no permission. Stop if
rights are uncertain, the material is private or the granted use excludes any
processing or retention that would apply here. Do not use this workflow to
collect from Telegram or supply content to an AI service.

The importer needs local file storage and no external document processing or
hosted search destination for this case. Check the processing notice. Ask the
owner to [disable external services](cases.md#external-ai-and-hosted-search)
if necessary. To keep the installation offline use
[air-gap mode](operations.md#air-gap-mode). The original goes through normal
Document intake, including duplicate checks and local processing. Changing
storage, enabling search or reprocessing later can affect retained evidence.
Review permission again before doing so. If [request history](request-activity.md)
is enabled, installation superusers may see uploaded bytes, even after a
rejected import or case deletion.

## Retain the original

1. As an owner or editor, open **Add evidence → Import records → Telegram
   channel export**. Choose one authorized Telegram Desktop single-channel
   `result.json`. Do not submit an account archive, group, private chat,
   folder, media collection or HTML page.
2. Supply a title, the public channel or post address and the actual collection
   time in the timezone shown. Use `https://t.me/ChannelName` or a public post
   such as `https://t.me/ChannelName/21`. The optional `/s/` preview prefix
   is accepted. Omit parameters and fragments. Pandect never opens the URL
   and cannot verify that a name belonged to that channel.
3. Confirm permission and choose **Retain and review**. This keeps the entire
   JSON as one original before you decide which posts to link. Review any
   [duplicate warning](evidence.md#duplicate-checks) before retaining another
   copy. An interruption after saving leaves the document in **Evidence**.
   Check there before resubmitting.

Reopen **Info → Public material at intake → Review Telegram channel** on a
retained public document with a matching address and `.json` filename.
The link is a format hint. Pandect checks the file and its checksum on
review. For documents retained through ordinary public intake, the usual
private storage and processing settings apply, including remote storage where
configured. An unsupported file stays unchanged. For a busy preview try
again shortly. If verification fails, check the stored original.

## Read a post and record a decision

Browse 25 entries per page in file order. Expand **Sources and date coverage**
for the reported address, collection time, earliest and latest known
publication times and undated count. Check the displayed sender, signature,
reply, forward and edit details on an entry. **Original JSON** shows its
source text, zero-based JSON pointer and the document checksum. Entry 1 is
`/messages/0`. Download the original for its exact bytes and surrounding
context. Treat sender names, identifiers, signatures and service notices about
name changes as observations. On service notices, read the actor and the
sender separately. Each has its own displayed identifier.

Media paths and omission notices remain text. Pandect never follows them.
Retain permitted referenced files separately through **Public profile or
post**. Up to ten active files in this case with a matching filename and
exact `https://t.me/ChannelName/21` post address are suggested, newest first.
Check their contents and dates yourself. A match cannot establish that the
bytes came from that post.

Owners and editors can relate a post to one case person or leave it unlinked.
Inspect the source, give a reason, confirm the check and **Save decision**.
Only posts with text or a media reference qualify. An interrupted draft is
unsaved. If another review or a change to the people list intervenes, check
the current details and confirm again. A correction adds a dated decision
with its reviewer. Earlier links remain visible on the person and prevent
deleting that person while the source survives. Viewers and reviewers of
archived originals can inspect history. Restore the source before adding a
decision. Case transfer includes the original and decisions and requires
support for this format on the receiving installation. The receiver checks
that decision numbers are consecutive and that their times follow the
original, any linked person and the preceding decision. If a record is ahead
of the server clock, Pandect keeps it unchanged and prevents a new decision.
Ask the operator to check the clock and retry when the times agree.
Confirmed permanent
[deletion of the original](evidence.md#permanent-deletion) removes its decisions.

## Compare two captures

Choose another retained public JSON document from the 50 most recent
candidates or open an older document first. The channel IDs must agree.
Review the other entry beside each unique post ID, then **Switch files** to
see posts present only in the second file. **Same** and **Different** compare
decoded message fields, including metadata. Key order and JSON whitespace
do not matter. The reader compares decimal values without rounding. Repeated
IDs stay separate by entry position. Each export has its own evidence,
attribution and decisions. A difference alone cannot date
an edit. An absence cannot establish removal.

## Coverage decision

In a synthetic Ontario ferry notice for 2 January 2025, one screenshot could
show the pier at collection. Two exports retained the same channel and post
IDs, the change from Pier 2 to Pier 4, an edit time, a reply and a forwarded
credit. The second title and address could be compared without inferring who
operated either account. An empty selection gave no posts. A missing notice,
a repeated ID, a missing photo and a renamed channel each left different
uncertainties. Keep the supplied-file pilot for this question. It has no
Telegram credentials, provider requests, provider quota or live freshness.

- The supported [Telegram Desktop schema](https://core.telegram.org/import-export)
  is one UTF-8 JSON object with exactly `id`, `name`, `type` set to
  `public_channel` and a `messages` array. Limit each file to 512 KiB and
  500 entries. Use a smaller permitted export if necessary. Preserve the
  original unchanged. Invalid IDs, ambiguous keys, unsupported record types,
  timed messages and excessive nesting stop intake.
- The reader uses positive integer channel and message IDs, `message` and
  `service` records, Unix-second strings for publication and edits, plain or
  structured text, displayed sender and actor fields, signature, reply and
  forward references, saved source, bot, action, title and photo, file,
  thumbnail or contact card paths. Inspect remaining fields and any local
  date strings in the original. Without Unix seconds the instant is unknown.
- Telegram documents public exports as limited to the exporting user's
  messages. Date filters, omissions and export version affect coverage.
  There is no complete alias history, deletion feed or list of prior edits.
  Maintain the [synthetic examples](../socialmedia/tests/test_telegram.py) when
  the format changes. Defer other formats and live collection until a separate
  [source review](https://github.com/aaronspindler/pandect/issues/260)
  establishes demand, rights, destinations, costs and owner approval.
