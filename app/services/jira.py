"""Read-only Jira Cloud import: OAuth 3LO and local Jira CSV exports.

A Jira issue is a source snapshot, not a test result. Never infer criteria,
auto-approve, write to Jira, overwrite a reviewed requirement, or retain an
Atlassian token. Imports and retries serialize per BlindSpot project.
"""
import asyncio
import csv
from dataclasses import dataclass
import io
import json
import re
import secrets
import time
from urllib.parse import urlencode
from uuid import UUID, uuid4

import httpx
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from app.core import auth_pkce as pkce
from app.core.config import get_settings
from app.core.deps import _resolve
from app.core.errors import ServiceError
from app.models import AcceptanceCriterion, Project, Requirement
from app.services.resources import uid

AUTH_ORIGIN = "https://auth.atlassian.com"
API_ORIGIN = "https://api.atlassian.com"
CALLBACK = "/integrations/jira/callback"
SCOPE = "read:jira-work"
MAX_ISSUES = 100
MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
TTL = 600
SITE = re.compile(r"(?:https://)?([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.atlassian\.net)/?", re.I)
ISSUE_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,49}-[0-9]{1,15}")
PROJECT_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,49}")
CUSTOM_FIELD = re.compile(r"customfield_[0-9]{1,12}")
AC_HEADING = re.compile(r"^\s*(?:#{1,6}\s+|h[1-6]\.\s*)?(?:\*{1,2})?acceptance criteria(?:\*{1,2})?\s*:?\s*$", re.I)
OTHER_HEADING = re.compile(r"^\s*(?:#{1,6}\s+|h[1-6]\.\s*)")
BULLET = re.compile(r"^\s*(?:[-*•]\s+|\d+[.)]\s+)")


@dataclass(frozen=True)
class Issue:
    key: str
    issue_type: str
    summary: str
    description: str
    criteria: tuple[str, ...]
    parent_key: str | None = None
    issue_id: str | None = None
    priority: str = "medium"


def normalize_site(value: str) -> str:
    matched = SITE.fullmatch(value.strip())
    if not matched:
        raise ServiceError("invalid_jira_site", "Enter a Jira Cloud site such as example.atlassian.net.", 422)
    return "https://" + matched[1].lower()


def validate_project_key(value: str) -> str:
    key = value.strip().upper()
    if not PROJECT_KEY.fullmatch(key):
        raise ServiceError("invalid_jira_project", "Enter a Jira project key such as SHOP.", 422)
    return key


def text_from_adf(value, depth=0) -> str:
    """Keep paragraph, list and heading boundaries; never follow links/media."""
    if depth > 30:
        raise ServiceError("invalid_jira_response", "Jira returned a document nested too deeply.", 502)
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    kind = value.get("type")
    if kind == "text":
        return value.get("text") if isinstance(value.get("text"), str) else ""
    if kind == "hardBreak":
        return "\n"
    children = value.get("content", [])
    if not isinstance(children, list):
        return ""
    rendered = "".join(text_from_adf(child, depth + 1) for child in children)
    if kind == "heading":
        return "# " + rendered.strip() + "\n"
    if kind == "listItem":
        return "- " + rendered.strip() + "\n"
    if kind in ("paragraph", "codeBlock", "blockquote"):
        return rendered.rstrip("\n") + "\n"
    return rendered


def explicit_criteria(description: str, field: str) -> tuple[str, ...]:
    if not field.strip():
        lines = description.splitlines()
        start = next((i + 1 for i, line in enumerate(lines) if AC_HEADING.fullmatch(line)), None)
        if start is None:
            return ()
        section = []
        for line in lines[start:]:
            if OTHER_HEADING.match(line):
                break
            section.append(line)
        field = "\n".join(section)
    blocks: list[str] = []
    current: list[str] = []
    for line in field.splitlines():
        if BULLET.match(line) and current:
            blocks.append("\n".join(current).strip())
            current = []
        if line.strip():
            current.append(BULLET.sub("", line, count=1).strip())
        elif current:
            # A blank line separates explicit scenarios, not Given/When/Then.
            blocks.append("\n".join(current).strip())
            current = []
    if current:
        blocks.append("\n".join(current).strip())
    return tuple(dict.fromkeys(block for block in blocks if block))


def make_issue(key, issue_type, summary, description, field="", parent_key=None, issue_id=None, priority="") -> Issue:
    if not isinstance(key, str) or not ISSUE_KEY.fullmatch(key.upper()) or not isinstance(summary, str) or not summary.strip():
        raise ServiceError("invalid_jira_issue", "A Jira issue is missing a valid key or summary.", 422)
    kind = issue_type.lower() if isinstance(issue_type, str) else ""
    if kind not in ("epic", "story"):
        raise ServiceError("invalid_jira_issue", "Only Epic and Story issues can be imported.", 422)
    if not isinstance(description, str) or not isinstance(field, str):
        raise ServiceError("invalid_jira_issue", "A Jira issue has an unsupported text field.", 422)
    criteria = explicit_criteria(description, field)
    if len(summary.strip()) > 300 or len(description) > 10000 or len(criteria) > 50 or any(len(c) > 2000 for c in criteria):
        raise ServiceError("jira_issue_too_large", "A Jira issue exceeds BlindSpot's review limits. Shorten the issue or export a smaller selection.", 422)
    parent = parent_key.upper() if isinstance(parent_key, str) and ISSUE_KEY.fullmatch(parent_key.upper()) else None
    identifier = str(issue_id) if isinstance(issue_id, (int, str)) and re.fullmatch(r"[0-9]{1,20}", str(issue_id)) else None
    priority = {"highest": "critical", "high": "high", "medium": "medium", "low": "low", "lowest": "low"}.get(str(priority).lower(), "medium")
    return Issue(key.upper(), kind.title(), summary.strip(), description, criteria, parent, identifier, priority)


def parse_csv(content: bytes, project_key: str) -> tuple[list[Issue], bool]:
    if not content or len(content) > MAX_CSV_BYTES:
        raise ServiceError("invalid_jira_csv", "Upload a Jira CSV export between 1 byte and 2 MiB.", 422)
    try:
        reader = csv.reader(io.StringIO(content.decode("utf-8-sig")), strict=True)
        headers = next(reader)
        names = [value.strip().lower() for value in headers]
        def column(*aliases, required=False):
            indexes = [i for i, value in enumerate(names) if value in aliases]
            if len(indexes) > 1 or (required and not indexes):
                raise ValueError()
            return indexes[0] if indexes else None
        key_col = column("issue key", "key", required=True)
        type_col = column("issue type", "type", required=True)
        summary_col = column("summary", required=True)
        description_col = column("description")
        criteria_col = column("acceptance criteria", "custom field (acceptance criteria)")
        parent_col = column("parent key")
        parent_fallback = column("parent", "custom field (epic link)")
        id_col = column("issue id")
        priority_col = column("priority")
        issues = []
        limited = False
        for row in reader:
            if not row or not any(row):
                continue
            if len(row) != len(headers):
                raise ValueError()
            def val(index):
                return row[index].strip() if index is not None else ""
            key = val(key_col).upper()
            if not key.startswith(project_key + "-") or val(type_col).lower() not in ("epic", "story"):
                continue
            if len(issues) == MAX_ISSUES:
                limited = True
                break
            issues.append(make_issue(key, val(type_col), val(summary_col), val(description_col), val(criteria_col),
                                     val(parent_col) or val(parent_fallback), val(id_col), val(priority_col)))
        return issues, limited
    except (ValueError, csv.Error, UnicodeError, StopIteration):
        raise ServiceError("invalid_jira_csv", "Use a UTF-8 Jira CSV with unique Issue key, Issue Type and Summary columns.", 422) from None


def save_drafts(db, context, site: str, issues: list[Issue], limited=False) -> dict:
    # Serialize per project: simultaneous imports and network retries cannot
    # insert duplicates. The site/key and immutable issue id survive edits.
    project_id = uid(context.project_id)
    db.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
    existing = db.scalars(select(Requirement.source).where(Requirement.project_id == project_id,
        Requirement.source["jira_site"].astext == site)).all()
    keys = {value.get("jira_issue_key") for value in existing}
    ids = {value.get("jira_issue_id") for value in existing if value.get("jira_issue_id")}
    created = skipped = clarification = 0
    for issue in issues:
        if issue.key in keys or (issue.issue_id and issue.issue_id in ids):
            skipped += 1
            continue
        warnings = [] if issue.criteria else ["No explicit acceptance criteria were found in Jira. Add observable criteria before approving."]
        row = Requirement(id=uuid4(), project_id=project_id, title=issue.summary, description=issue.description,
            priority=issue.priority, category="functional", approval_status="draft" if issue.criteria else "needs_clarification",
            source={"kind": "jira", "jira_site": site, "jira_issue_key": issue.key, "jira_issue_id": issue.issue_id,
                    "jira_issue_type": issue.issue_type, "jira_parent_key": issue.parent_key,
                    "excerpt": "\n\n".join(part for part in (issue.description, "\n".join(issue.criteria)) if part),
                    "warnings": warnings})
        db.add(row)
        db.flush()
        for position, criterion in enumerate(issue.criteria):
            db.add(AcceptanceCriterion(id=uuid4(), project_id=project_id, requirement_id=row.id, text=criterion, position=position))
        keys.add(issue.key)
        if issue.issue_id:
            ids.add(issue.issue_id)
        created += 1
        clarification += int(not issue.criteria)
    db.commit()
    return {"created": created, "skipped": skipped, "needs_clarification": clarification, "limited": limited}


def oauth_config(request):
    auth = request.app.state.auth_settings
    settings = get_settings()
    if not (settings.jira_oauth_client_id and settings.jira_oauth_client_secret and auth.backend_origin and auth.flow_encryption_key):
        raise ServiceError("jira_not_configured", "Jira OAuth is not configured. Use a Jira CSV export or ask your BlindSpot administrator.", 503)
    if auth.same_site == "strict":
        raise ServiceError("jira_not_configured", "Jira OAuth requires a Lax or None session cookie. Use CSV import or contact your administrator.", 503)
    return auth, settings.jira_oauth_client_id, settings.jira_oauth_client_secret, auth.backend_origin + CALLBACK


def cookie_name(auth):
    return "bs_jira_state" if auth.development else "__Host-bs_jira_state"


def start_oauth(context, request, response, body):
    auth, client_id, _, redirect_uri = oauth_config(request)
    origin = request.headers.get("origin")
    if origin not in auth.frontend_origins:
        raise ServiceError("forbidden", "Start Jira import from an authorized frontend.", 403)
    state = secrets.token_urlsafe(32)
    claims = {"purpose": "jira_import", "state": state, "sub": context.user.user_id, "project": str(uid(context.project_id)),
              "site": normalize_site(body.site), "project_key": validate_project_key(body.project_key),
              "acceptance_field": body.acceptance_field, "origin": origin, "exp": int(time.time()) + TTL}
    pkce.write_cookie(response, auth, cookie_name(auth), pkce.seal(auth, claims), TTL, transaction=True)
    return {"authorization_url": AUTH_ORIGIN + "/authorize?" + urlencode({
        "audience": "api.atlassian.com", "client_id": client_id, "scope": SCOPE, "redirect_uri": redirect_uri,
        "state": state, "response_type": "code", "prompt": "consent"})}


async def remote_json(client, method, url, **kwargs):
    """Bounded response, no redirect/URL supplied by Jira, and safe error text."""
    try:
        async with client.stream(method, url, **kwargs) as response:
            if response.status_code in (401, 403):
                raise ServiceError("jira_permission", "Jira denied access. Check your permissions and consent.", 403)
            if response.status_code == 429:
                raise ServiceError("jira_rate_limit", "Jira rate limited the request. Retry later.", 429)
            if response.status_code != 200:
                raise ServiceError("jira_unavailable", "Jira did not complete this request.", 502)
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_RESPONSE_BYTES:
                    raise ServiceError("jira_unavailable", "Jira returned too much data.", 502)
            return json.loads(data)
    except (httpx.HTTPError, ValueError):
        raise ServiceError("jira_unavailable", "Unable to read Jira. Retry later.", 502) from None


async def fetch_issues(request, claims, code, client_id, client_secret, redirect_uri):
    # Fixed Atlassian hosts only. The callback never trusts a supplied resource
    # URL, follows redirects, propagates auth headers, or saves access tokens.
    async with httpx.AsyncClient(transport=getattr(request.app.state, "jira_transport", None),
                                 trust_env=False, follow_redirects=False, timeout=10) as client:
        token = await remote_json(client, "POST", AUTH_ORIGIN + "/oauth/token",
            json={"grant_type": "authorization_code", "client_id": client_id, "client_secret": client_secret,
                  "code": code, "redirect_uri": redirect_uri})
        access = token.get("access_token") if isinstance(token, dict) else None
        if not isinstance(access, str) or not access or len(access) > 16384:
            raise ServiceError("jira_unavailable", "Jira did not return an access token.", 502)
        headers = {"Authorization": "Bearer " + access, "Accept": "application/json"}
        resources = await remote_json(client, "GET", API_ORIGIN + "/oauth/token/accessible-resources", headers=headers)
        if not isinstance(resources, list):
            raise ServiceError("jira_unavailable", "Jira returned invalid site information.", 502)
        cloud = next((r for r in resources if isinstance(r, dict) and str(r.get("url", "")).rstrip("/").lower() == claims["site"]
                      and isinstance(r.get("scopes"), list) and SCOPE in r["scopes"]), None)
        try:
            cloud_id = str(UUID(str(cloud["id"])))
        except (ValueError, TypeError, KeyError):
            raise ServiceError("jira_permission", "The selected Jira site was not authorized.", 403) from None
        key = validate_project_key(claims["project_key"])
        field = claims.get("acceptance_field")
        if field and not CUSTOM_FIELD.fullmatch(field):
            raise ServiceError("invalid_jira_issue", "Invalid acceptance criteria field.", 422)
        fields = ["summary", "description", "issuetype", "priority", "parent"] + ([field] if field else [])
        query = {"jql": f'project = "{key}" AND issuetype in (Epic, Story) ORDER BY key ASC',
                 "fields": fields, "maxResults": 50}
        issues = []
        seen = set()
        for _ in range(10):
            page = await remote_json(client, "POST", f"{API_ORIGIN}/ex/jira/{cloud_id}/rest/api/3/search/jql", headers=headers, json=query)
            if not isinstance(page, dict) or not isinstance(page.get("issues"), list):
                raise ServiceError("jira_unavailable", "Jira returned invalid issue data.", 502)
            for raw in page["issues"]:
                if len(issues) == MAX_ISSUES:
                    return issues, True
                try:
                    f = raw["fields"]
                    issue = make_issue(raw["key"], f["issuetype"]["name"], f["summary"],
                        text_from_adf(f.get("description")), text_from_adf(f.get(field)) if field else "",
                        (f.get("parent") or {}).get("key"), raw.get("id"), (f.get("priority") or {}).get("name", ""))
                except (KeyError, TypeError, AttributeError):
                    raise ServiceError("jira_unavailable", "Jira returned malformed issue data.", 502) from None
                if not issue.key.startswith(key + "-"):
                    raise ServiceError("jira_unavailable", "Jira returned an issue outside the requested project.", 502)
                issues.append(issue)
            cursor = page.get("nextPageToken")
            if page.get("isLast") is True or not cursor:
                return issues, False
            if not isinstance(cursor, str) or cursor in seen or len(cursor) > 4096:
                raise ServiceError("jira_unavailable", "Jira returned invalid pagination.", 502)
            if len(issues) >= MAX_ISSUES:
                return issues, True
            seen.add(cursor)
            query["nextPageToken"] = cursor
        raise ServiceError("jira_unavailable", "Jira returned too many pages. Use a smaller CSV export.", 502)


async def finish_oauth(db, user, request):
    auth, client_id, client_secret, redirect_uri = oauth_config(request)
    raw = request.cookies.get(cookie_name(auth), "")
    claims = pkce.unseal(auth, raw)
    state = getattr(request.state, "jira_state", None)
    code = getattr(request.state, "jira_code", None)
    if not claims or claims.get("purpose") != "jira_import" or claims.get("sub") != user.user_id or not state or not secrets.compare_digest(state, claims.get("state", "")):
        raise ServiceError("invalid_jira_state", "Jira import session expired or did not match. Start a new import.", 400)
    if claims["origin"] not in auth.frontend_origins:
        raise ServiceError("invalid_jira_state", "Jira import origin is not authorized.", 400)
    destination = claims["origin"] + "/projects/" + str(uid(claims["project"])) + "/requirements"

    def redirect(result):
        response = RedirectResponse(destination + "?" + urlencode(result), status_code=303,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        pkce.delete_cookie(response, auth, cookie_name(auth), transaction=True)
        return response

    if not code:
        return redirect({"jira": "cancelled"})
    try:
        context = _resolve(db, claims["project"], user)
        if context.role not in ("owner", "admin"):
            raise ServiceError("forbidden", "Project admin access is required.", 403)
        db.rollback()
        async with asyncio.timeout(45):
            issues, limited = await fetch_issues(request, claims, code, client_id, client_secret, redirect_uri)
        context = _resolve(db, claims["project"], user)
        if context.role not in ("owner", "admin"):
            raise ServiceError("forbidden", "Project admin access is required.", 403)
        result = save_drafts(db, context, claims["site"], issues, limited)
        return redirect({"jira": "success", **result})
    except (ServiceError, TimeoutError) as exc:
        db.rollback()
        return redirect({"jira": "error", "reason": exc.code if isinstance(exc, ServiceError) else "jira_unavailable"})
