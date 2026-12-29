"""Connection validation for the Add Cloud Provider wizard.

Runs the four checks the wizard displays -- authenticate, permissions,
discover accounts, fetch sample cost data -- against the real provider APIs
and returns per-check status, duration and error message, plus the headline
stats shown in the success panel.

Nothing here logs, returns or echoes a secret: only booleans, counts, totals
and provider-side error strings leave this module. Error strings from the SDKs
are truncated and scrubbed of anything that looks like a key before returning.
"""

import re
import time
from datetime import date, datetime, timedelta

CHECK_LABELS = [
    ("authenticate", "Authenticating credentials"),
    ("permissions",  "Verifying permissions"),
    ("discover",     "Discovering accounts"),
    ("sample",       "Fetching sample cost data"),
]

# Anything resembling a long opaque token / key / secret is redacted before an
# upstream error message is handed back to the browser.
_SECRETISH = re.compile(
    r"(?i)\b([A-Za-z0-9/+_-]{32,})\b"
)


_GUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _clean_error(exc, limit=240):
    """Turn an exception into a short, secret-free message."""
    msg = str(exc) or exc.__class__.__name__
    msg = msg.replace("\n", " ").strip()
    msg = _SECRETISH.sub("[redacted]", msg)
    if len(msg) > limit:
        msg = msg[: limit - 1].rstrip() + "…"
    return msg


def _month_start(d):
    return d.replace(day=1)


def _fmt_money(amount, currency="USD"):
    sym = {"USD": "$", "EUR": "€", "GBP": "£", "INR": "₹"}.get((currency or "USD").upper(), "")
    try:
        return f"{sym}{float(amount):,.2f}" if sym else f"{float(amount):,.2f} {currency}"
    except (TypeError, ValueError):
        return "—"


def _span_label(earliest):
    """'13 months' / '4 months' / '18 days' from the earliest date seen."""
    if not earliest:
        return "—"
    if isinstance(earliest, str):
        try:
            earliest = datetime.strptime(earliest[:10], "%Y-%m-%d").date()
        except ValueError:
            return "—"
    days = (date.today() - earliest).days
    if days < 0:
        return "—"
    if days < 60:
        return f"{days} days"
    months = round(days / 30.44)
    return f"{months} months"


class _Runner:
    """Times each check and records ok / fail / skipped in wizard order."""

    def __init__(self):
        self.results = {}
        self.aborted = False

    def run(self, key, fn):
        if self.aborted:
            self.results[key] = {"status": "skipped", "duration_ms": 0,
                                 "error": "Skipped — an earlier check failed"}
            return None
        t0 = time.time()
        try:
            value = fn()
            self.results[key] = {"status": "ok",
                                 "duration_ms": int((time.time() - t0) * 1000),
                                 "error": None}
            return value
        except Exception as exc:
            self.results[key] = {"status": "fail",
                                 "duration_ms": int((time.time() - t0) * 1000),
                                 "error": _clean_error(exc)}
            self.aborted = True
            return None

    def payload(self, stats):
        checks = []
        for key, label in CHECK_LABELS:
            r = self.results.get(key, {"status": "skipped", "duration_ms": 0,
                                       "error": "Skipped — an earlier check failed"})
            checks.append({"key": key, "label": label, **r})
        return {
            "ok": all(c["status"] == "ok" for c in checks),
            "checks": checks,
            "stats": stats,
        }


# ─── AWS ──────────────────────────────────────────────────────────────────────

def _validate_aws(credentials, provider_id):
    import boto3
    from aws_fetcher import _get_ce_client, fetch_aws_accounts

    run = _Runner()
    stats = {"accounts_found": "—", "mtd": "—", "data_from": "—"}
    region = credentials.get("region") or "us-east-1"

    def authenticate():
        sess = {
            "aws_access_key_id": credentials.get("access_key_id") or None,
            "aws_secret_access_key": credentials.get("secret_access_key") or None,
            "region_name": region,
        }
        sts = boto3.client("sts", **{k: v for k, v in sess.items() if v})
        role_arn = (credentials.get("role_arn") or "").strip()
        if role_arn:
            kwargs = {"RoleArn": role_arn, "RoleSessionName": "cloud-cost-wizard"}
            ext = credentials.get("external_id") or ""
            if ext:
                kwargs["ExternalId"] = ext
            sts.assume_role(**kwargs)
            return role_arn
        return sts.get_caller_identity()["Account"]

    ident = run.run("authenticate", authenticate)

    ce_holder = {}

    def permissions():
        client = _get_ce_client(credentials)
        ce_holder["client"] = client
        today = date.today()
        client.get_cost_and_usage(
            TimePeriod={"Start": (today - timedelta(days=2)).isoformat(),
                        "End": today.isoformat()},
            Granularity="DAILY",
            Metrics=["UnblendedCost"],
        )
        return True

    run.run("permissions", permissions)

    def discover():
        accounts = fetch_aws_accounts(credentials)
        stats["accounts_found"] = str(len(accounts)) if accounts else "1"
        return accounts

    run.run("discover", discover)

    def sample():
        client = ce_holder.get("client") or _get_ce_client(credentials)
        today = date.today()
        start = _month_start(today) - timedelta(days=396)
        resp = client.get_cost_and_usage(
            TimePeriod={"Start": _month_start(start).isoformat(),
                        "End": (today + timedelta(days=1)).isoformat()},
            Granularity="MONTHLY",
            Metrics=["UnblendedCost"],
        )
        buckets = resp.get("ResultsByTime", [])
        if not buckets:
            raise RuntimeError("Cost Explorer returned no billing periods for this account")
        currency, mtd, earliest = "USD", 0.0, None
        for b in buckets:
            amt_obj = b.get("Total", {}).get("UnblendedCost", {})
            amt = float(amt_obj.get("Amount", 0) or 0)
            currency = amt_obj.get("Unit") or currency
            if amt > 0 and earliest is None:
                earliest = b["TimePeriod"]["Start"]
        mtd = float(buckets[-1].get("Total", {}).get("UnblendedCost", {}).get("Amount", 0) or 0)
        stats["mtd"] = _fmt_money(mtd, currency)
        stats["data_from"] = _span_label(earliest)
        return True

    run.run("sample", sample)
    return run.payload(stats)


# ─── Azure ────────────────────────────────────────────────────────────────────

def _validate_azure(credentials, provider_id):
    import requests
    from azure_fetcher import get_access_token_for

    run = _Runner()
    stats = {"accounts_found": "—", "mtd": "—", "data_from": "—"}
    tok = {}

    az_tenant = (credentials.get("tenant_id") or "").strip()
    client_id = (credentials.get("client_id") or "").strip()
    secret = (credentials.get("client_secret") or "").strip()
    sub_id = (provider_id or "").strip()

    def authenticate():
        if not (az_tenant and client_id and secret):
            raise ValueError("Tenant ID, Client ID and Client secret are all required")
        # Both go into request URLs, so check them here and not only in the browser.
        # A tenant may also be a verified domain (contoso.onmicrosoft.com).
        if not (_GUID.fullmatch(az_tenant)
                or re.fullmatch(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", az_tenant)):
            raise ValueError("Tenant ID must be a GUID or a tenant domain")
        if not _GUID.fullmatch(sub_id):
            raise ValueError("Subscription ID must be a GUID")
        tok["t"] = get_access_token_for(az_tenant, client_id, secret, force_refresh=True)
        return True

    run.run("authenticate", authenticate)

    def permissions():
        resp = requests.get(
            f"https://management.azure.com/subscriptions/{sub_id}?api-version=2022-12-01",
            headers={"Authorization": f"Bearer {tok['t']}"}, timeout=20,
        )
        if resp.status_code == 403:
            raise PermissionError(
                "The service principal has no Reader role on this subscription")
        if resp.status_code == 404:
            raise LookupError(
                "Subscription not found, or not visible to this service principal")
        resp.raise_for_status()
        return True

    run.run("permissions", permissions)

    def discover():
        resp = requests.get(
            "https://management.azure.com/subscriptions?api-version=2022-12-01",
            headers={"Authorization": f"Bearer {tok['t']}"}, timeout=20,
        )
        resp.raise_for_status()
        subs = [s for s in resp.json().get("value", []) if s.get("state") == "Enabled"]
        stats["accounts_found"] = str(len(subs)) if subs else "1"
        return subs

    run.run("discover", discover)

    def sample():
        today = date.today()
        body = {
            "type": "ActualCost",
            "timeframe": "Custom",
            "timePeriod": {"from": _month_start(today).isoformat(),
                           "to": today.isoformat()},
            "dataset": {"granularity": "None",
                        "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}}},
        }
        resp = requests.post(
            f"https://management.azure.com/subscriptions/{sub_id}"
            f"/providers/Microsoft.CostManagement/query?api-version=2023-03-01",
            headers={"Authorization": f"Bearer {tok['t']}",
                     "Content-Type": "application/json"},
            json=body, timeout=45,
        )
        if resp.status_code == 403:
            raise PermissionError(
                "Cost Management Reader role is missing on this subscription")
        resp.raise_for_status()
        props = resp.json().get("properties", {})
        rows = props.get("rows") or []
        cols = [c.get("name") for c in props.get("columns", [])]
        total, currency = 0.0, "USD"
        if rows:
            ci = cols.index("Cost") if "Cost" in cols else 0
            total = float(rows[0][ci] or 0)
            if "Currency" in cols:
                currency = rows[0][cols.index("Currency")] or "USD"
        stats["mtd"] = _fmt_money(total, currency)
        # Cost Management retains 13 months of actual cost for a subscription.
        stats["data_from"] = "13 months"
        return True

    run.run("sample", sample)
    return run.payload(stats)


# ─── GCP ──────────────────────────────────────────────────────────────────────

def _validate_gcp(credentials, provider_id):
    from gcp_fetcher import (_build_credentials, fetch_gcp_projects,
                             bq_table_ref, check_bq_name)

    run = _Runner()
    stats = {"accounts_found": "—", "mtd": "—", "data_from": "—"}
    holder = {}

    bq_project = (credentials.get("project_id") or provider_id or "").strip()
    dataset = (credentials.get("dataset") or "").strip()
    table = (credentials.get("table") or "").strip()
    sa_json = credentials.get("service_account_json") or {}

    def authenticate():
        if not sa_json:
            raise ValueError("Upload the service account JSON key")
        if not bq_project:
            raise ValueError("Project ID is required")
        check_bq_name("project", bq_project)
        from google.cloud import bigquery
        creds = _build_credentials(sa_json)
        holder["client"] = bigquery.Client(project=bq_project, credentials=creds)
        return True

    run.run("authenticate", authenticate)

    def permissions():
        if not dataset:
            raise ValueError("BigQuery dataset is required")
        check_bq_name("dataset", dataset)
        holder["client"].get_dataset(f"{bq_project}.{dataset}")
        return True

    run.run("permissions", permissions)

    def discover():
        projects = fetch_gcp_projects(credentials)
        stats["accounts_found"] = str(len(projects)) if projects else "1"
        return projects

    run.run("discover", discover)

    def sample():
        if not table:
            raise ValueError(
                "BigQuery table is required — pick the billing export table in this dataset")
        table_ref = bq_table_ref(bq_project, dataset, table)
        client = holder["client"]
        today = date.today()
        sql = f"""
            SELECT
              SUM(CASE WHEN DATE(usage_start_time) >= @mstart THEN cost ELSE 0 END) AS mtd,
              MIN(DATE(usage_start_time)) AS earliest,
              ANY_VALUE(currency) AS currency
            FROM {table_ref}
            WHERE DATE(_PARTITIONTIME) >= DATE_SUB(@today, INTERVAL 400 DAY)
        """
        from google.cloud import bigquery as _bq
        job = client.query(sql, job_config=_bq.QueryJobConfig(query_parameters=[
            _bq.ScalarQueryParameter("mstart", "DATE", _month_start(today)),
            _bq.ScalarQueryParameter("today", "DATE", today),
        ]))
        row = next(iter(job.result()), None)
        if row is None:
            raise RuntimeError("The billing export table returned no rows")
        stats["mtd"] = _fmt_money(row["mtd"] or 0, row["currency"] or "USD")
        stats["data_from"] = _span_label(row["earliest"])
        return True

    run.run("sample", sample)
    return run.payload(stats)


# ─── Entry point ──────────────────────────────────────────────────────────────

_VALIDATORS = {"aws": _validate_aws, "azure": _validate_azure, "gcp": _validate_gcp}


def validate_provider(provider_type, provider_id, credentials):
    """Run the wizard's four connection checks. Never raises for a provider-side
    failure -- those come back as a failed check with a message."""
    fn = _VALIDATORS.get((provider_type or "").lower())
    if not fn:
        raise ValueError("Connection checks support aws, azure and gcp only")
    if isinstance(credentials, str):
        import json as _json
        try:
            credentials = _json.loads(credentials)
        except ValueError:
            credentials = {}
    try:
        return fn(credentials or {}, provider_id)
    except ImportError as exc:
        # SDK missing on the server: report it as a failed first check rather
        # than a 500, so the wizard can show it inline.
        run = _Runner()
        run.run("authenticate", lambda: (_ for _ in ()).throw(exc))
        return run.payload({"accounts_found": "—", "mtd": "—", "data_from": "—"})
