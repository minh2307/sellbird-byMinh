# EGlobalTelcare RPM email pipeline

Run from the Sellbird checkout. The 158-row source and deployed webpages remain in place.

```bash
python3 -m pytest tests/test_rpm_campaign.py -q
.venv/bin/python scripts/rpm_email1_campaign.py --filter-medical --dry-run --limit 5
.venv/bin/python scripts/rpm_email1_campaign.py --all --dry-run
.venv/bin/python scripts/rpm_email2_followup.py --run --dry-run
```

| Phase | Behavior |
|---|---|
| Email 1 | Selects RPM-relevant leads and sends from the configured mailbox Monday–Friday, 08:00–16:30 California time. A live batch defaults to ten. Run `rpm_email1_campaign.py --send --limit 10` when the workspace is ready. An explicit `--ignore-window --limit 1` is available for a manual one-message test. |
| Email 2 | Reads the existing analytics API. Only people with an Email 1 receipt, qualifying activity yesterday and no form submission qualify. Links to the PDF of the satellite with the highest recorded reading time. Schedule `rpm_email2_followup.py --run --send` with the existing scheduler at 08:30 daily in `America/Los_Angeles`. The script enforces 08:00–10:29 itself. |

Live runs require the EGlobalTelcare Sellbird configuration, a connected Gmail OAuth mailbox with the exact configured sender, an unpaused workspace, and recipients with `verified` status in People. Set `RPM_POSTAL_ADDRESS` to the organization's mailing address. Maintain the Sellbird Suppressions list from opt-out replies before each run. Email 1 has a text opt-out, and Email 2 includes the same mailing address and an opt-out after its PDF body.

`data/sellbird.db` is the durable history. The normalized email and RID are unique. A populated Message-ID and a zero sent flag indicate a reserved attempt whose outcome must be reconciled in the provider's history before any manual retry. Keep this ledger through deployments. A failed Worker acknowledgment does not cause the message to be resent. Future runs reconcile the Worker acknowledgment from SQLite. A Worker 404 for an analytics-only reader is recorded as reconciled because no Worker record exists.

Only enable one sender for this campaign. The code deliberately leaves the scheduler and workspace settings untouched. The website Analytics API groups by satellite; two articles within the same satellite are not two distinct `sites_visited`. A same-satellite reader can still qualify on reading time. The 21.1% figure in Email 1 describes the national office rates; California payments vary by locality.

For near-immediate PDF delivery, run `rpm_email2_followup.py --run --immediate --send` on the existing scheduler every five minutes instead of the 08:30 job. This mode accepts same-day engagement (45 seconds or two distinct satellites), uses the PDF with the longest dwell, and shares the same history and form/opt-out checks. Preview the mode with `--run --immediate --dry-run` first.
