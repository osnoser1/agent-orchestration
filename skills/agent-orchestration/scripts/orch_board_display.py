"""Board conversation rendering."""


def _board_conversation_lines(core, a, pdir, alerts, now):
    for alert in alerts[:None if core._FULL else core.CAP]:
        activity = core._ts({"ts": alert.get("last_activity_at")})
        stamp = activity or core._ts({"ts": alert["observed_at"]})
        age = max(0, int((now - stamp).total_seconds() // 60))
        label = "activity" if activity else "observed"
        plan = alert["plan"]
        recipient = alert["owning_thread"] or "unassigned"
        if not core._FULL:
            plan, recipient = core._shown(plan, 40), core._shown(recipient, 40)
        yield f"conversation: {plan}/{alert['item']} | {alert['classification']} | {label} {age}m ago | recipient {recipient}"
        if core._FULL:
            if alert["thread"]:
                yield f"  Worker ID: {alert['thread']}"
            for step in core._conversation_steps(a, pdir, [alert]):
                yield "  " + step
    if not core._FULL and len(alerts) > core.CAP:
        yield core._more(len(alerts) - core.CAP)
