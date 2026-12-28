"""
Budget alert engine.

Called after every cost sync.  For each enabled budget:
  1. Compute current spend for the budget's period and scope.
  2. Check which alert thresholds have been crossed.
  3. Skip if the same threshold already fired within the de-dup window (24 h).
  4. Fire notifications via email and/or Slack.
  5. Log the alert to budget_alerts table.
"""

import os
import time
import calendar
from datetime import datetime, timedelta

from database import (
    get_db,
    get_budgets,
    log_budget_alert,
    get_recent_budget_alert,
)
from slack_notifier import send_budget_alert as slack_budget_alert

SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL", "")


# ─── Spend calculation ────────────────────────────────────────────────────────

def _period_dates(period: str, budget: dict = None):
    """Return (start_date_str, end_date_str) for the budget period.
    period='custom' uses the budget's explicit start_date/end_date."""
    today = datetime.utcnow()
    if period == "custom" and budget:
        sd = (budget.get("start_date") or "").strip()
        ed = (budget.get("end_date") or "").strip()
        if sd and ed:
            return sd, ed
        # Missing dates — fall back to month-to-date so it doesn't match everything.
        return today.replace(day=1).strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d")
    if period == "daily":
        start = end = today
    elif period == "weekly":
        start = today - timedelta(days=today.weekday())  # Monday
        end = start + timedelta(days=6)
    elif period == "monthly":
        start = today.replace(day=1)
        days_in = calendar.monthrange(today.year, today.month)[1]
        end = today.replace(day=days_in)
    elif period == "quarterly":
        q_start_month = ((today.month - 1) // 3) * 3 + 1
        start = today.replace(month=q_start_month, day=1)
        end_month = q_start_month + 2
        days_in = calendar.monthrange(today.year, end_month)[1]
        end = today.replace(month=end_month, day=days_in)
    elif period == "annual":
        start = today.replace(month=1, day=1)
        end = today.replace(month=12, day=31)
    else:
        start = today.replace(day=1)
        end = today
    return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")


# Resolving a tenant's reporting currency and building the FX conversion
# expression costs ~5s (rate lookup), and it was being redone for every single
# budget -- so a tenant with 20 budgets spent ~2 minutes on nothing but repeat
# currency lookups on every post-sync check. Cache per tenant behind a short
# TTL: long enough to collapse one check_budgets() run (and one Budgets page
# load) into a single lookup, short enough that rates can't go meaningfully
# stale.
_CUR_CACHE_TTL_SECONDS = 300
_cur_cache = {}


def _cost_expr_for(tenant_id):
    """Return (reporting_currency, converted-cost SQL expression) for a tenant."""
    from database import _converted_cost_sql
    from currency import tenant_reporting_currency

    now = time.time()
    hit = _cur_cache.get(tenant_id)
    if hit and now - hit[0] < _CUR_CACHE_TTL_SECONDS:
        return hit[1], hit[2]
    rep = tenant_reporting_currency(tenant_id, get_db)
    expr = _converted_cost_sql(rep)
    _cur_cache[tenant_id] = (now, rep, expr)
    return rep, expr


def _scope_clause(budget: dict):
    """WHERE fragment + params for a budget's scope (tenant + optional filters).

    Dates are deliberately excluded so the same scope can be reused both to
    find the budget's evaluation window and to sum spend over it.
    """
    conds = ["tenant_id = ?"]
    params = [budget.get("tenant_id") or 1]

    provider_type = budget.get("provider_type", "all")
    if provider_type and provider_type != "all":
        conds.append("cloud_provider = ?")
        params.append(provider_type)
    if budget.get("provider_id"):
        conds.append("subscription_id = ?")
        params.append(budget["provider_id"])
    if budget.get("resource_group"):
        conds.append("LOWER(resource_group) = LOWER(?)")
        params.append(budget["resource_group"])
    if budget.get("service_name"):
        conds.append("LOWER(service_name) = LOWER(?)")
        params.append(budget["service_name"])

    return " AND ".join(conds), params


def _latest_closed_day(conn, budget: dict):
    """Most recent day holding data for this scope, EXCLUDING today.

    Cloud billing only reports a day once it has closed, so "today" is always
    partial -- measured against live data, Azure and GCP run ~1 day behind and
    AWS up to 5. A daily budget that evaluated `date == today` therefore
    compared a partial (usually near-zero) figure against a whole day's budget
    and could never fire; the next day the window moved on, so the now-complete
    figure was never re-checked. Resolving to the latest CLOSED day instead
    self-adjusts to whatever lag each provider actually has, with no hardcoded
    offset to keep in sync.

    Returns None when the scope has no closed-day data at all.
    """
    scope, params = _scope_clause(budget)
    today = datetime.utcnow().strftime("%Y-%m-%d")
    row = conn.execute(
        f"SELECT MAX(substr(date, 1, 10)) AS d FROM cost_data "
        f"WHERE {scope} AND substr(date, 1, 10) < ?",
        params + [today],
    ).fetchone()
    return row["d"] if row and row["d"] else None


def budget_window(budget: dict, conn=None):
    """Resolve the (start, end) dates a budget is actually evaluated over.

    Every period except 'daily' is plain calendar maths (see _period_dates).
    'daily' resolves to the latest closed day -- see _latest_closed_day for why
    the literal calendar date cannot be used.
    """
    if (budget.get("period") or "") != "daily":
        return _period_dates(budget.get("period"), budget)

    own_conn = conn is None
    if own_conn:
        conn = get_db()
    try:
        day = _latest_closed_day(conn, budget)
    finally:
        if own_conn:
            conn.close()

    # No closed day with data yet (brand-new scope): fall back to today so the
    # behaviour stays defined -- it reads 0 rather than raising.
    return (day, day) if day else (datetime.utcnow().strftime("%Y-%m-%d"),) * 2


def get_current_spend(budget: dict) -> float:
    """Query cost_data for the budget's scope and period (scoped to the budget's own tenant)."""
    tenant_id = budget.get("tenant_id") or 1
    _rep_cur, _cost = _cost_expr_for(tenant_id)

    conn = get_db()
    try:
        date_from, date_to = budget_window(budget, conn)
        scope, params = _scope_clause(budget)
        # substr(date,1,10) so timestamps like '2026-06-16T00:00:00Z' still match
        # plain date strings.
        row = conn.execute(
            f"SELECT COALESCE(SUM({_cost}), 0) AS total FROM cost_data "
            f"WHERE {scope} AND substr(date, 1, 10) >= ? AND substr(date, 1, 10) <= ?",
            params + [date_from, date_to],
        ).fetchone()
    finally:
        conn.close()
    return float(row["total"]) if row else 0.0


# ─── Notification dispatch ────────────────────────────────────────────────────

def _send_email_alert(budget: dict, threshold_pct: int, current_spend: float):
    """Send budget-breach email via the existing email_report infrastructure."""
    try:
        import smtplib
        import ssl
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        from database import get_email_settings
        from currency import tenant_reporting_currency, symbol as _cur_symbol_fn

        b_tenant_id = budget.get("tenant_id") or 1
        settings = get_email_settings(b_tenant_id)
        currency_symbol = _cur_symbol_fn(_cost_expr_for(b_tenant_id)[0])
        smtp_host = settings.get("smtp_host", "")
        smtp_port = settings.get("smtp_port", 587)
        smtp_user = settings.get("smtp_user", "")
        smtp_pass = settings.get("smtp_password", "")
        smtp_from = settings.get("smtp_from", "") or smtp_user
        use_tls = settings.get("smtp_use_tls", True)

        # Per-budget emails override global recipients
        budget_emails = budget.get("alert_emails", "")
        if budget_emails and budget_emails.strip():
            recipients = [r.strip() for r in budget_emails.split(",") if r.strip()]
        else:
            recipients_raw = settings.get("recipients", "")
            recipients = [r.strip() for r in recipients_raw.split(",") if r.strip()]

        if not smtp_host or not smtp_user or not smtp_pass or not recipients:
            print("[Budget] Email not configured — skipping email alert.")
            return False

        budget_amount = budget["amount"]
        pct_used = round(current_spend / budget_amount * 100, 1) if budget_amount else 0
        remaining = max(0, budget_amount - current_spend)
        period = budget["period"].capitalize()
        # A daily alert can be about a day that closed some time ago (AWS
        # lags several days), so name the window rather than just "Daily".
        _w_from, _w_to = budget_window(budget)
        period_display = (f"{period} ({_w_from})" if _w_from == _w_to
                          else f"{period} ({_w_from} → {_w_to})")
        provider = budget.get("provider_type", "all").upper()
        severity = "CRITICAL" if threshold_pct >= 100 else "WARNING"

        subject = (
            f"[{severity}] Budget Alert: {budget['name']} — "
            f"{pct_used}% of {period} budget used"
        )

        html = f"""
        <html><body style="font-family:Arial,sans-serif;color:#333">
        <div style="max-width:600px;margin:auto;border:1px solid #ddd;border-radius:8px;overflow:hidden">
          <div style="background:{'#E53E3E' if threshold_pct>=100 else '#D69E2E'};color:#fff;padding:20px">
            <h2 style="margin:0">{'🚨' if threshold_pct>=100 else '⚠️'} Budget Alert: {budget['name']}</h2>
            <p style="margin:8px 0 0">{pct_used}% of your {period} budget has been consumed (threshold: {threshold_pct}%)</p>
          </div>
          <div style="padding:24px">
            <table style="width:100%;border-collapse:collapse">
              <tr><td style="padding:8px 0;color:#666">Provider</td><td style="padding:8px 0;font-weight:600">{provider if provider!='ALL' else 'All Clouds'}</td></tr>
              <tr><td style="padding:8px 0;color:#666">Period</td><td style="padding:8px 0;font-weight:600">{period_display}</td></tr>
              <tr><td style="padding:8px 0;color:#666">Current Spend</td><td style="padding:8px 0;font-weight:600">{currency_symbol}{current_spend:,.2f}</td></tr>
              <tr><td style="padding:8px 0;color:#666">Budget</td><td style="padding:8px 0;font-weight:600">{currency_symbol}{budget_amount:,.2f}</td></tr>
              <tr><td style="padding:8px 0;color:#666">Remaining</td><td style="padding:8px 0;font-weight:600;color:{'#E53E3E' if remaining==0 else '#38A169'}">{currency_symbol}{remaining:,.2f}</td></tr>
            </table>
          </div>
          <div style="padding:16px;background:#f9f9f9;font-size:12px;color:#888">
            Cloud Cost Analyzer &mdash; {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}
          </div>
        </div>
        </body></html>
        """

        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = smtp_from
        msg["To"] = ", ".join(recipients)
        msg.attach(MIMEText(html, "html"))

        if smtp_port == 465:
            server = smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=30, context=ssl.create_default_context())
        elif use_tls:
            server = smtplib.SMTP(smtp_host, smtp_port, timeout=30)
            server.ehlo()
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
        else:
            server = smtplib.SMTP(smtp_host, smtp_port, timeout=30)

        server.login(smtp_user, smtp_pass)
        server.sendmail(smtp_from, recipients, msg.as_string())
        server.quit()

        print(f"[Budget] Email alert sent for '{budget['name']}' threshold {threshold_pct}%")
        return True

    except Exception as e:
        print(f"[Budget] Email alert failed: {e}")
        return False


# ─── Main checker ─────────────────────────────────────────────────────────────

def check_budgets(provider_filter: str = None) -> list:
    """
    Evaluate all enabled budgets and fire alerts where needed.

    Args:
        provider_filter: If set, only evaluate budgets for this cloud_provider.

    Returns:
        List of dicts describing each alert fired.
    """
    from currency import tenant_reporting_currency, symbol as _cur_symbol_fn

    budgets = get_budgets(enabled_only=True)
    fired = []

    for budget in budgets:
        b_provider = budget.get("provider_type", "all")

        # Skip if provider filter doesn't match
        if provider_filter and b_provider not in ("all", provider_filter):
            continue

        current_spend = get_current_spend(budget)
        budget_amount = budget["amount"]

        if budget_amount <= 0:
            continue

        pct_used = (current_spend / budget_amount) * 100
        b_currency_symbol = _cur_symbol_fn(_cost_expr_for(budget.get("tenant_id") or 1)[0])

        for threshold in sorted(budget["alert_thresholds"]):
            if pct_used < threshold:
                continue  # not yet reached

            # De-dup: skip if already fired within 24 h
            if get_recent_budget_alert(budget["id"], threshold, within_hours=24):
                continue

            channels_notified = []
            channels = budget.get("alert_channels", ["email"])

            if "slack" in channels:
                ok = slack_budget_alert(
                    budget_name=budget["name"],
                    threshold_pct=threshold,
                    current_spend=current_spend,
                    budget_amount=budget_amount,
                    period=budget["period"],
                    provider=b_provider,
                    currency_symbol=b_currency_symbol,
                    webhook_url=SLACK_WEBHOOK_URL,
                )
                if ok:
                    channels_notified.append("slack")

            if "email" in channels:
                ok = _send_email_alert(budget, threshold, current_spend)
                if ok:
                    channels_notified.append("email")

            log_budget_alert(
                budget_id=budget["id"],
                threshold_pct=threshold,
                current_spend=current_spend,
                budget_amount=budget_amount,
                notified_via=channels_notified,
            )

            fired.append({
                "budget_id": budget["id"],
                "budget_name": budget["name"],
                "threshold_pct": threshold,
                "pct_used": round(pct_used, 1),
                "current_spend": round(current_spend, 2),
                "budget_amount": budget_amount,
                "channels": channels_notified,
            })
            print(
                f"[Budget] Alert fired: '{budget['name']}' "
                f"{round(pct_used,1)}% (threshold {threshold}%) — "
                f"notified via {channels_notified}"
            )

    return fired


# ─── Freshness checker ────────────────────────────────────────────────────────

def check_data_freshness() -> list:
    """
    Check if any cloud provider's data is stale beyond its expected billing lag.
    Sends Slack alerts if SLACK_WEBHOOK_URL is set.
    Returns list of stale provider dicts.
    """
    from database import get_data_freshness
    from slack_notifier import send_data_freshness_alert

    stale = []
    for item in get_data_freshness():
        if item.get("is_stale"):
            stale.append(item)
            if SLACK_WEBHOOK_URL:
                send_data_freshness_alert(
                    provider=item["cloud_provider"],
                    lag_days=item["lag_days"],
                    expected_lag_hrs=item["expected_lag_hrs"],
                    webhook_url=SLACK_WEBHOOK_URL,
                )
    return stale


# ─── Integration budget alerts and renewal reminders ─────────────────────────
# Integrations are not cloud providers and have no row in `budgets`, so they
# get their own check. It reuses this module's SMTP settings and runs from the
# same scheduler tick as check_budgets().

INTEGRATION_RENEWAL_DAYS = 14


def _integration_smtp(tenant_id):
    """SMTP config for a tenant, or None when that tenant hasn't set one up.
    Per-tenant SMTP is the tenant's own responsibility; a missing one is not
    an error, so this returns quietly."""
    from database import get_email_settings
    s = get_email_settings(tenant_id or 1) or {}
    host, user, pw = s.get("smtp_host", ""), s.get("smtp_user", ""), s.get("smtp_password", "")
    if not (host and user and pw):
        return None
    return {
        "host": host, "port": s.get("smtp_port", 587), "user": user, "password": pw,
        "from": s.get("smtp_from", "") or user, "use_tls": s.get("smtp_use_tls", True),
    }


def _send_integration_email(tenant_id, to_email, subject, body_html):
    import smtplib
    import ssl
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    cfg = _integration_smtp(tenant_id)
    if not cfg or not to_email:
        return False
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = cfg["from"]
        msg["To"] = to_email
        msg.attach(MIMEText(body_html, "html"))

        if cfg["port"] == 465:
            server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=30,
                                      context=ssl.create_default_context())
        elif cfg["use_tls"]:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=30)
            server.ehlo()
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
        else:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=30)
        server.login(cfg["user"], cfg["password"])
        server.sendmail(cfg["from"], [to_email], msg.as_string())
        server.quit()
        return True
    except Exception as exc:
        print("[Integrations] Alert email failed: %s" % type(exc).__name__)
        return False


def _integration_email_shell(title, lines, accent):
    rows = "".join(
        "<tr><td style='padding:6px 0;color:#475569;font-size:13px'>%s</td>"
        "<td style='padding:6px 0;text-align:right;font-weight:600;font-size:13px'>%s</td></tr>"
        % (k, v) for k, v in lines)
    return (
        "<html><body style='margin:0;background:#f1f5f9;font-family:system-ui,-apple-system,"
        "Segoe UI,Roboto,sans-serif'>"
        "<div style='max-width:540px;margin:28px auto;background:#fff;border-radius:12px;overflow:hidden;"
        "box-shadow:0 2px 12px rgba(15,23,42,.1)'>"
        "<div style='background:%s;color:#fff;padding:18px 22px;font-size:16px;font-weight:600'>%s</div>"
        "<div style='padding:20px 22px'><table style='width:100%%;border-collapse:collapse'>%s</table>"
        "<p style='margin:18px 0 0;font-size:12px;color:#64748b'>Sent by Cloud Cost Analyzer · "
        "Integrations</p></div></div></body></html>" % (accent, title, rows))


def _alert_already_sent(conn, tenant_id, tool_id, kind, key):
    row = conn.execute(
        "SELECT 1 FROM integration_alert_log WHERE tenant_id IS ? AND tool_id=? "
        "AND kind=? AND alert_key=?",
        (tenant_id, tool_id, kind, key),
    ).fetchone()
    return row is not None


def check_integration_alerts(tenant_filter: int = None) -> list:
    """Budget breaches and upcoming renewals for connected integrations.

    Each alert fires once per key -- the month for a budget, the renewal date
    for a reminder -- so a 30-minute scheduler tick does not re-send it.
    """
    from datetime import date, datetime, timedelta
    from database import get_db
    import integrations_registry as reg

    fired = []
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM tenant_integrations WHERE connected=1"
        ).fetchall()
    except Exception as exc:
        conn.close()
        print("[Integrations] Alert check skipped: %s" % type(exc).__name__)
        return fired

    month_start = datetime.utcnow().strftime("%Y-%m-01")
    today = date.today()

    for r in rows:
        row = dict(r)
        tid = row.get("tenant_id")
        if tenant_filter is not None and (tid or 1) != tenant_filter:
            continue
        tool_id = row.get("tool_id")
        t = reg.tool(tool_id) or {"name": tool_id}
        owner = (row.get("owner") or "").strip()

        # ── budget ──────────────────────────────────────────────────────────
        budget = float(row.get("budget") or 0)
        if row.get("alert_on") and budget > 0 and owner:
            spend_row = conn.execute(
                "SELECT COALESCE(SUM(cost),0) AS total FROM cost_data "
                "WHERE cloud_provider=? AND date >= ? AND tenant_id IS ?",
                (tool_id, month_start, tid),
            ).fetchone()
            actual = float((spend_row["total"] if spend_row else 0) or 0)
            spend = actual or reg.monthly_cost(row.get("seats"), row.get("cost"), row.get("cycle"))
            key = month_start
            if spend >= budget and not _alert_already_sent(conn, tid, tool_id, "budget", key):
                pct = round(spend / budget * 100, 1)
                sent = _send_integration_email(
                    tid, owner,
                    "Budget alert: %s is at %.0f%% of its monthly budget" % (t["name"], pct),
                    _integration_email_shell(
                        "%s budget exceeded" % t["name"],
                        [("Month to date", "$%.2f" % spend),
                         ("Monthly budget", "$%.2f" % budget),
                         ("Used", "%.1f%%" % pct),
                         ("Plan", row.get("plan") or "—"),
                         ("Seats", str(int(float(row.get("seats") or 0))))],
                        "#b91c1c"))
                # Logged only once it has really gone out. A failed send is
                # retried next tick instead of silencing the breach for the month.
                if sent:
                    conn.execute(
                        "INSERT INTO integration_alert_log (tenant_id, tool_id, kind, alert_key, sent_at) "
                        "VALUES (?,?,?,?,?)",
                        (tid, tool_id, "budget", key, datetime.utcnow().isoformat()))
                    conn.commit()
                    fired.append({"tenant_id": tid, "tool": tool_id, "kind": "budget",
                                  "spend": spend, "budget": budget, "emailed": True})
                elif _integration_smtp(tid) is not None:
                    # SMTP is configured but the send failed: say so. A tenant
                    # with no SMTP at all is skipped quietly -- that is their choice.
                    print("[Integrations] %s budget alert (tenant %s) not sent; will retry"
                          % (tool_id, tid))

        # ── renewal ─────────────────────────────────────────────────────────
        renewal = (row.get("renewal") or "").strip()
        if row.get("remind_on") and renewal and owner:
            try:
                due = datetime.strptime(renewal[:10], "%Y-%m-%d").date()
            except ValueError:
                due = None
            if due:
                days = (due - today).days
                if 0 <= days <= INTEGRATION_RENEWAL_DAYS and \
                        not _alert_already_sent(conn, tid, tool_id, "renewal", renewal[:10]):
                    monthly = reg.monthly_cost(row.get("seats"), row.get("cost"), row.get("cycle"))
                    sent = _send_integration_email(
                        tid, owner,
                        "%s renews in %d day%s" % (t["name"], days, "" if days == 1 else "s"),
                        _integration_email_shell(
                            "%s renewal coming up" % t["name"],
                            [("Renews on", renewal[:10]),
                             ("Days away", str(days)),
                             ("Plan", row.get("plan") or "—"),
                             ("Seats", str(int(float(row.get("seats") or 0)))),
                             ("Billing cycle", (row.get("cycle") or "monthly").capitalize()),
                             ("Monthly equivalent", "$%.2f" % monthly)],
                            "#b45309"))
                    if sent:
                        conn.execute(
                            "INSERT INTO integration_alert_log (tenant_id, tool_id, kind, alert_key, sent_at) "
                            "VALUES (?,?,?,?,?)",
                            (tid, tool_id, "renewal", renewal[:10], datetime.utcnow().isoformat()))
                        conn.commit()
                        fired.append({"tenant_id": tid, "tool": tool_id, "kind": "renewal",
                                      "days": days, "emailed": True})
                    elif _integration_smtp(tid) is not None:
                        print("[Integrations] %s renewal reminder (tenant %s) not sent; will retry"
                              % (tool_id, tid))

    conn.close()
    if fired:
        print("[Integrations] %d alert(s) fired" % len(fired))
    return fired
