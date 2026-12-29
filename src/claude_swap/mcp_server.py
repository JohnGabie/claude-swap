"""``cswap mcp``: a local MCP server (stdio) for planning.

Tools:

- ``get_budget``: the whole fleet budget (see ``budget.build_budget``).
- ``get_advice``: only the advice word, its reason and the fleet sums.
- ``measure_account``: token rate of an account and its confidence.
- ``measure_start`` / ``measure_stop``: tokens and percent of a stretch of work.
- ``record_task``: one finished task of an orchestrator, tokens from the logs.
- ``estimate_task``: cost of past tasks like this one (median, range, n).
- ``fits``: do these tasks fit in the fuel reachable within some hours.
- ``get_work_schedule``: the weekly work days and the dates that differ.
- ``set_work_schedule`` / ``clear_work_schedule``: change those dates.
- ``get_limit_resets``, ``set_limit_reset``, ``use_limit_reset``,
  ``clear_limit_reset``: the record of limit resets an account holds.
- ``get_account_billing``, ``set_account_billing``, ``clear_account_billing``:
  the billing dates the user gave.

The budget tools only read. The measurement tools append to local files
(``tasks.jsonl``, ``measures.jsonl``). The schedule tools write one setting,
``autoswitch.workExceptions``, which the balanced strategy also follows
(see ``work_schedule``). The reset and billing tools write the files of
``limit_resets`` and ``billing_dates``; they only record, and never redeem a
reset or touch a subscription. No tool changes or switches an account.

The server holds what ``cswap pace`` holds: account numbers and plan words.
No email, no organization or account name, no token. It makes no network
call. It needs the ``mcp`` package:
``pip install 'claude-swap[mcp]'``.
"""

from __future__ import annotations

import sys

INSTRUCTIONS = (
    "cswap manages several Claude accounts on this machine. Use get_budget to plan work: "
    "it gives the quota left on each account (percent and capacity units), when each "
    "window resets, how many accounts are usable now, and an advice word: can_speed_up "
    "(quota will expire unused), ok, slow_down (the fleet ends before its resets) or "
    "blocked (no account usable now). Use it to decide how many tasks fit now and which "
    "ones wait for a reset. Figures are estimates: plan sizes are not published. "
    "Do not create work only to spend quota. To build cost history: the controller of a "
    "task calls record_task when it ends, or measure_start and measure_stop around a "
    "piece of work; then estimate_task and fits answer planning questions. Every figure "
    "carries a confidence word; `unknown` means there is no data yet, not zero. "
    "The pace counts only the time the user works. When the user says when they will or will "
    "not work (a day off, a half day, a trip, a worked weekend), call set_work_schedule, so "
    "the advice stops saving quota for time off. Use only dates that the user gave. "
    "Limit resets that Anthropic gave an account count as fuel once they are recorded: call "
    "set_limit_reset when the user says an account has one, and use_limit_reset right after "
    "the user redeemed it. fleet.redeemHints says when to redeem; only the user can do it, "
    "at claude.ai, Settings, Usage. Never guess an expiry or a billing date."
)


def _server_class():
    """The high-level server class of the installed MCP SDK, or None.

    SDK 2.x names it ``MCPServer``; SDK 1.x named it ``FastMCP``.
    """
    try:
        from mcp.server.mcpserver import MCPServer

        return MCPServer
    except ImportError:
        pass
    try:
        from mcp.server.fastmcp import FastMCP

        return FastMCP
    except ImportError:
        return None


def run() -> int:
    """Serve on stdio until the client closes; 1 if the MCP package is missing."""
    server_class = _server_class()
    if server_class is None:
        print("cswap mcp needs the MCP package: pip install 'claude-swap[mcp]'", file=sys.stderr)
        return 1
    from claude_swap.budget_source import current_budget

    server = server_class("cswap", instructions=INSTRUCTIONS)

    @server.tool()
    def get_budget() -> dict:
        """Quota budget of the Claude account fleet, for planning tasks.

        Returns the advice (can_speed_up, ok, slow_down, blocked, unknown) with its
        reason; fleet sums (capacity units, remaining units, usable accounts, pace
        ratio, expected loss); each account (number, plan, 5-hour and weekly percent,
        reset times, remaining units, usable now or when); the list of weekly resets
        with the units that expire at each; and a token estimate when one was measured.
        1 capacity unit = the weekly quota of one Pro account. Read-only, local.
        """
        return current_budget()

    @server.tool()
    def get_advice() -> dict:
        """Short pacing advice: the advice word, its reason and the fleet sums."""
        full = current_budget()
        return {key: full[key] for key in ("generatedAt", "advice", "reason", "fleet")}

    import time

    from claude_swap import budget_source, measure, paths, usage_log

    def root():
        return paths.get_backup_root()

    @server.tool()
    def measure_account(account: int | None = None) -> dict:
        """Token rate of one account or of all: weighted tokens per percent point of the
        weekly and 5-hour windows, the community prior, the account's own points and a
        confidence word (prior, low, medium, high)."""
        return budget_source.measure_account(account)

    @server.tool()
    def measure_start(label: str | None = None, session_ids: list[str] | None = None,
                      agent_ids: list[str] | None = None) -> dict:
        """Open a measurement around a piece of work. Call it from the controller of the
        work, not from the agent that does the work. With session_ids or agent_ids only
        the tokens of those ids count; with none, all local work counts. Returns measureId."""
        return measure.measure_start(root(), time.time(), label, session_ids, agent_ids)

    @server.tool()
    def measure_stop(measure_id: str) -> dict:
        """Close a measurement: tokens by type and weighted tokens from the local logs,
        models seen, duration, the percent of the active account at the start and the end,
        weighted tokens per percent point when the percent moved, and `contaminated`: the
        reasons why the measure may be wrong (account switch, reset, other local work,
        percent within its resolution, no percent readings)."""
        return measure.measure_stop(root(), usage_log.claude_projects_dir(), measure_id, time.time())

    @server.tool()
    def record_task(role: str, started_at: str, ended_at: str, tier: str | None = None,
                    model: str | None = None, tool: str | None = None, task_id: str | None = None,
                    address: str | None = None, project_hash: str | None = None,
                    attempt: int | None = None, agent_id: str | None = None,
                    session_id: str | None = None, outcome: str = "done") -> dict:
        """Record one finished task of an orchestrator. cswap sums its tokens from the local
        logs by agent_id (preferred) or session_id; the caller counts nothing. Times are
        ISO 8601 with a zone; with an agent_id they may be approximate (the answer gives
        firstTokenAt and lastTokenAt), with a session_id only they bound what counts. project_hash must be a hash, never a path. outcome is one of
        done / finished (stored as done), failed / error (stored as failed), stalled /
        limit / timeout (stored as stalled); another word is refused. Only tasks stored as
        done feed estimate_task and fits. Recording the same agent_id (or task_id and
        attempt) again replaces the earlier record, so a task with matchedInLogs false
        can be recorded again later."""
        return measure.record_task(root(), usage_log.claude_projects_dir(), {
            "role": role, "started_at": started_at, "ended_at": ended_at, "tier": tier,
            "model": model, "tool": tool, "task_id": task_id, "address": address,
            "project_hash": project_hash, "attempt": attempt, "agent_id": agent_id,
            "session_id": session_id, "outcome": outcome,
        }, time.time())

    @server.tool()
    def estimate_task(role: str, tier: str | None = None, model: str | None = None,
                      project_hash: str | None = None) -> dict:
        """Cost of past tasks like this one, in weighted tokens: median, mean, p25, p75 and
        n, with a confidence word. With fewer than 5 recorded tasks the answer is `unknown`:
        there is no guess."""
        return measure.estimate_task(root(), role, tier, model, project_hash)

    @server.tool()
    def fits(tasks: list[dict], hours: float = 24.0) -> dict:
        """Do these tasks fit in the fuel reachable within `hours`? tasks is a list of
        {role, tier, model, project_hash, count}. Answer: yes (the p75 total fits), tight
        (only the median total fits), no, or unknown (a task has no history)."""
        hours = max(1.0, min(float(hours), 24.0 * 14))
        return measure.fits(
            root(), tasks,
            lambda h: budget_source.current_budget(horizon_hours=(h,)), hours,
        )

    from claude_swap import work_schedule

    @server.tool()
    def get_work_schedule() -> dict:
        """The user's work schedule: the weekly work days, the dates that differ from them,
        and today's local date and weekday (use them to resolve "tomorrow" or "Friday")."""
        return work_schedule.get(root())

    @server.tool()
    def set_work_schedule(start_date: str, work: str, end_date: str | None = None) -> dict:
        """Say when the user works on one date or on each date of a range. Call it when the
        user says when they will or will not work; the pace, the advice and the automatic
        account rotation follow it. Never invent a date: resolve relative dates to
        YYYY-MM-DD first (get_work_schedule gives today) and ask when one is unclear.

        work: "off" (no work), "on" (the full day), or local time ranges "HH:MM-HH:MM"
        joined by "+", such as "09:00-12:00+14:00-18:00". "Until noon" is "00:00-12:00".
        A range past midnight goes on two dates. end_date is inclusive.
        "Back on the 4th" means that every date before the 4th is off: set the off range up
        to the 3rd; the return date itself needs a call only when the weekly work days do
        not include it. A date set before is replaced; other dates stay.

        Returns the schedule and the advice before and after, or status "error" with the
        reason, and then nothing changed."""
        return work_schedule.set_dates(root(), start_date, end_date, work)

    @server.tool()
    def clear_work_schedule(start_date: str | None = None, end_date: str | None = None,
                            everything: bool = False) -> dict:
        """Return dates to the weekly work days: one date, a range (end_date inclusive), or
        everything=true for all of them. Call it when the user cancels a change of plans.
        Returns the schedule and the advice before and after, or status "error"."""
        return work_schedule.clear(root(), start_date, end_date, everything)

    from claude_swap import account_records

    @server.tool()
    def get_limit_resets() -> dict:
        """The limit resets recorded for each account and the hints on when to redeem them."""
        return account_records.resets(root())

    @server.tool()
    def set_limit_reset(account: int, kind: str, expires_at: str | None, count: int = 1) -> dict:
        """Record that an account holds limit resets that are not redeemed yet. It only
        records: it never redeems a reset. Call it when the user says an account has one.

        kind: "full" (weekly and 5-hour limit), "weekly", "5-hour" or "fable". expires_at:
        ISO 8601 with a zone, or YYYY-MM-DD when the hour is not known (valid through that
        day); null only when Claude shows no expiry. Never guess an expiry: ask the user.
        count replaces the count recorded for the same account, kind and expiry.
        Returns the record and the advice before and after, or status "error"."""
        return account_records.set_reset(root(), account, kind, expires_at, count)

    @server.tool()
    def use_limit_reset(account: int, kind: str, redeemed_at: str | None = None) -> dict:
        """Record that the user has already redeemed one reset. It does not redeem it.
        redeemed_at: ISO 8601 with a zone; default now. Returns as set_limit_reset."""
        return account_records.use_reset(root(), account, kind, redeemed_at)

    @server.tool()
    def clear_limit_reset(account: int | None = None, kind: str | None = None,
                          everything: bool = False) -> dict:
        """Delete recorded resets that are not redeemed: of an account, of a kind, of both,
        or everything=true. It changes only the record. Returns as set_limit_reset."""
        return account_records.clear_resets(root(), account, kind, everything)

    @server.tool()
    def get_account_billing() -> dict:
        """The billing dates the user gave for each account, and whether it renews."""
        return account_records.billing(root())

    @server.tool()
    def set_account_billing(account: int, day: int | None = None, date: str | None = None,
                            renews: str = "unknown") -> dict:
        """Record when an account is billed. Never guess a date: ask the user. It only
        records and never changes a subscription.

        day: the billing day of the month (1-31). date: a concrete YYYY-MM-DD. renews:
        "yes", "no" or "unknown". "no" needs a date, the end of the subscription: from the
        start of that day the account and its limit resets no longer count as fuel and the
        balanced rotation leaves it. "yes" and "unknown" only show the date. Replaces the
        record of the account. Returns the records and the advice before and after, or
        status "error"."""
        return account_records.set_billing(root(), account, day, date, renews)

    @server.tool()
    def clear_account_billing(account: int | None = None, everything: bool = False) -> dict:
        """Delete the billing record of an account, or of all with everything=true.
        Returns as set_account_billing."""
        return account_records.clear_billing(root(), account, everything)

    server.run()
    return 0
