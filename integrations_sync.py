"""Per-provider connection tests and syncs for the Integrations page.

Two entry points:

    test_connection(tool_id, creds) -> (ok: bool, message: str)
        A read-only call against the provider that proves the credentials work.
        Never writes anything, never costs the customer money.

    run_sync(tool_id, tenant_id) -> message: str
        Pulls real usage/cost. Only defined for tools whose registry entry says
        sync="live"; the API refuses the others before reaching this module.

What each provider can actually give us is recorded in integrations_registry
under `sync`. The honest summary, verified against each provider's published
API surface:

  live      atlassian, cursor, openai   -- existing fetchers already in the app
  manual    chatgpt, canva, framer, saleshandy, maildoso
            No billing API is published for these. Canva, Framer, SalesHandy and
            Maildoso expose nothing; ChatGPT workspace seats are not readable
            from the OpenAI API and are tracked through the existing teams UI.
  pending   bitbucket, docker, claude, perplexity, figma, slack, zoom, twilio,
            sendgrid
            These DO have usable admin/usage APIs and can be tested here, but
            no cost adapter has been written and verified against a live
            account yet, so the UI says so rather than offering a button that
            silently does nothing.
"""

import requests

TIMEOUT = 20


class SyncError(Exception):
    pass


def _hdr(token, scheme="Bearer", extra=None):
    h = {"Authorization": "%s %s" % (scheme, token), "Accept": "application/json"}
    if extra:
        h.update(extra)
    return h


def _detail(resp, limit=220):
    """The provider's own explanation, if it sent one.

    A bare status code tells the user nothing they can act on. Every provider
    here returns a message in the body; the shapes differ, so try the common
    ones and fall back to the raw text.
    """
    try:
        body = resp.json()
    except ValueError:
        body = None
    msg = None
    if isinstance(body, dict):
        for key in ("error", "message", "error_description", "detail", "errorMessage"):
            val = body.get(key)
            if isinstance(val, str) and val.strip():
                msg = val
                break
            if isinstance(val, dict):
                inner = val.get("message") or val.get("detail") or val.get("type")
                if isinstance(inner, str) and inner.strip():
                    msg = inner
                    break
        if msg is None:
            errs = body.get("errors")
            if isinstance(errs, list) and errs:
                first = errs[0]
                if isinstance(first, dict):
                    msg = first.get("message") or first.get("detail")
                elif isinstance(first, str):
                    msg = first
    if msg is None and isinstance(body, str) and body.strip():
        msg = body
    if msg is None:
        msg = (resp.text or "").strip()
    msg = " ".join(str(msg).split())
    if not msg:
        return ""
    if len(msg) > limit:
        msg = msg[:limit].rstrip() + "…"
    return " " + msg


def _result(resp, ok_msg, what):
    if resp.status_code in (200, 201, 204):
        return True, ok_msg
    if resp.status_code in (401, 403):
        return False, "%s rejected the credentials (HTTP %d).%s" % (
            what, resp.status_code, _detail(resp))
    if resp.status_code == 404:
        return False, "%s: not found (HTTP 404) — check the account/org identifier.%s" % (
            what, _detail(resp))
    return False, "%s returned HTTP %d.%s" % (what, resp.status_code, _detail(resp))


# ── connection tests ─────────────────────────────────────────────────────────

def _test_atlassian(c):
    r = requests.get("https://api.atlassian.com/admin/v1/orgs/%s/directories" % c.get("org", ""),
                     headers=_hdr(c.get("token", "")), timeout=TIMEOUT)
    return _result(r, "Atlassian organization reachable.", "Atlassian")


def _test_bitbucket(c):
    r = requests.get("https://api.bitbucket.org/2.0/workspaces/%s" % c.get("ws", ""),
                     headers=_hdr(c.get("token", "")), timeout=TIMEOUT)
    return _result(r, "Bitbucket workspace reachable.", "Bitbucket")


def _test_cursor(c):
    r = requests.get("https://api.cursor.com/teams/members",
                     auth=(c.get("token", ""), ""), timeout=TIMEOUT)
    return _result(r, "Cursor team reachable.", "Cursor")


def _test_openai(c):
    r = requests.get("https://api.openai.com/v1/organization/projects?limit=1",
                     headers=_hdr(c.get("token", "")), timeout=TIMEOUT)
    if r.status_code == 401:
        return False, "OpenAI rejected the key. Usage and cost need an Admin key (sk-admin-…)."
    return _result(r, "OpenAI organization reachable.", "OpenAI")


def _test_claude(c):
    # The Admin API derives the organisation from the key, so there is no org
    # path segment. It accepts an Admin API key (sk-ant-admin…) or an
    # organisation-scoped key; a standard or workspace-scoped key is refused.
    r = requests.get("https://api.anthropic.com/v1/organizations/users?limit=1",
                     headers={"x-api-key": c.get("token", ""),
                              "anthropic-version": "2023-06-01",
                              "Accept": "application/json"},
                     timeout=TIMEOUT)
    if r.status_code == 401:
        return False, ("Anthropic does not recognise this key (HTTP 401). Check it was "
                       "copied in full and has not been revoked.%s" % _detail(r))
    if r.status_code == 403:
        # The key authenticated and was then refused: it is valid but is not an
        # admin credential. This is the usual mistake -- a standard sk-ant-api…
        # key pasted where an Admin key belongs.
        extra = ""
        tok = (c.get("token") or "").strip()
        if tok and not tok.startswith("sk-ant-admin"):
            extra = " The key you entered does not start with \"sk-ant-admin\"."
        return False, ("This key is valid but is not an Admin key (HTTP 403). The usage "
                       "& cost API needs one from Console → Settings → Admin keys; a "
                       "standard or workspace-scoped API key cannot read it.%s%s"
                       % (extra, _detail(r)))
    return _result(r, "Anthropic organization reachable.", "Anthropic")


def _test_figma(c):
    r = requests.get("https://api.figma.com/v1/me",
                     headers={"X-Figma-Token": c.get("token", ""), "Accept": "application/json"},
                     timeout=TIMEOUT)
    return _result(r, "Figma token valid.", "Figma")


def _test_slack(c):
    r = requests.get("https://slack.com/api/auth.test",
                     headers=_hdr(c.get("token", "")), timeout=TIMEOUT)
    if r.status_code == 200:
        body = r.json() if r.content else {}
        if body.get("ok"):
            return True, "Slack workspace '%s' reachable." % (body.get("team") or "")
        return False, "Slack rejected the token: %s" % (body.get("error") or "unknown error")
    return _result(r, "Slack reachable.", "Slack")


def _test_zoom(c):
    r = requests.post("https://zoom.us/oauth/token",
                      params={"grant_type": "account_credentials",
                              "account_id": c.get("acct", "")},
                      auth=(c.get("cid", ""), c.get("secret", "")), timeout=TIMEOUT)
    if r.status_code == 200:
        return True, "Zoom Server-to-Server OAuth succeeded."
    return _result(r, "Zoom reachable.", "Zoom")


def _test_twilio(c):
    sid = c.get("sid", "")
    r = requests.get("https://api.twilio.com/2010-04-01/Accounts/%s.json" % sid,
                     auth=(sid, c.get("token", "")), timeout=TIMEOUT)
    return _result(r, "Twilio account reachable.", "Twilio")


def _test_sendgrid(c):
    r = requests.get("https://api.sendgrid.com/v3/scopes",
                     headers=_hdr(c.get("token", "")), timeout=TIMEOUT)
    return _result(r, "SendGrid API key valid.", "SendGrid")


def _test_docker(c):
    # Hub does not accept an access token as a Bearer credential directly: it is
    # exchanged for a short-lived JWT, with the organization name as identifier.
    # A successful exchange is the proof. What the token may read depends on the
    # scopes it was given, so no further endpoint is called.
    r = requests.post("https://hub.docker.com/v2/auth/token",
                      json={"identifier": c.get("org", ""), "secret": c.get("token", "")},
                      timeout=TIMEOUT)
    if r.status_code == 401:
        return False, ("Docker Hub rejected the credentials (HTTP 401). Check the organization "
                       "name, and that this is an organization access token, not a personal one.")
    return _result(r, "Docker Hub accepted the organization token.", "Docker Hub")


def _test_chatgpt(c):
    # The ChatGPT workspace (Business/Enterprise) has no public seat/billing API.
    return False, ("ChatGPT workspace seats are not exposed by any public API. "
                   "Enter the plan and seat count instead.")


def _test_perplexity(c):
    # Perplexity publishes no read-only validation endpoint; the only call that
    # would prove the key works is a billable completion, so we don't make one.
    return False, ("Perplexity has no free validation endpoint — testing a key "
                   "would issue a billable request. Save it and use the usage "
                   "page to confirm.")


_TESTS = {
    "atlassian": _test_atlassian, "bitbucket": _test_bitbucket, "cursor": _test_cursor,
    "openai": _test_openai, "claude": _test_claude, "figma": _test_figma,
    "slack": _test_slack, "zoom": _test_zoom, "twilio": _test_twilio,
    "sendgrid": _test_sendgrid, "docker": _test_docker, "chatgpt": _test_chatgpt,
    "perplexity": _test_perplexity,
}


def test_connection(tool_id, creds):
    fn = _TESTS.get(tool_id)
    if not fn:
        return False, "No connection test is available for this integration."
    # Only the fields the registry marks req: an optional one left blank is not
    # a reason to refuse the test.
    import integrations_registry as _reg
    # Walk the registry, not the payload: a required field missing from the
    # request altogether is just as unusable as one left blank.
    required = [f["id"] for f in _reg.auth_fields(tool_id) if f.get("req")]
    missing = [k for k in required if not (creds.get(k) or "")]
    if missing:
        return False, "Fill in every required credential field before testing."
    try:
        return fn(creds)
    except requests.exceptions.Timeout:
        return False, "The provider did not respond within %ds." % TIMEOUT
    except requests.exceptions.RequestException as exc:
        return False, "Could not reach the provider: %s" % type(exc).__name__


# ── syncs ────────────────────────────────────────────────────────────────────

def _sync_cursor(tenant_id):
    from cursor_fetcher import sync_cursor
    res = sync_cursor(tenant_id) or {}
    return "Cursor synced: %s member(s)." % res.get("members", res.get("count", "?"))


def _sync_openai(tenant_id):
    import app as _app
    res = _app._fetch_openai_costs(tenant_id, days=30)
    return "OpenAI synced: %s record(s) (%s → %s)." % (
        res.get("inserted"), res.get("date_from"), res.get("date_to"))


def _sync_atlassian(tenant_id):
    """Same DELETE-then-INSERT the auto-sync loop does (app.py, ATLASSIAN
    branch): fetch_atlassian_costs only returns tuples, it persists nothing,
    so a sync that merely called it reported a count and wrote no rows."""
    from datetime import datetime
    from database import (get_cloud_providers, get_cloud_provider, get_db,
                          update_cloud_provider_sync_time)
    from atlassian_fetcher import fetch_atlassian_costs
    provs = [p for p in (get_cloud_providers(tenant_id=tenant_id) or [])
             if p.get("provider_type") == "atlassian" and p.get("enabled")]
    if not provs:
        raise SyncError("No Atlassian provider is configured on the Cloud Providers page.")

    month_start = datetime.utcnow().strftime("%Y-%m-01")
    today = datetime.utcnow().strftime("%Y-%m-%d")
    total = 0
    for p in provs:
        # The list query deliberately omits credentials; fetch the full row.
        full = get_cloud_provider(p["id"], tenant_id=tenant_id) or p
        try:
            records = fetch_atlassian_costs(full, "", "") or []
        except Exception as exc:
            update_cloud_provider_sync_time(p["id"], error=str(exc)[:240])
            raise
        conn = get_db()
        try:
            conn.execute(
                "DELETE FROM cost_data WHERE date>=? AND date<=? AND cloud_provider='atlassian' "
                "AND subscription_id=? AND tenant_id IS ?",
                (month_start, today, full.get("provider_id"), tenant_id))
            if records:
                conn.executemany(
                    "INSERT INTO cost_data (date,resource_group,service_name,resource_type,"
                    "resource_name,meter_category,meter_subcategory,cost,currency,subscription_id,"
                    "tags,cloud_provider,tenant_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [tuple(r) + (tenant_id,) for r in records])
            conn.commit()
        finally:
            conn.close()
        update_cloud_provider_sync_time(p["id"], error=None)
        total += len(records)
    return "Atlassian synced: %d cost record(s)." % total


_SYNCS = {"cursor": _sync_cursor, "openai": _sync_openai, "atlassian": _sync_atlassian}


def run_sync(tool_id, tenant_id):
    fn = _SYNCS.get(tool_id)
    if not fn:
        raise SyncError("No sync adapter exists for this integration yet.")
    return fn(tenant_id)
