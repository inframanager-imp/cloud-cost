"""REST layer for the Integrations page.

Registered from app.py via register_integrations_api(app, deps) so that
login_required / current_tenant_id can be passed in rather than imported,
which would be circular.

Contract with the frontend:
  GET    /api/integrations              catalogue + saved state + stats
  PUT    /api/integrations/<id>         save credentials and/or plan details
  POST   /api/integrations/<id>/test    validate credentials, read-only
  POST   /api/integrations/<id>/sync    pull fresh usage/cost where possible
  DELETE /api/integrations/<id>         disconnect and clear credentials
  GET    /api/integrations/<id>/costs   this tool's recent cost rows

Secrets never travel back to the browser. A saved secret is reported as
{"saved": true} only; the drawer shows "•••• saved" with a Replace action.
"""

import json
import traceback
from datetime import datetime, timedelta

from flask import jsonify, request

import crypto_box
import integrations_registry as reg
from database import (
    get_db,
    get_tenant_integrations,
    upsert_tenant_integration,
    delete_tenant_integration,
    record_integration_sync,
)

# Tools whose cost already reaches cost_data through an older, still-live path.
# The new mirror skips these so a month is never counted twice.
_LEGACY_MIRROR = {"twilio", "sendgrid", "chatgpt", "openai", "cursor", "atlassian"}

# Atlassian credentials live in cloud_providers and drive the existing cost
# sync; this page reflects that row rather than taking ownership of it.
_EXTERNAL_CREDS = {"atlassian"}

# The legacy twilio/sendgrid mirror from app.py, captured at registration so
# the scheduler's roll-forward can re-run it without importing app.
_legacy_mirror_fn = None


# ── helpers ──────────────────────────────────────────────────────────────────

def _atlassian_row(tenant_id):
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT provider_id, name, enabled FROM cloud_providers "
            "WHERE provider_type='atlassian' AND tenant_id IS ? LIMIT 1",
            (tenant_id,),
        ).fetchone()
        return dict(row) if row else None
    except Exception:
        return None
    finally:
        conn.close()


def _credential_state(tool_id, creds):
    """What the browser is allowed to know about saved credentials."""
    out = {}
    for f in reg.auth_fields(tool_id):
        val = creds.get(f["id"], "")
        if f.get("secret"):
            out[f["id"]] = {"saved": bool(val)}
        else:
            # Non-secret identifiers (org id, workspace) are safe to echo so the
            # drawer can show what is configured.
            out[f["id"]] = {"saved": bool(val), "value": crypto_box.decrypt(val) if val else ""}
    return out


def _teams_summary(settings):
    """Seats and monthly cost from the ChatGPT team editor. No member details:
    the drawer only needs the totals."""
    teams = []
    for t in (settings or {}).get("openai_chatgpt_teams") or []:
        try:
            monthly = float(t.get("monthly") or 0)
        except (TypeError, ValueError):
            monthly = 0.0
        members = len(t.get("members") or [])
        teams.append({"name": t.get("name") or "ChatGPT", "monthly": round(monthly, 2),
                      "seats": int(t.get("seats") or 0) or members, "members": members})
    return {"teams": teams,
            "seats": sum(t["seats"] for t in teams),
            "monthly": round(sum(t["monthly"] for t in teams), 2)}


def _teams_as_plan(summary, cycle):
    """The same total as seats x cost, in the row's own billing cycle, so
    reg.monthly_cost() gives it back to alerts and reminders."""
    seats = summary["seats"] or (1 if summary["monthly"] else 0)
    if not seats:
        return 0, 0.0
    return seats, summary["monthly"] * (12 if cycle == "annual" else 1) / seats


def refresh_chatgpt_row(tenant_id, settings):
    """Copy the team editor's totals onto the saved ChatGPT row, if there is one.

    Budget alerts and renewal reminders read that row, so it has to follow the
    teams whenever they change.
    """
    summary = _teams_summary(settings)
    conn = get_db()
    try:
        row = conn.execute("SELECT id, cycle FROM tenant_integrations "
                           "WHERE tool_id='chatgpt' AND tenant_id IS ?", (tenant_id,)).fetchone()
        if not row:
            return
        seats, cost = _teams_as_plan(summary, row["cycle"])
        conn.execute("UPDATE tenant_integrations SET seats=?, cost=?, connected=? WHERE id=?",
                     (seats, cost, 1 if summary["teams"] else 0, row["id"]))
        conn.commit()
    finally:
        conn.close()


def _month_start():
    return datetime.utcnow().strftime("%Y-%m-01")


def _tool_month_spend(tenant_id):
    """Current-month spend per cloud_provider id, for the connected tools."""
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT cloud_provider, SUM(cost) AS total FROM cost_data "
            "WHERE date >= ? AND tenant_id IS ? GROUP BY cloud_provider",
            (_month_start(), tenant_id),
        ).fetchall()
        return {r["cloud_provider"]: float(r["total"] or 0) for r in rows}
    except Exception:
        return {}
    finally:
        conn.close()


def _mirror_cost(tenant_id, tool_id, row):
    """Write a manual tool's plan cost into cost_data for the current month.

    Only for tools with no legacy mirror; see _LEGACY_MIRROR. Deletes the same
    key first, so re-saving replaces rather than accumulates.
    """
    if tool_id in _LEGACY_MIRROR:
        return
    t = reg.tool(tool_id) or {}
    month = _month_start()
    monthly = reg.monthly_cost(row.get("seats"), row.get("cost"), row.get("cycle"))
    conn = get_db()
    try:
        conn.execute(
            "DELETE FROM cost_data WHERE cloud_provider=? AND date=? AND tenant_id IS ?",
            (tool_id, month, tenant_id),
        )
        if monthly > 0 and row.get("connected"):
            conn.execute(
                "INSERT INTO cost_data (date,resource_group,service_name,resource_type,"
                "resource_name,meter_category,meter_subcategory,cost,currency,subscription_id,"
                "tags,cloud_provider,tenant_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (month, "", t.get("name", tool_id), "Subscription",
                 row.get("plan") or "Subscription", "Subscription", "",
                 monthly, "USD", tool_id, "{}", tool_id, tenant_id),
            )
        conn.commit()
    finally:
        conn.close()


def _safe_error(exc):
    """Message fit to show a user: no key material, bounded length."""
    import re
    msg = str(exc) or type(exc).__name__
    msg = re.sub(r"\b([A-Za-z0-9/+_-]{32,})\b", "[redacted]", msg)
    return msg[:240]


# ── scheduler job ────────────────────────────────────────────────────────────

def _add_months(d, n):
    import calendar
    m0 = d.month - 1 + n
    y, m = d.year + m0 // 12, m0 % 12 + 1
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


def _next_renewal(due, cycle, today):
    """First renewal on or after today, stepping by the billing cycle."""
    step = 12 if (cycle or "monthly") == "annual" else 1
    for _ in range(600):                      # bounded: 50 years of monthly steps
        if due >= today:
            return due
        due = _add_months(due, step)
    return due


def roll_forward_integration_costs():
    """Run from the scheduler tick.

    _mirror_cost only runs when a tool is saved, so without this every manual
    and hand-tracked tool would disappear from Cost Data on the 1st of each
    month until someone re-opened its drawer. This writes the current month's
    row for any connected tool that lacks one, and advances a renewal date that
    has passed by its billing cycle so the next reminder can fire.

    Idempotent: it writes only what is missing, so a 30-minute tick is fine.
    """
    from datetime import date
    conn = get_db()
    try:
        todo, legacy_tenants, renewals = _plan_roll_forward(conn, date.today())
    finally:
        conn.close()

    written = 0
    for tid, tool_id, row in todo:
        # One bad row must not cost every other tenant its month.
        try:
            _mirror_cost(tid, tool_id, row)
            written += 1
        except Exception as exc:
            print("[Integrations] roll-forward failed for %s (tenant %s): %s"
                  % (tool_id, tid, type(exc).__name__))
    for tid in legacy_tenants:
        if _legacy_mirror_fn:
            try:
                _legacy_mirror_fn(tid)
                written += 1
            except Exception as exc:
                print("[Integrations] legacy roll-forward failed for tenant %s: %s"
                      % (tid, type(exc).__name__))
    return {"written": written, "renewals": renewals}


def _plan_roll_forward(conn, today):
    """Advance passed renewals; return (rows to mirror, legacy tenants, renewals)."""
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM tenant_integrations WHERE connected=1").fetchall()]
    month = _month_start()
    todo, legacy_tenants, renew = [], set(), []
    for row in rows:
        tid, tool_id = row.get("tenant_id"), row.get("tool_id")
        monthly = reg.monthly_cost(row.get("seats"), row.get("cost"), row.get("cycle"))
        if monthly > 0:
            have = conn.execute(
                "SELECT 1 FROM cost_data WHERE cloud_provider=? AND date>=? "
                "AND tenant_id IS ? LIMIT 1", (tool_id, month, tid)).fetchone()
            if not have:
                if tool_id in ("twilio", "sendgrid"):
                    legacy_tenants.add(tid)          # app.py's mirror owns these
                elif tool_id not in _LEGACY_MIRROR:
                    todo.append((tid, tool_id, row))  # the rest come from live syncs
        ren = (row.get("renewal") or "").strip()[:10]
        if ren:
            try:
                due = datetime.strptime(ren, "%Y-%m-%d").date()
            except ValueError:
                due = None
            if due and due < today:
                renew.append((row["id"], _next_renewal(due, row.get("cycle"), today)))

    for row_id, new_due in renew:
        conn.execute("UPDATE tenant_integrations SET renewal=? WHERE id=?",
                     (new_due.isoformat(), row_id))
    if renew:
        conn.commit()
    return todo, legacy_tenants, len(renew)


# ── registration ─────────────────────────────────────────────────────────────

def register_integrations_api(app, login_required, current_tenant_id,
                              legacy_manual_mirror=None, get_integration_settings=None,
                              save_integration_settings=None, chatgpt_mirror=None):
    global _legacy_mirror_fn
    _legacy_mirror_fn = legacy_manual_mirror

    def _write_through_legacy(tenant_id, tool_id, row):
        """twilio / sendgrid still mirror their cost from integration_settings;
        keep that column in step so there is exactly one writer."""
        if tool_id not in ("twilio", "sendgrid"):
            return
        if not (get_integration_settings and save_integration_settings and legacy_manual_mirror):
            return
        try:
            monthly = reg.monthly_cost(row.get("seats"), row.get("cost"), row.get("cycle"))
            s = dict(get_integration_settings(tenant_id or 1) or {})
            s["%s_monthly_cost" % tool_id] = monthly if row.get("connected") else 0
            s["%s_enabled" % tool_id] = 1 if row.get("connected") else 0
            save_integration_settings(s, tenant_id or 1)
            legacy_manual_mirror(tenant_id)
        except Exception as exc:
            print("[Integrations] legacy write-through failed for %s: %s"
                  % (tool_id, type(exc).__name__))

    # ---- catalogue + state ----------------------------------------------
    @app.route("/api/integrations", methods=["GET"])
    @login_required
    def api_integrations_list():
        tid = current_tenant_id()
        cat = reg.public_catalogue()
        saved = get_tenant_integrations(tid)
        spend = _tool_month_spend(tid)

        atl = _atlassian_row(tid)
        connected = 0
        seats_total = 0.0
        alerts_on = 0
        tracked = 0.0

        for entry in cat["tools"]:
            tool_id = entry["id"]
            row = saved.get(tool_id) or {}
            creds = row.get("credentials") or {}

            is_connected = bool(row.get("connected"))
            if tool_id == "atlassian":
                # Driven by the Cloud Providers record, not by this page.
                is_connected = bool(atl and atl.get("enabled"))
                entry["external_creds"] = True
                entry["external_hint"] = (
                    "Atlassian credentials are managed on the Cloud Providers page; "
                    "its cost sync reads them from there."
                )

            seats = row.get("seats") or 0
            monthly = reg.monthly_cost(seats, row.get("cost"), row.get("cycle"))
            if entry.get("cost_owner") == "teams":
                summary = _teams_summary(get_integration_settings(tid or 1))
                is_connected = bool(summary["teams"])
                seats, monthly = summary["seats"], summary["monthly"]
                entry["teams"] = summary["teams"]
            actual = spend.get(tool_id, 0.0)

            entry["state"] = {
                "connected": is_connected,
                "plan": row.get("plan") or "",
                "seats": seats,
                "cost": row.get("cost") or 0,
                "cycle": row.get("cycle") or "monthly",
                "renewal": row.get("renewal") or "",
                "owner": row.get("owner") or "",
                "budget": row.get("budget") or 0,
                "alert_on": bool(row.get("alert_on")),
                "remind_on": bool(row.get("remind_on", 1)),
                "last_synced_at": row.get("last_synced_at") or "",
                "last_sync_error": row.get("last_sync_error") or "",
                "estimated_monthly": monthly,
                "actual_monthly": round(actual, 2),
                "credentials": _credential_state(tool_id, creds),
                # Connected, takes an API key, and holds none: the plan and seat
                # figures are the only source of its cost.
                "manual_mode": bool(
                    is_connected and entry.get("api") and not entry.get("external_creds")
                    and not any(creds.get(f["id"]) for f in reg.auth_fields(tool_id))),
            }

            if is_connected:
                connected += 1
                seats_total += float(seats)
                tracked += actual if actual > 0 else monthly
                if row.get("alert_on"):
                    alerts_on += 1

        cat["stats"] = {
            "connected": connected,
            "total": len(cat["tools"]),
            "tracked_monthly": round(tracked, 2),
            "seats": int(seats_total),
            "alerts_on": alerts_on,
        }
        return jsonify(cat)

    # ---- save ------------------------------------------------------------
    @app.route("/api/integrations/<tool_id>", methods=["PUT"])
    @login_required
    def api_integrations_save(tool_id):
        t = reg.tool(tool_id)
        if not t:
            return jsonify({"error": "Unknown integration"}), 404
        tid = current_tenant_id()
        body = request.get_json(silent=True) or {}

        # A field the caller did not send keeps its saved value. Replacing the
        # whole row instead would mean a save that omits alert_on and budget
        # silently switches the budget alert off -- the drawer always posts
        # every field, but nothing else should have to.
        prev = get_tenant_integrations(tid).get(tool_id) or {}

        def _num(key):
            raw = body.get(key) if key in body else prev.get(key)
            try:
                return float(raw or 0)
            except (TypeError, ValueError):
                return 0.0

        def _text(key, limit):
            raw = body.get(key) if key in body else prev.get(key)
            return (raw or "").strip()[:limit]

        def _flag(key, default=False):
            if key in body:
                return bool(body.get(key))
            return bool(prev.get(key, default))

        cycle = body.get("cycle") if "cycle" in body else prev.get("cycle")
        fields = {
            "plan": _text("plan", 120),
            "seats": _num("seats"),
            "cost": _num("cost"),
            "cycle": "annual" if cycle == "annual" else "monthly",
            "renewal": _text("renewal", 32),
            "owner": _text("owner", 200),
            "budget": _num("budget"),
            "alert_on": _flag("alert_on"),
            "remind_on": _flag("remind_on", True),
            "connected": True,
        }

        if t.get("cost_owner") == "teams":
            # Whatever seats or cost the caller sent, the teams decide.
            summary = _teams_summary(get_integration_settings(tid or 1))
            if not summary["teams"]:
                return jsonify({"error": "Add at least one %s team first. Seats and cost "
                                         "come from the team editor." % t["name"]}), 400
            fields["seats"], fields["cost"] = _teams_as_plan(summary, fields["cycle"])
        elif t.get("manual") and fields["seats"] <= 0 and fields["cost"] <= 0:
            return jsonify({"error": "This tool has no billing API, so plan and "
                                     "seat details are required."}), 400

        # ---- credentials
        creds = dict(prev.get("credentials") or {})
        incoming = body.get("credentials") or {}
        missing = []
        held = 0
        for f in reg.auth_fields(tool_id):
            fid = f["id"]
            if fid in incoming:
                val = (incoming.get(fid) or "").strip()
                if val:
                    creds[fid] = crypto_box.encrypt(val) if f.get("secret") else val
                elif f.get("secret"):
                    pass            # blank means "keep the saved secret"
                else:
                    creds[fid] = ""
            if f.get("req") and tool_id not in _EXTERNAL_CREDS:
                if creds.get(fid):
                    held += 1
                else:
                    missing.append(f["label"])

        # An API tool saved with no credentials at all is tracked by hand.
        # Not every customer can obtain a key -- Anthropic's Admin key needs a
        # team organisation, for one -- and a tool whose spend we cannot record
        # at all is worse than one recorded from its plan. Credentials that are
        # only partly filled stay an error: that is a slip, not a choice.
        manual_fallback = bool(missing) and held == 0 and not t.get("manual")
        if manual_fallback:
            if fields["seats"] <= 0 and fields["cost"] <= 0:
                return jsonify({"error":
                                "Enter %s, or fill in seats and cost per seat to "
                                "track %s by hand."
                                % (" and ".join(missing), t["name"])}), 400
            missing = []

        if missing and not t.get("manual"):
            return jsonify({"error": "Required: %s" % ", ".join(missing)}), 400

        upsert_tenant_integration(tid, tool_id, fields, credentials=creds)

        row = dict(fields)
        _mirror_cost(tid, tool_id, row)
        _write_through_legacy(tid, tool_id, row)

        return jsonify({"ok": True,
                        "manual_mode": bool(manual_fallback),
                        "estimated_monthly":
                        reg.monthly_cost(fields["seats"], fields["cost"], fields["cycle"])})

    # ---- test ------------------------------------------------------------
    @app.route("/api/integrations/<tool_id>/test", methods=["POST"])
    @login_required
    def api_integrations_test(tool_id):
        t = reg.tool(tool_id)
        if not t:
            return jsonify({"error": "Unknown integration"}), 404
        if t.get("manual"):
            return jsonify({"ok": False,
                            "message": "%s has no API to test against." % t["name"]}), 400

        tid = current_tenant_id()
        saved = (get_tenant_integrations(tid).get(tool_id) or {}).get("credentials") or {}
        # A test before the first save uses the values in the drawer.
        incoming = (request.get_json(silent=True) or {}).get("credentials") or {}
        creds = {}
        for f in reg.auth_fields(tool_id):
            fid = f["id"]
            val = (incoming.get(fid) or "").strip()
            if not val:
                try:
                    val = crypto_box.decrypt(saved.get(fid, ""))
                except Exception:
                    # Key lost, rotated or malformed. The value is unreadable, so
                    # the only way forward is for the user to enter it again.
                    return jsonify({"ok": False, "message":
                                    "The saved %s can no longer be decrypted. Use Replace "
                                    "to enter it again." % f["label"]})
            creds[fid] = val

        from integrations_sync import test_connection
        try:
            ok, message = test_connection(tool_id, creds)
        except Exception as exc:
            return jsonify({"ok": False, "message": _safe_error(exc)})
        return jsonify({"ok": bool(ok), "message": message})

    # ---- sync ------------------------------------------------------------
    @app.route("/api/integrations/<tool_id>/sync", methods=["POST"])
    @login_required
    def api_integrations_sync(tool_id):
        t = reg.tool(tool_id)
        if not t:
            return jsonify({"error": "Unknown integration"}), 404
        tid = current_tenant_id()

        if t.get("sync") == "manual":
            return jsonify({"ok": False, "message":
                            "%s has no billing API. Its cost comes from the plan "
                            "and seat count you entered." % t["name"]}), 400
        if t.get("sync") == "pending":
            return jsonify({"ok": False, "message":
                            "A live sync for %s hasn't been built yet. Plan and seat "
                            "details are still tracked." % t["name"]}), 400

        from integrations_sync import run_sync
        try:
            message = run_sync(tool_id, tid)
            record_integration_sync(tid, tool_id, error=None)
            return jsonify({"ok": True, "message": message,
                            "last_synced_at": datetime.utcnow().isoformat()})
        except Exception as exc:
            err = _safe_error(exc)
            record_integration_sync(tid, tool_id, error=err)
            return jsonify({"ok": False, "message": err}), 200

    # ---- disconnect ------------------------------------------------------
    @app.route("/api/integrations/<tool_id>", methods=["DELETE"])
    @login_required
    def api_integrations_disconnect(tool_id):
        if not reg.tool(tool_id):
            return jsonify({"error": "Unknown integration"}), 404
        tid = current_tenant_id()
        if reg.tool(tool_id).get("cost_owner") == "teams":
            # The teams are the subscription. Leaving them would keep the tool
            # connected and re-add its cost on the next scheduler tick.
            try:
                save_integration_settings(
                    {"openai_chatgpt_teams": "", "openai_chatgpt_members": "",
                     "openai_chatgpt_monthly": 0, "openai_chatgpt_seats": 0}, tid or 1)
                chatgpt_mirror(tid)          # no teams left: clears this month's rows
            except Exception as exc:
                return jsonify({"error": _safe_error(exc)}), 500
        delete_tenant_integration(tid, tool_id)
        _mirror_cost(tid, tool_id, {"connected": False})
        _write_through_legacy(tid, tool_id, {"connected": False, "seats": 0, "cost": 0})
        return jsonify({"ok": True})

    # ---- costs -----------------------------------------------------------
    @app.route("/api/integrations/<tool_id>/costs", methods=["GET"])
    @login_required
    def api_integrations_costs(tool_id):
        if not reg.tool(tool_id):
            return jsonify({"error": "Unknown integration"}), 404
        tid = current_tenant_id()
        since = (datetime.utcnow() - timedelta(days=90)).strftime("%Y-%m-%d")
        conn = get_db()
        try:
            rows = conn.execute(
                "SELECT date, service_name, resource_name, SUM(cost) AS cost "
                "FROM cost_data WHERE cloud_provider=? AND date >= ? AND tenant_id IS ? "
                "GROUP BY date, service_name, resource_name ORDER BY date DESC LIMIT 500",
                (tool_id, since, tid),
            ).fetchall()
            out = [{"date": str(r["date"]), "service": r["service_name"],
                    "resource": r["resource_name"], "cost": round(float(r["cost"] or 0), 2)}
                   for r in rows]
        except Exception as exc:
            return jsonify({"error": _safe_error(exc)}), 500
        finally:
            conn.close()
        return jsonify({"rows": out, "total": round(sum(r["cost"] for r in out), 2)})
