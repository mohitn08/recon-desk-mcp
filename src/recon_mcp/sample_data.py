"""Fictional sample data: a merchant-reconciliation exceptions queue (Jira) and its runbooks (Confluence).

Nothing here comes from a real client. Dates are relative to today, so ageing always looks realistic.
"""

from datetime import date, timedelta


def _ago(days: int) -> str:
    return (date.today() - timedelta(days=days)).isoformat()


# Confluence pages each issue links to (Jira "remote links"). Issues with no runbook stay unlinked on purpose.
RUNBOOK_LINKS = {
    101: [("9001", "Runbook: unmatched settlement items")],
    102: [("9002", "Runbook: duplicate payouts and reversals"), ("9004", "Anomaly model: known false-positive patterns")],
    105: [("9004", "Anomaly model: known false-positive patterns")],
    106: [("9001", "Runbook: unmatched settlement items")],
    108: [("9002", "Runbook: duplicate payouts and reversals")],
}
SLA_PAGE_ID = "9003"  # the project's SLA and escalation policy


def _issue(n, summary, description, status, priority, labels, assignee, age, comments=()):
    return {
        "key": f"RECON-{n}",
        "summary": summary,
        "description": description,
        "issuetype": "Exception",
        "status": status,
        "priority": priority,
        "labels": list(labels),
        "assignee": assignee,
        "created": _ago(age),
        "comments": [{"author": a, "created": _ago(d), "body": b} for a, d, b in comments],
        "linked_pages": [{"id": i, "title": t} for i, t in RUNBOOK_LINKS.get(n, [])],
    }


SAMPLE_ISSUES = [
    _issue(101, "Unmatched settlement batch: acquirer file vs ledger, 412 items",
           "Nightly match left 412 card transactions unmatched for one acquirer. Total variance $18,240.55. "
           "Pattern: same-day refunds posted with a different reference format.",
           "To Do", "High", ["unmatched", "settlement", "acquirer-a"], None, 2),
    _issue(102, "Duplicate merchant payout detected by anomaly model",
           "ML anomaly score 0.97 on payout run. Merchant M-20817 appears twice in the same cycle, $6,400 each.",
           "In Progress", "Highest", ["duplicate", "payout", "ml-flagged"], "Priya S", 1,
           [("Priya S", 0, "Payout held. Waiting on treasury to confirm second instruction was not released.")]),
    _issue(103, "Interchange fee variance above tolerance (0.8%) for one card network",
           "Fee calculation differs from network billing by 0.8%, above the 0.25% tolerance. Likely a rate-table update not loaded.",
           "To Do", "Medium", ["fees", "variance"], None, 6),
    _issue(104, "Chargeback not reflected in merchant ledger",
           "Chargeback CB-55102 received from the network 3 days ago; merchant ledger still shows the original sale.",
           "To Do", "High", ["chargeback", "ledger"], None, 3),
    _issue(105, "False positive cluster: weekend batch timing",
           "Anomaly model flagged 37 items that were simply posted on Monday for Saturday sales. Candidate rule tweak.",
           "Done", "Low", ["ml-flagged", "false-positive"], "Arjun K", 12,
           [("Arjun K", 10, "Confirmed timing only. Proposed a cut-off-aware rule to data science.")]),
    _issue(106, "Currency conversion rounding differences on cross-border sales",
           "Sub-cent rounding differences across 1,900 cross-border transactions; aggregate $41.12.",
           "To Do", "Low", ["fx", "rounding"], None, 9),
    _issue(107, "Missing acquirer file for regional processor",
           "Expected daily file did not arrive by 06:00. Reconciliation for that processor cannot start.",
           "Blocked", "Highest", ["missing-file", "acquirer-b"], "Priya S", 0),
    _issue(108, "Reversal posted twice after network retry",
           "Network retry produced two reversals for one authorization. Customer credited twice ($212.00).",
           "To Do", "High", ["duplicate", "reversal"], None, 4),
]


SAMPLE_PAGES = [
    {
        "id": "9001",
        "space": "RECON",
        "title": "Runbook: unmatched settlement items",
        "body": (
            "1. Group unmatched items by acquirer and reference pattern.\n"
            "2. Check same-day refunds and partial captures first; they cause most mismatches.\n"
            "3. If variance is under $50 and explained by rounding, close with label 'tolerance'.\n"
            "4. Otherwise raise with the acquirer within 1 business day. Never adjust the ledger without a second approver."
        ),
    },
    {
        "id": "9002",
        "space": "RECON",
        "title": "Runbook: duplicate payouts and reversals",
        "body": (
            "Duplicate payouts are Highest priority. Hold the payout immediately, confirm with treasury, "
            "and notify the merchant relationship owner. Reversals posted twice: open a recovery case; "
            "do not reverse the reversal without customer-service sign-off."
        ),
    },
    {
        "id": "9003",
        "space": "RECON",
        "title": "Exception SLAs and escalation matrix",
        "body": (
            "Highest: acknowledge in 1 hour, resolve or escalate in 4 hours. High: resolve in 1 business day. "
            "Medium: 3 business days. Low: 10 business days. Escalate breaches to the reconciliation product lead."
        ),
    },
    {
        "id": "9004",
        "space": "RECON",
        "title": "Anomaly model: known false-positive patterns",
        "body": (
            "Weekend batch timing (Saturday sales posted Monday). Month-end accrual reversals. "
            "Test merchants in the M-99xxx range. Route suspected false positives to data science with the item list."
        ),
    },
]
