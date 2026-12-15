# Proton job-mail review

Status: Implemented, awaiting installed-browser verification
Current as of: 2026-12-15

## Scope and implementation

[Issue #115](https://github.com/czzzry/threadwise/issues/115), `CONTEXT.md`, `docs/v2-alignment.md` and the always-label decision define this exception. Proton Home opens a dedicated loopback page. Only reviewed messages can move to an existing work folder. The page shows the account, bounded coverage, selection count and destination. Users attest that each included decision is recorded. The feature has no tracker integration, analytics, new permissions or scheduled action.

The service uses a ten-minute preview, one-time approval, a fresh Inbox and ledger check, single-UID MOVE and verified read flags. It stops on a failed operation. Private local state keeps the last ten batches, including any interrupted step. Undo uses stable message identities across UID changes. See README for the user flow.

## Validation

- AUTOMATED PASS. The repository test run discovered 867 Python tests. 851 passed and 16 skipped. Two earlier runs hit intermittent temporary-directory cleanup errors in existing Gmail teaching tests. Both passed in isolation and the final full run passed.
- AUTOMATED PASS. All ten Node suites, including simulated review controls. Synthetic tests exercise the local HTTP route, origin checks, tracker confirmation, actionable mail, stale state, changed UIDs, partial failure, restart and undo. Public-data hygiene and whitespace checks passed.
- LIVE BLOCKED. This development environment has no installed companion, usable Chromium engine or configured Proton Bridge. No live mailbox mutations were attempted.

## Next bounded check

On the target machine, restart the updated local companion and reload the unpacked extension (0.3.6). Open Proton Home, select Review job mail, and verify the account, folder, exclusions and counts without filing anything. Confirm Bridge advertises MOVE and returns consistent UIDVALIDITY, Message-ID search, message bytes and flags across folders. An unsupported or ambiguous state must stop the action. With explicit permission, test a single disposable unread receipt, verify its destination and read status, undo, and verify it is unread in Inbox again.

The rule-based screen is intentionally conservative and may miss legitimate receipts. A mailbox change between IMAP commands is possible. Inspect any unverified result in Proton before retrying. Do not broaden scheduled behavior or introduce COPY/delete fallback.
