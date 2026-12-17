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


def _result(resp, ok_msg, what):
    if resp.status_code in (200, 201, 204):
        return True, ok_msg
    if resp.status_code in (401, 403):
        return False, "%s rejected the credentials (HTTP %d)." % (what, resp.status_code)
    if resp.status_code == 404:
        return False, "%s: not found (HTTP 404) — check the account/org identifier." % what
    return False, "%s returned HTTP %d." % (what, resp.status_code)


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
    r = requests.get("https://api.anthropic.com/v1/organizations/users?limit=1",
                     headers={"x-api-key": c.get("token", ""),
                              "anthropic-version": "2023-06-01",
                              "Accept": "application/json"},
                     timeout=TIMEOUT)
    if r.status_code == 401:
        return False, "Anthropic rejected the key. The usage & cost API needs an Admin key."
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
    r = requests.get("https://hub.docker.com/v2/orgs/%s" % c.get("org", ""),
                     headers=_hdr(c.get("token", ""), scheme="Bearer"), timeout=TIMEOUT)
    return _result(r, "Docker organization reachable.", "Docker Hub")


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
    missing = [k for k, v in creds.items() if not v]
    if missing:
        return False, "Fill in every credential field before testing."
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
    from database import get_cloud_providers
    from atlassian_fetcher import fetch_atlassian_costs
    provs = [p for p in (get_cloud_providers(tenant_id=tenant_id) or [])
             if p.get("provider_type") == "atlassian"]
    if not provs:
        raise SyncError("No Atlassian provider is configured on the Cloud Providers page.")
    total = 0
    for p in provs:
        total += len(fetch_atlassian_costs(p, "", "") or [])
    return "Atlassian synced: %d cost record(s)." % total


_SYNCS = {"cursor": _sync_cursor, "openai": _sync_openai, "atlassian": _sync_atlassian}


def run_sync(tool_id, tenant_id):
    fn = _SYNCS.get(tool_id)
    if not fn:
        raise SyncError("No sync adapter exists for this integration yet.")
    return fn(tenant_id)
