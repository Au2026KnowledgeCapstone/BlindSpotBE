# Jira Cloud requirement import

The Requirements screen's **Import Jira** action brings Epic and Story issues
into the normal PM review and approved-requirement validation workflow. Jira
keys, type, parent key and original source text appear in requirement details.

## Try it without an Atlassian OAuth app

Export a Jira project or a filtered selection of issues as CSV (UTF-8). Include
Issue key, Issue Type, Summary, Description, and the Acceptance Criteria custom
field if your project has one. Issue id, Priority and Parent key are optional.
Only matching Epic and Story issues in the chosen project are imported. Enter
the real Jira site and project key, upload the file, review and approve.

For a synthetic demo, use this sample CSV (not customer data):

    Issue key,Issue Type,Summary,Description,Acceptance Criteria,Parent key
    SHOP-1,Epic,Checkout,Customers can check out,,
    SHOP-2,Story,Pay by card,Valid customers can pay,- Show payment confirmation,SHOP-1

The epic needs clarification; the story is a draft. Approve the story after
review and select it in a validation run targeting a demo application. Import
the same file again: existing requirements are left unchanged.

## Configure live OAuth (maintainer setup)

Use the [Atlassian developer console](https://developer.atlassian.com/console/myapps/)
to configure a Jira Cloud OAuth 2.0 (3LO) app. Register the exact callback
`AUTH_BACKEND_ORIGIN/integrations/jira/callback`, add classic scope
`read:jira-work`, configure its permission/distribution settings appropriately,
and set `JIRA_OAUTH_CLIENT_ID` and `JIRA_OAUTH_CLIENT_SECRET` on the backend
using your normal secrets manager. The existing `AUTH_FLOW_ENCRYPTION_KEY`,
backend origin and allowed frontend origins must be configured; the auth
session cookie must use Lax or None (not Strict). Configure hosting/proxy access
logs to redact the callback query string; app middleware redacts it before
routing. Never commit or share client secrets or customer issue content.

The PM opens Import Jira, chooses Connect Jira Cloud, supplies a site such as
`example.atlassian.net`, a project key such as SHOP, and optionally the Jira
custom field ID `customfield_10042` used for acceptance criteria. The browser
redirects to Atlassian for consent; the backend exchanges the authorization code
and checks the selected site is authorized before reading issues through the
enhanced JQL search API. The callback returns to the current project requirements.
Only the server handles tokens, which are not persisted or used for writeback.
No refresh token is requested.

- [OAuth 2.0 (3LO) official guide](https://developer.atlassian.com/cloud/jira/platform/oauth-2-3lo-apps/)
- [Enhanced JQL search REST API](https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-search/)

## Scope and limits

- Single-shot read-only import. Jira is not changed, linked continuously, or
  automatically synchronized. Re-imports skip existing site/key or site/issue-id
  combinations without modifying their approval or PM edits.
- The selected Jira project must be accessible to the consenting Atlassian user.
  BlindSpot restricts imports to project owners/admins.
- Standard Epic and Story types only; custom/localized issue types and Jira
  Data Center are not yet handled. Parent key is preserved where supplied.
- At most 100 issues per attempt; a limit notice directs users to import smaller
  CSV selections. CSV is limited to 2 MiB.
- Only explicit acceptance criteria (custom field or an Acceptance Criteria
  description section) are copied. Missing criteria block approval until a PM
  edits the requirement. No model extracts or invents requirements on import.
- Jira descriptions and explicit acceptance criteria are project data. Before
  running approved requirements, ensure they are authorized for use with the
  configured validation provider.
