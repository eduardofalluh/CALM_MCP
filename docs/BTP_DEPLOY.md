# Deploying the SAP Cloud ALM MCP on SAP BTP (for the Claude connector)

What you get:
- **One public HTTPS address** for the Claude connector.
- **Sign-in through the connector's own XSUAA instance.** People use their normal login for the subaccount.
- **Who can use the connector** is set by the BTP role collection "CALM MCP Claude".
- **Which client CALMs each person may open** is set by the lists you keep with `scripts/btp_set_client.sh`.
- **An audit line for every tool call**, without the content.

The design follows the SuccessFactors Intelligence Platform (SIP) connector, which is already live with Claude.

## Before you start

- **Space Developer** in a Cloud Foundry space of the subaccount (PS-Dev CodeGenie Suite, us10).
- **Entitlements on the subaccount:**
  - **Cloud Foundry Runtime:** at least 1 GB of memory.
  - **Authorization and Trust Management Service (xsuaa):** plan `application`.
- **The cf CLI v8:** `brew install cloudfoundry/tap/cf-cli@8`.
- **Someone who can assign role collections** in the subaccount (a subaccount administrator), for step 5.

## First deployment

1. **Log in.** The API endpoint is on the subaccount's Overview page, under Cloud Foundry Environment.

   ```bash
   cf login -a <API endpoint> --sso
   ```

2. **Create the connector's sign-in service.** It holds one scope, Claude's return address and nothing secret.

   ```bash
   cf create-service xsuaa application calm-mcp-claude-auth -c deploy/btp/xs-security-claude.json
   ```

3. **Deploy from the repository root.** The address is in the output under `routes:`.

   ```bash
   cf push
   ```

4. **Check it, in a browser:**
   - `https://<route>/.well-known/oauth-protected-resource/mcp` shows `resource` = `https://<route>/mcp` and `authorization_servers` = the XSUAA instance.
   - `https://<route>/mcp` answers 401.

   If the app didn't start, `cf logs syntax-calm-mcp --recent` says why. It refuses to start if the sign-in service isn't bound.
5. **Give yourself the role.** In the cockpit: Security → Role Collections → **CALM MCP Claude** → Edit → Users → add your email, with the identity provider people log in with (business users).

   To let a whole company in without adding anyone: set the app variable `CALM_CONNECTOR_USERS` to `@syntax.com` (emails and / or @domains) and restart. Anyone signing in with such an email through the company login then gets in without the role; SAP's public login (Default identity provider) never does, since anyone can register an account there. Claude then asks for the role's scope and `openid`, which everyone has, and the role collection still works for anyone else.
6. **Add our own CALM and each client**, in your terminal. The secret is typed at a hidden prompt.

   ```bash
   scripts/btp_set_client.sh
   ```

   - **Our own CALM:** name `syntax`, zone `illumiti-corp-cloudalm`, region `eu10`, the internal CALM API key, and `@syntax.com` or named people. It is what "default" means.
   - **Each client:** a short name (`lutron`), the zone, region and key from that client's CALM API service key, and who may use it: the people allowed (`CALM_TENANT_<NAME>_ALLOWED_USERS`), its project team (next point), or both.
   - **An access file the PM keeps (recommended):** each client gets one Excel file in one locked SharePoint site, and its PM adds and removes the people who may use that client's CALM. The server reads it itself with its Microsoft Graph app; changes apply within 5 minutes. Set up once (see "PMs keep the list: access files" below), then per client set `CALM_TENANT_<NAME>_ACCESS_FILE` to the file's path in the site's library, e.g. `lutron/CALM Access.xlsx`.
   - **The project team instead of a list:** set `CALM_TENANT_<NAME>_ALLOWED_GROUPS` to the object ID of the project's Team / Microsoft 365 group (the one behind its SharePoint; in Teams: the team's ⋯ → Get link to team, the `groupId=` part), several separated by commas. Its members, nested groups included, may use that client, so the PM manages access by managing the team: someone added or removed gets or loses access within 5 minutes. Done once for the whole server: IT registers an app in Microsoft Entra with the application permissions **User.ReadBasic.All** and **GroupMember.Read.All** (admin consent) and a client secret, and you set `CALM_GRAPH_TENANT_ID`, `CALM_GRAPH_CLIENT_ID` and `CALM_GRAPH_CLIENT_SECRET` as app variables. Without them nobody gets in by team, and they're told why. A group with hidden membership also needs **Member.Read.Hidden**.
   - **`signin` does not work with SAP's Cloud ALM API service** (tested 2026-12-04 on our own instance: it keeps `credential-types` but drops the `redirect-uris` and `grant-types` below, so SAP answers "redirect_uri does not match the configuration"). Use a list or the project team. Kept for reference:
   - **`signin` instead of a list:** each person signs in with the client's own SAP login the first time they open it in a chat (Claude shows a link), and the client's SAP decides who gets in. No list to keep, and CALM records the person instead of "API". The client's BTP admin does this once on their CALM API service instance:
     - adds `https://<route>/signin/callback` to its OAuth redirect URIs;
     - allows the `authorization_code` and `refresh_token` grants;
     - (the same `oauth2-configuration` block as in the CALM API setup guide).

     Each consultant needs a user in the client's subaccount with the CALM API permissions. Someone who can't sign in, or has no CALM API permission there, gets "Access not granted".
7. **The connector's client ID and secret for Ken.** Do this together with Ken (for example on a screen share), so the secret goes straight into the connector dialog and nowhere else.

   ```bash
   cf create-service-key calm-mcp-claude-auth claude-connector -c '{"credential-type": "binding-secret"}'
   ```

   ```bash
   cf service-key calm-mcp-claude-auth claude-connector
   ```
8. **Ken adds the connector:** Organization settings → Connectors → Add → Custom → Web.
   - Name: SAP Cloud ALM.
   - URL: `https://<route>/mcp`.
   - Advanced settings: OAuth Client ID and Client Secret from step 7.
   - These sign-in settings can't be edited later. To change them, remove the connector and add it again.
9. **Test alone first.** Connect, sign in, then ask Claude:
   - "run calm_health": it should show `tenants` and our own CALM's address.
   - "which SAP Cloud ALM tenants can I use?"
10. **Roll out.** Add people to the role collection, and to the clients they work on (`scripts/btp_set_client.sh`; Enter keeps every other value).

## PMs keep the list: access files

Each client's CALM can be opened by the people its PM lists in an Excel file. The PM edits only their own client's file; the server reads every file with its own app, so consultants never see them.

**Once for the whole server**
1. **The access site.** A SharePoint site only you and a backup own, e.g. "SAP Cloud ALM Access" (Team site, Private, no members). In its Site permissions, check that "Everyone except external users" isn't listed, and set Site sharing to "Only site owners can share files, folders, and the site".
2. **The Graph app** (IT, Microsoft Entra admin center → App registrations → New registration, e.g. "SAP Cloud ALM MCP"): API permissions → Microsoft Graph → Application → **Sites.Selected**, then **Grant admin consent** (needs a Privileged Role Administrator or Global Administrator). Certificates & secrets → New client secret.
3. **Read access to the access site only** (a SharePoint Administrator, e.g. in Graph Explorer; it needs Sites.FullControl.All): find the site's id with `GET https://graph.microsoft.com/v1.0/sites/<host>:/sites/<site>?$select=id`, then

   ```http
   POST https://graph.microsoft.com/v1.0/sites/<site id>/permissions
   {"roles": ["read"], "grantedToIdentities": [{"application": {"id": "<the app's client ID>", "displayName": "SAP Cloud ALM MCP"}}]}
   ```
4. **App variables**, then restart: `CALM_GRAPH_TENANT_ID` (the directory / tenant ID), `CALM_GRAPH_CLIENT_ID`, `CALM_GRAPH_CLIENT_SECRET` and `CALM_ACCESS_SITE` = the site's address, e.g. `https://<company>.sharepoint.com/sites/SAPCloudALMAccess`.

**One file for every client (what we use):** put one `CALM Access.xlsx` in the site's Documents library with a **Client** column, set `CALM_ACCESS_FILE` = `CALM Access.xlsx`, and share the file with the PMs (Can edit). A row counts only for the client it names: its tenant name on the server (`lutron`, or "Bauer AFS" for `bauer_afs`) or its identity zone. Nothing to set per client beyond its CALM key; a client's own `CALM_TENANT_<NAME>_ACCESS_FILE` still wins. Every PM can edit every client's rows; the file's version history shows who changed what.

**Or one file per client**
1. In the site's Documents library, make a folder named after the client (`lutron`) and put the template in it as `CALM Access.xlsx`.
2. Share **the file, not the folder**, with the project's PM: Can edit. A PM can't move a file out of its folder, so it can't be made to stand for another client's; a renamed file is simply not found, and nobody gets in by it.
3. Set `CALM_TENANT_LUTRON_ACCESS_FILE` = `lutron/CALM Access.xlsx` (with the client's key, `scripts/btp_set_client.sh`) and restart.

**The file:** the first sheet with an **Email** column (moved columns, other columns and a title above are fine). **Until** is optional: empty = no end date, a past date = no access. One person per row, full email addresses only (no @domains). A row that isn't an email or a date is left out and logged by row number.

**When it can't be read** (missing, renamed, no permission, not an .xlsx), nobody gets in by that file, people are told it couldn't be read, it is asked again after a minute, and the log says why (never anyone's name). The access file sits beside the ALLOWED_USERS list and a project team: any of them lets a person in.

## Day to day

| Task | How |
|---|---|
| Add a client, change who may use it (or `signin`), set a new key | `scripts/btp_set_client.sh` |
| Let a client's PM manage who may use it | App variable `CALM_TENANT_<NAME>_ACCESS_FILE` = the path of its file in the access site ("PMs keep the list" above), then restart. From then on the PM edits the file. |
| Let a project team use a client | App variable `CALM_TENANT_<NAME>_ALLOWED_GROUPS` = the team's group ID, then restart. From then on the PM adds and removes people in the team. |
| Remove a client | `scripts/btp_set_client.sh --remove lutron` |
| Let someone use the connector at all | Add them to the role collection CALM MCP Claude, or their @domain to `CALM_CONNECTOR_USERS` |
| See who used which client | `cf logs syntax-calm-mcp --recent \| grep AUDIT` |
| Deploy a new version | `git pull`, then `cf push`. When tool descriptions changed, people reconnect the connector. |
| Cut everyone off | Delete the service key from step 7. Sign-ins already issued keep working until they expire (the subaccount's token lifetime). |
| Cut one person off | Remove them from the role collection and from the client lists. Their current sign-in lasts until it expires. |

## Good to know

- **Clients added from a chat** (`calm_admin_clients`) need a lasting disk, which Cloud Foundry doesn't have. Use the script, and don't set `CALM_TENANT_STORE` here.
- **People's sign-ins to `signin` clients** are kept in the app's memory here (no lasting disk): run one instance, and people sign in again after every restart, including the one `scripts/btp_set_client.sh` does.
- **Changes in a client's CALM** are made with that client's key, so CALM shows "API" and comments end "Added by <person> via AI agent".
- **Only claude.ai's return address is registered,** so Claude Code in a terminal can't sign in to this connector.
- **GenAI Studio's connection** is a separate deployment and is unaffected.
- **What wasn't tested yet:** a real sign-in with this subaccount's XSUAA, a real sign-in to a `signin` client's SAP, and the first `cf push` on BTP. The tests cover the code with generated keys, a faked SAP login and a stand-in `cf`.
