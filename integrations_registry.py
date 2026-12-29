"""The integrations catalogue: one entry per tool, no UI code required to add one.

Everything the Integrations page renders -- name, category, billing model,
description, feature list, NEW flag, credential fields and logo -- comes from
here. The frontend fetches it from /api/integrations, so adding a tool means
adding a dict below and dropping an SVG in static/integrations/.

`sync` records what the backend can actually pull for a tool today:
    "live"    an adapter exists and Sync now really syncs
    "manual"  the provider has no usable billing API; cost comes from
              plan x seats entered by the user
    "pending" the provider does have a usable API, but the adapter has not
              been written and verified yet -- the UI says so rather than
              offering a Sync button that does nothing
"""

CATEGORIES = ["AI", "Dev tools", "Design", "Communication", "Email & Sales"]

# Credential field definitions. `secret` fields are encrypted at rest and are
# never returned to the browser -- the API reports them as saved / not saved.
AUTH = {
    "atlassian": [
        {"id": "org", "label": "Organization ID", "mono": True, "req": True},
        {"id": "token", "label": "Admin API key", "secret": True, "req": True,
         "hint": "admin.atlassian.com → Settings → API keys"},
    ],
    "bitbucket": [
        {"id": "ws", "label": "Workspace ID", "mono": True, "req": True},
        {"id": "token", "label": "Workspace access token", "secret": True, "req": True},
    ],
    "cursor": [
        {"id": "token", "label": "Admin API key", "secret": True, "req": True,
         "hint": "Cursor dashboard → Settings → Advanced → Admin API keys"},
    ],
    "openai": [
        {"id": "org", "label": "Organization ID", "mono": True, "req": True, "ph": "org-…"},
        {"id": "token", "label": "Admin API key", "secret": True, "req": True, "ph": "sk-admin-…",
         "hint": "Requires an Admin key to read usage and costs."},
    ],
    "claude": [
        # Not required: the Admin API identifies the organisation from the key
        # itself, so this is a label for your own reference only.
        {"id": "org", "label": "Organization ID (optional)", "mono": True, "req": False,
         "hint": "For your reference only — Anthropic identifies the org from the key."},
        {"id": "token", "label": "Admin API key", "secret": True, "req": True, "ph": "sk-ant-admin…",
         "hint": "Console → Settings → Admin keys. Used for the usage & cost API."},
    ],
    "perplexity": [
        {"id": "token", "label": "API key", "secret": True, "req": True, "ph": "pplx-…",
         "hint": "Tracks API usage. Pro seats can be added under Plan & seats."},
    ],
    "figma": [
        {"id": "org", "label": "Organization ID", "mono": True, "req": True},
        {"id": "token", "label": "Access token", "secret": True, "req": True},
    ],
    "slack": [
        {"id": "token", "label": "Admin user token", "secret": True, "req": True, "ph": "xoxp-…",
         "hint": "Needs admin scope to read billable seat info."},
    ],
    "zoom": [
        {"id": "acct", "label": "Account ID", "mono": True, "req": True},
        {"id": "cid", "label": "Client ID", "mono": True, "req": True},
        {"id": "secret", "label": "Client secret", "secret": True, "req": True,
         "hint": "Server-to-Server OAuth app with billing:read scope."},
    ],
    "twilio": [
        {"id": "sid", "label": "Account SID", "mono": True, "req": True, "ph": "AC…"},
        {"id": "token", "label": "Auth token", "secret": True, "req": True},
    ],
    "sendgrid": [
        {"id": "token", "label": "API key", "secret": True, "req": True, "ph": "SG.…",
         "hint": "Read-only access to Stats and Billing is enough."},
    ],
    "docker": [
        {"id": "org", "label": "Organization name", "mono": True, "req": True},
        {"id": "token", "label": "Organization access token", "secret": True, "req": True,
         "hint": "An organization token, not a personal one: personal tokens belong to a username."},
    ],
}

TOOLS = [
    # ── Dev tools ────────────────────────────────────────────────────────────
    {"id": "atlassian", "name": "Atlassian", "sub": "Jira · Confluence", "cat": "Dev tools",
     "bill": "Per seat", "sync": "live",
     "desc": "Per-user licence costs across Jira, Confluence and other Atlassian Cloud products.",
     "feats": ["Per-user cost", "Product split", "Inactive users"]},
    {"id": "bitbucket", "name": "Bitbucket", "sub": "Code hosting", "cat": "Dev tools",
     "bill": "Per seat + minutes", "sync": "pending",
     "desc": "Seat costs and Pipelines build-minute usage for your workspace.",
     "feats": ["Build minutes", "PR cost comments", "Webhooks"]},
    {"id": "docker", "name": "Docker", "sub": "Docker Hub & Desktop", "cat": "Dev tools",
     "bill": "Per seat", "is_new": True, "sync": "pending",
     "desc": "Docker Business / Team seats and Hub usage for your organization.",
     "feats": ["Seat tracking", "Pull limits", "Renewal alerts"]},

    # ── AI ───────────────────────────────────────────────────────────────────
    {"id": "cursor", "name": "Cursor", "sub": "AI code editor", "cat": "AI",
     "bill": "Per seat + usage", "sync": "live",
     "desc": "Team seats plus usage-based requests beyond the included quota.",
     "feats": ["Seat cost", "Usage metrics", "AI spend alerts"]},
    {"id": "claude", "name": "Claude", "sub": "Anthropic · Team & API", "cat": "AI",
     "bill": "Per seat + tokens", "is_new": True, "sync": "pending",
     "desc": "Claude Team / Enterprise seats and API token spend by model and workspace.",
     "feats": ["Token usage", "Model breakdown", "Seat cost"]},
    {"id": "openai", "name": "OpenAI", "sub": "API platform", "cat": "AI",
     "bill": "Usage-based", "sync": "live",
     "desc": "API costs by project, model and API key from the OpenAI usage API.",
     "feats": ["API cost", "Token usage", "Model breakdown"]},
    {"id": "chatgpt", "name": "ChatGPT", "sub": "Business / Enterprise", "cat": "AI",
     "bill": "Per seat", "dark": True, "manual": True, "sync": "manual",
     # Seats and cost belong to the team editor (integration_settings), which
     # splits them per member. The drawer shows those figures, never edits them.
     "cost_owner": "teams",
     "desc": "ChatGPT workspace seats with per-member allocation.",
     "feats": ["Seat cost", "Per-member split", "Unused seats"]},
    {"id": "perplexity", "name": "Perplexity AI", "sub": "Pro & API", "cat": "AI",
     "bill": "Per seat + usage", "is_new": True, "sync": "pending",
     "desc": "Perplexity Pro / Enterprise seats and Sonar API usage.",
     "feats": ["API usage", "Seat cost", "Spend alerts"]},

    # ── Design ───────────────────────────────────────────────────────────────
    {"id": "figma", "name": "Figma", "sub": "Design & prototyping", "cat": "Design",
     "bill": "Per seat", "is_new": True, "sync": "pending",
     "desc": "Full and Dev seats across your Figma organization with idle-seat detection.",
     "feats": ["Seat types", "Idle seats", "Renewal alerts"]},
    {"id": "canva", "name": "Canva Pro", "sub": "Graphic design", "cat": "Design",
     "bill": "Per seat", "is_new": True, "manual": True, "sync": "manual",
     "desc": "Canva Pro / Teams subscription tracked by plan and seat count.",
     "feats": ["Seat cost", "Renewal reminder", "Owner tracking"]},
    {"id": "framer", "name": "Framer", "sub": "Website builder", "cat": "Design",
     "bill": "Per site + seat", "is_new": True, "manual": True, "sync": "manual",
     "desc": "Framer site plans and editor seats tracked against budget.",
     "feats": ["Site plans", "Editor seats", "Renewal reminder"]},

    # ── Communication ────────────────────────────────────────────────────────
    {"id": "slack", "name": "Slack", "sub": "Team messaging", "cat": "Communication",
     "bill": "Per active user", "is_new": True, "sync": "pending",
     "desc": "Billable active members and fair-billing credits for your workspace.",
     "feats": ["Active users", "Fair-billing", "Seat trend"]},
    {"id": "zoom", "name": "Zoom", "sub": "Meetings & Phone", "cat": "Communication",
     "bill": "Per licence", "is_new": True, "sync": "pending",
     "desc": "Licensed users, add-ons and plan usage for your Zoom account.",
     "feats": ["Licence count", "Add-ons", "Unused licences"]},
    {"id": "twilio", "name": "Twilio", "sub": "SMS & Voice", "cat": "Communication",
     "bill": "Usage-based", "sync": "pending",
     "desc": "SMS, voice and messaging spend by sub-account and product.",
     "feats": ["Usage cost", "SMS / voice split", "Spend alerts"]},

    # ── Email & Sales ────────────────────────────────────────────────────────
    {"id": "sendgrid", "name": "SendGrid", "sub": "Email delivery", "cat": "Email & Sales",
     "bill": "Plan + overage", "sync": "pending",
     "desc": "Email volume against plan limits with delivery metrics.",
     "feats": ["Email volume", "Delivery metrics", "Overage alerts"]},
    {"id": "saleshandy", "name": "SalesHandy", "sub": "Cold email outreach", "cat": "Email & Sales",
     "bill": "Per seat", "is_new": True, "manual": True, "sync": "manual",
     "mono": "S", "color": "#1d4ed8",
     "desc": "SalesHandy plan, sender seats and email credits.",
     "feats": ["Seat cost", "Credits", "Renewal reminder"]},
    {"id": "maildoso", "name": "Maildoso", "sub": "Inbox & domain setup", "cat": "Email & Sales",
     "bill": "Per mailbox", "is_new": True, "manual": True, "sync": "manual",
     "mono": "M", "color": "#7c3aed",
     "desc": "Mailbox and domain costs for your outbound email infrastructure.",
     "feats": ["Mailbox count", "Domain costs", "Renewal reminder"]},
]

BY_ID = {t["id"]: t for t in TOOLS}

# Plain (non-secret) plan fields every tool shares.
PLAN_FIELDS = ("plan", "seats", "cost", "cycle", "renewal", "owner", "budget")
BOOL_FIELDS = ("alert", "remind")


def tool(tool_id):
    return BY_ID.get(tool_id)


def auth_fields(tool_id):
    """Credential fields for a tool; manual tools have none."""
    t = BY_ID.get(tool_id)
    if not t or t.get("manual"):
        return []
    return AUTH.get(tool_id, [])


def secret_field_ids(tool_id):
    return [f["id"] for f in auth_fields(tool_id) if f.get("secret")]


def is_api_tool(tool_id):
    return bool(auth_fields(tool_id))


def public_catalogue():
    """The registry as the frontend consumes it. Contains no credentials."""
    out = []
    for t in TOOLS:
        entry = dict(t)
        entry["auth"] = auth_fields(t["id"])
        entry["api"] = is_api_tool(t["id"])
        out.append(entry)
    return {"categories": CATEGORIES, "tools": out}


def monthly_cost(seats, cost_per_seat, cycle):
    """Annual plans are divided across 12 months, matching the drawer's estimate."""
    try:
        seats = float(seats or 0)
        cost_per_seat = float(cost_per_seat or 0)
    except (TypeError, ValueError):
        return 0.0
    total = seats * cost_per_seat
    if (cycle or "monthly") == "annual":
        total = total / 12.0
    return round(total, 2)
