import { useEffect, useState } from "react";
import "../styles/docs.css";

const API = "https://web-production-8148bf.up.railway.app";

const NAV = [
  { id: "overview", href: "/docs", label: "Overview" },
  { id: "quickstart", href: "/docs/quickstart", label: "Quickstart" },
  { id: "authentication", href: "/docs/authentication", label: "Authentication" },
  { id: "reference", href: "/docs/api-reference", label: "API reference" },
  { id: "mcp", href: "/docs/mcp", label: "MCP" },
  {
    label: "Guides",
    items: [
      { id: "emails", href: "/docs/guides/emails", label: "Emails and polling" },
      { id: "criteria", href: "/docs/guides/criteria", label: "Search criteria" },
      { id: "limits", href: "/docs/guides/limits", label: "Limits and pages" },
      { id: "practices", href: "/docs/guides/practices", label: "Best practices" },
    ],
  },
  { id: "faq", href: "/docs/faq", label: "FAQ" },
  { id: "changelog", href: "/docs/changelog", label: "Changelog" },
];

const TITLES = {
  overview: "Overview",
  quickstart: "Quickstart",
  authentication: "Authentication",
  reference: "API reference",
  mcp: "MCP",
  emails: "Emails and polling",
  criteria: "Search criteria",
  limits: "Limits and pages",
  practices: "Best practices",
  faq: "FAQ",
  changelog: "Changelog",
};

function pageFromPath(path) {
  const match = NAV.flatMap((item) => item.items || [item]).find((item) => item.href === path);
  return match ? match.id : path === "/docs" || path === "/docs/" ? "overview" : "overview";
}

function Code({ lang, children }) {
  const [copied, setCopied] = useState(false);
  const text = String(children).replace(/\n$/, "");
  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  }
  return (
    <div className="docs-code">
      <div className="docs-code-bar">
        <span>{lang}</span>
        <button type="button" onClick={copy}>{copied ? "Copied" : "Copy"}</button>
      </div>
      <pre><code>{text}</code></pre>
    </div>
  );
}

function Method({ verb, path }) {
  return (
    <h2>
      <span className={`docs-method ${verb.toLowerCase()}`}>{verb}</span>
      <span className="docs-endpoint">{path}</span>
    </h2>
  );
}

function Params({ rows }) {
  return (
    <div className="docs-table-wrap">
      <table>
        <thead>
          <tr><th>Field</th><th>Type</th><th>Description</th></tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row[0]}>
              <td><code>{row[0]}</code></td>
              <td>{row[1]}</td>
              <td>{row[2]}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const SEARCH_BODY = `{
  "job_titles": ["Head of Marketing"],
  "location": "Berlin",
  "industry": "software",
  "limit": 30
}`;

const SEARCH_RESPONSE = `{
  "object": "lead_search",
  "search_id": "srch_8f3a1c0e9b2746d0a1c2e3f405162738",
  "status": "ready",
  "complete": true,
  "limit": 30,
  "offset": 0,
  "returned": 2,
  "total_cached": 2,
  "truncated": false,
  "next_offset": null,
  "cache_hits": 2,
  "discovered": 0,
  "emails_pending": 1,
  "live_queries": 0,
  "duration_ms": 48,
  "budget_ms": 6000,
  "criteria": {
    "job_titles": ["Head of Marketing"],
    "keywords": [],
    "company": "",
    "location": "Berlin",
    "country": "",
    "industry": "software",
    "seniority": ""
  },
  "leads": [
    {
      "id": 1842,
      "name": "Ada Found",
      "title": "Head of Marketing",
      "seniority": "director",
      "company": "Northwind",
      "company_domain": "northwind.example",
      "industry": "software",
      "location": "Berlin, DE",
      "country_code": "DE",
      "profile_url": "https://www.linkedin.com/in/ada-found",
      "email": "ada@northwind.example",
      "email_status": "cached",
      "email_confidence": "medium",
      "enriched_at": "2026-12-01T09:12:00Z",
      "source": "cache"
    },
    {
      "id": 1843,
      "name": "Jon Pending",
      "title": "Head of Marketing",
      "company": "Contoso",
      "email": null,
      "email_status": "pending",
      "email_confidence": null,
      "source": "cache"
    }
  ],
  "poll_path": "/api/v1/leads/searches/srch_8f3a1c0e9b2746d0a1c2e3f405162738",
  "refreshed": false
}`;

function Overview() {
  return (
    <>
      <h1>Mark leads API</h1>
      <p className="lede">
        Fetch people from Mark without waiting on email discovery. A call returns a capped page
        of leads, includes an email only when Mark has already stored one, and keeps looking up
        the rest in the background.
      </p>
      <div className="docs-grid">
        <div className="docs-card">
          <h3>REST</h3>
          <p><code>POST /api/v1/leads/search</code> on the Mark API. Default 30 leads, maximum 40.</p>
        </div>
        <div className="docs-card">
          <h3>MCP</h3>
          <p>The same search, poll, and lookup tools over streamable HTTP at <code>/mcp</code>.</p>
        </div>
      </div>
      <h2>Base URL</h2>
      <p>
        The API and the MCP server run on the Mark backend. The documentation site and the app
        are on Netlify, which proxies <code>/api</code> and <code>/mcp</code> to that backend.
      </p>
      <Params rows={[
        ["API", "URL", API],
        ["Also via the app", "URL", "https://markdiscovery.netlify.app/api/v1"],
        ["MCP", "URL", `${API}/mcp`],
        ["OpenAPI", "URL", `${API}/api/docs`],
      ]} />
      <div className="docs-callout">
        <strong>No third-party keys</strong>
        Mark searches the public web itself. You only need a Mark API key, which you create in the app.
      </div>
      <h2>What a call does</h2>
      <p>
        Mark reads the shared people cache first. If that cache already has enough matches, the
        response is a database read and returns immediately. If it does not, Mark runs a few public
        web searches inside a time budget (6 seconds by default), writes new people into the cache,
        and returns whoever it has when the budget ends. Emails are never looked up inside the request.
      </p>
    </>
  );
}

function Quickstart() {
  return (
    <>
      <h1>Quickstart</h1>
      <p className="lede">Create a key, search, then poll if any emails were still pending.</p>
      <h2>1. Create a key</h2>
      <p>
        Sign in to Mark, open <a href="/#api-keys">API keys</a> in the sidebar, and create a key.
        Copy the <code>mk_live_…</code> secret. It is shown once.
      </p>
      <h2>2. Search</h2>
      <Code lang="curl">{`curl -s ${API}/api/v1/leads/search \\
  -H "Authorization: Bearer mk_live_YOUR_KEY" \\
  -H "Content-Type: application/json" \\
  -d '${SEARCH_BODY}'`}</Code>
      <h2>3. Read the emails</h2>
      <p>
        Leads with <code>email_status: "cached"</code> or <code>"pattern-guessed"</code> already
        have an address. Leads marked <code>pending</code> are being looked up. Poll the search
        to see them fill in:
      </p>
      <Code lang="curl">{`curl -s ${API}/api/v1/leads/searches/srch_YOUR_SEARCH_ID \\
  -H "Authorization: Bearer mk_live_YOUR_KEY"`}</Code>
      <h2>Python</h2>
      <Code lang="python">{`import os, time, requests

API = "${API}"
headers = {"Authorization": f"Bearer {os.environ['MARK_API_KEY']}"}

search = requests.post(
    f"{API}/api/v1/leads/search",
    headers=headers,
    json={"job_titles": ["Head of Marketing"], "location": "Berlin", "limit": 30},
    timeout=30,
).json()

if search["emails_pending"]:
    time.sleep(20)
    search = requests.get(
        f"{API}{search['poll_path']}",
        headers=headers,
        timeout=30,
    ).json()

for lead in search["leads"]:
    print(lead["name"], lead["email"], lead["email_status"])`}</Code>
    </>
  );
}

function Authentication() {
  return (
    <>
      <h1>Authentication and API keys</h1>
      <p className="lede">
        The leads API and the MCP server use keys Mark issues. They are not session tokens,
        and they are not keys for another product.
      </p>
      <h2>Send the key</h2>
      <p>Use either header. Do not put the key in the query string.</p>
      <Code lang="http">{`Authorization: Bearer mk_live_…
X-Api-Key: mk_live_…`}</Code>
      <h2>Create and revoke</h2>
      <p>
        In the app, open <strong>API keys</strong>. You can also call the account endpoints with
        the session token from signing in. An API key cannot mint another key.
      </p>
      <Method verb="POST" path="/api/account/api-keys" />
      <p>Session bearer token required. Body: <code>{`{"name": "Claude Desktop"}`}</code>.</p>
      <Code lang="json">{`{
  "key": "mk_live_…",
  "api_key": {
    "id": 4,
    "name": "Claude Desktop",
    "prefix": "mk_live_a1b2c3d4",
    "created_at": "2026-12-15T08:00:00",
    "last_used_at": null,
    "revoked_at": null
  }
}`}</Code>
      <p>Store <code>key</code> now. Later responses only include the prefix.</p>
      <Method verb="GET" path="/api/account/api-keys" />
      <p>Lists the signed-in user’s keys, newest first, without secrets.</p>
      <Method verb="DELETE" path="/api/account/api-keys/{id}" />
      <p>Revokes the key. Calls with it then return <code>401</code>.</p>
      <h2>Limits</h2>
      <p>
        Each key allows 60 requests per 60 seconds, across the leads API and MCP. The window
        resets on a fixed clock, not a rolling one. Every response includes
        <code> X-RateLimit-Limit</code> and <code>X-RateLimit-Remaining</code>. A <code>429</code>
        also includes <code>Retry-After</code> in seconds. An account can hold 20 active keys.
      </p>
      <h2>Errors</h2>
      <Params rows={[
        ["401", "JSON", "Missing, unknown, or revoked key. Body is {\"detail\": \"…\"}."],
        ["403", "JSON", "Not used for keys. A disabled account is rejected as 401."],
        ["422", "JSON", "The name was empty, or the account already has 20 active keys."],
      ]} />
    </>
  );
}

function Reference() {
  return (
    <>
      <h1>API reference</h1>
      <p className="lede">
        Every leads endpoint. The machine-readable schema is the OpenAPI document at{" "}
        <a href="/api/docs">/api/docs</a> (Swagger) and <a href="/api/redoc">/api/redoc</a>.
        Raw schema: <a href="/api/openapi.json">/api/openapi.json</a>.
      </p>
      <Method verb="GET" path="/api/v1" />
      <p>No key required. Points at the docs, OpenAPI, MCP, and the three lead routes.</p>

      <Method verb="POST" path="/api/v1/leads/search" />
      <p>Search and return one page. Auth required.</p>
      <h3>Body</h3>
      <Params rows={[
        ["job_titles", "string[]", "Roles. A comma-separated string is also accepted. Max 8."],
        ["company", "string", "Employer name or domain, such as northwind.example."],
        ["location", "string", "City, region, or country."],
        ["country", "string", "Used on its own, or together with location."],
        ["industry", "string", "Matched as a fragment of the stored industry."],
        ["keywords", "string[]", "Any one of these must appear on the title, company, industry, or function."],
        ["seniority", "string", "c-level, vp, director, manager, or individual. Words like CEO map to c-level."],
        ["limit", "integer", "Default 30. Minimum 1. Maximum 40."],
        ["offset", "integer", "Cached rows to skip. Default 0. Maximum 2000. Live discovery runs only at 0."],
      ]} />
      <p>At least one of the criteria fields is required. <code>limit</code> and <code>offset</code> do not count.</p>
      <Code lang="json">{SEARCH_BODY}</Code>
      <h3>Response</h3>
      <Code lang="json">{SEARCH_RESPONSE}</Code>
      <Params rows={[
        ["search_id", "string", "Pass this to the poll endpoint. Prefixed srch_."],
        ["complete", "boolean", "False when live search stopped because the time budget ran out before the page filled."],
        ["returned", "integer", "Leads in this body. Never more than limit, and never more than 40."],
        ["total_cached", "integer", "How many cache rows matched, before the page cap."],
        ["truncated", "boolean", "True when another cached page exists."],
        ["next_offset", "integer | null", "Pass as offset to read the next cached page."],
        ["cache_hits", "integer", "Leads taken from the cache."],
        ["discovered", "integer", "Leads found by live search on this call and written to the cache."],
        ["emails_pending", "integer", "Leads whose email lookup was queued, not finished."],
        ["live_queries", "integer", "Public web queries started on this call. Zero when the cache filled the page."],
        ["duration_ms", "integer", "Server time for this call."],
        ["budget_ms", "integer", "Live-search cap. Default 6000. Polls report 0."],
        ["poll_path", "string", "Relative URL to re-read this search."],
        ["leads", "array", "See lead object below."],
      ]} />

      <Method verb="GET" path="/api/v1/leads/searches/{search_id}" />
      <p>
        Returns the same people as the original search. Emails and <code>email_status</code> are
        read again from the cache, so pending leads can become cached, pattern-guessed, or none.
        <code> refreshed</code> is true. A search id from another account is <code>404</code>.
      </p>

      <Method verb="GET" path="/api/v1/leads/{lead_id}" />
      <p>
        One lead, by the numeric <code>id</code> from a search this account has run.
        Ids the account has not been shown are <code>404</code>, which keeps the cache from being walked by guessing numbers.
      </p>
      <h3>Lead object</h3>
      <Params rows={[
        ["id", "integer", "Stable person id. Use it with the lead lookup."],
        ["name", "string | null", "Full name."],
        ["title", "string | null", "Job title as stored."],
        ["seniority", "string | null", "Normalized seniority, when Mark has one."],
        ["company", "string | null", "Employer name."],
        ["company_domain", "string | null", "Employer domain, when known."],
        ["industry", "string | null", "Stored industry."],
        ["location", "string | null", "City, region, and country code joined."],
        ["country_code", "string | null", "ISO-style code when Mark could parse the place."],
        ["profile_url", "string | null", "Public profile URL."],
        ["email", "string | null", "Null unless the address was already stored."],
        ["email_status", "string", "cached, pattern-guessed, pending, or none."],
        ["email_confidence", "string | null", "high, medium, or low when an email is present."],
        ["enriched_at", "string | null", "When email lookup last wrote this person, UTC."],
        ["source", "string", "cache or discovery."],
      ]} />
      <h3>Email status</h3>
      <Params rows={[
        ["cached", "email set", "A stored address from a previous lookup or a public page. Not guessed on this call."],
        ["pattern-guessed", "email set", "A stored pattern guess (first.last@domain and similar). Already on the person; not computed while you wait."],
        ["pending", "email null", "No stored result yet. Lookup was queued. Poll the search."],
        ["none", "email null", "Lookup already finished and found nothing useful."],
      ]} />
      <h3>Errors</h3>
      <Params rows={[
        ["401", "detail", "Missing, invalid, or revoked API key."],
        ["404", "detail", "Search or lead is not on this account."],
        ["422", "detail", "Validation failed: no criteria, limit above 40, or a field of the wrong type. FastAPI also returns an array of field errors."],
        ["429", "detail", "Rate limit. Retry-After is seconds. The body detail repeats that wait."],
      ]} />
      <Code lang="json">{`{ "detail": "Rate limit exceeded. Retry in 42s" }`}</Code>
    </>
  );
}

function Mcp() {
  return (
    <>
      <h1>MCP</h1>
      <p className="lede">
        A remote Model Context Protocol server on the Mark API. It speaks streamable HTTP,
        stateless JSON-RPC, and uses the same API key and the same search code as the REST API.
      </p>
      <h2>Endpoint</h2>
      <p>
        <code>POST {API}/mcp</code>. Send <code>Authorization: Bearer mk_live_…</code> or
        <code> X-Api-Key</code> on every request, including <code>initialize</code>.
        There is no session to create. <code>GET /mcp</code> returns 405 because the server
        does not push events; clients that only POST work.
      </p>
      <p>
        The Netlify site proxies the same path at <code>https://markdiscovery.netlify.app/mcp</code>.
        Point clients at the Railway URL if you want to skip the proxy.
      </p>
      <h2>Tools</h2>
      <Params rows={[
        ["search_leads", "tool", "Same fields as POST /api/v1/leads/search. Returns the search JSON, including search_id."],
        ["get_search", "tool", "Argument search_id. Re-reads emails for that search."],
        ["get_lead", "tool", "Argument lead_id (integer). One person this key has already been shown."],
      ]} />
      <h2>Claude Desktop</h2>
      <p>
        Claude Desktop talks to remote MCP servers from its developer settings. Add a server
        named Mark with the URL and a header. The exact menu label varies by version; the
        config it writes looks like this.
      </p>
      <Code lang="json">{`{
  "mcpServers": {
    "mark": {
      "url": "${API}/mcp",
      "headers": {
        "Authorization": "Bearer mk_live_YOUR_KEY"
      }
    }
  }
}`}</Code>
      <h2>Cursor</h2>
      <p>In Cursor, add an MCP server from Settings → MCP. For a remote server, use the same URL and header.</p>
      <Code lang="json">{`{
  "mcpServers": {
    "mark": {
      "url": "${API}/mcp",
      "headers": {
        "Authorization": "Bearer mk_live_YOUR_KEY"
      }
    }
  }
}`}</Code>
      <h2>Generic client</h2>
      <p>
        Any client that speaks MCP streamable HTTP (protocol <code>2025-03-26</code> or
        <code> 2024-11-05</code>) can POST JSON-RPC. A typical initialize:
      </p>
      <Code lang="bash">{`curl -s ${API}/mcp \\
  -H "Authorization: Bearer mk_live_YOUR_KEY" \\
  -H "Content-Type: application/json" \\
  -H "Accept: application/json, text/event-stream" \\
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
      "protocolVersion": "2025-03-26",
      "capabilities": {},
      "clientInfo": {"name": "example", "version": "0.1.0"}
    }
  }'`}</Code>
      <p>Then list tools and call one:</p>
      <Code lang="bash">{`curl -s ${API}/mcp \\
  -H "Authorization: Bearer mk_live_YOUR_KEY" \\
  -H "Content-Type: application/json" \\
  -H "Accept: application/json, text/event-stream" \\
  -d '{
    "jsonrpc": "2.0",
    "id": 2,
    "method": "tools/call",
    "params": {
      "name": "search_leads",
      "arguments": {"job_titles": ["CTO"], "location": "Stockholm", "limit": 10}
    }
  }'`}</Code>
      <p>
        Tool results arrive as a JSON-RPC result whose <code>content</code> is text holding the
        same JSON the REST API returns. A bad argument comes back with <code>isError: true</code>
        and HTTP 200. A bad key is HTTP 401. Rate limits are HTTP 429, shared with the REST API.
      </p>
    </>
  );
}

function EmailsGuide() {
  return (
    <>
      <h1>Emails and polling</h1>
      <p className="lede">
        The search response never waits on SMTP or a pattern guess. That work happens after
        the response, and the next read sees it.
      </p>
      <h2>What you get immediately</h2>
      <p>
        If the person already has an address in Mark’s shared cache, it is returned and marked
        <code> cached</code>. If the stored address came from a pattern guess, it is returned and
        marked <code>pattern-guessed</code>. Both are already on the row. Mark does not invent a
        new address while building the response.
      </p>
      <h2>What stays pending</h2>
      <p>
        A person with no stored result is returned with <code>email: null</code> and
        <code> email_status: "pending"</code>. Mark queues a background lookup for those people
        only. The lookup uses public pages and, when that finds nothing, a pattern guess. It does
        not call a paid email vendor. When it finishes, the address is written back to the cache.
      </p>
      <h2>How to poll</h2>
      <p>
        Keep the <code>search_id</code>. <code>GET /api/v1/leads/searches/{"{search_id}"}</code> returns
        the same lead ids in the same order, with emails refreshed. You can also
        <code> GET /api/v1/leads/{"{id}"}</code> for one person. Stop when
        <code> emails_pending</code> is 0. A lead that was pending can become:
      </p>
      <ul>
        <li><code>cached</code> — a published address was found</li>
        <li><code>pattern-guessed</code> — only a pattern guess was possible</li>
        <li><code>none</code> — the lookup finished with nothing</li>
      </ul>
      <div className="docs-callout">
        <strong>Give the lookup time</strong>
        A page of pending emails is a queue, not a promise of a few seconds. Polling every few
        seconds is enough, and each poll counts toward the rate limit. A 15–30 second gap is a
        reasonable default.
      </div>
      <h2>The page does not grow</h2>
      <p>
        Polling does not add people and does not run another web search. To find more people,
        call search again with a higher <code>offset</code> or different criteria.
      </p>
    </>
  );
}

function CriteriaGuide() {
  return (
    <>
      <h1>Search criteria</h1>
      <p className="lede">
        The fields are the same ideas as a search in the Mark app: titles, a company, a place,
        an industry, and extra keywords. Narrow criteria return a tighter page.
      </p>
      <h2>Job titles</h2>
      <p>
        Pass the role the way a person would write it: <code>Head of Marketing</code>,
        <code> CTO</code>, <code>Software Engineer</code>. Mark expands a title to the aliases it
        already uses in discovery, so “Marketing Manager” also matches close forms of that role.
        Several titles are OR: any one of them can match. Put the title in <code>job_titles</code>,
        not only in the keywords, or title matching will not run.
      </p>
      <h2>Company</h2>
      <p>
        A domain such as <code>acme.com</code> matches that domain. A name such as
        <code> Acme</code> matches the employer name. People at other companies are left out.
      </p>
      <h2>Location</h2>
      <p>
        Use <code>location</code> for a city (<code>Berlin</code>), a country (<code>Germany</code>),
        or a region Mark already understands (<code>Europe</code>). <code>country</code> is the
        same kind of place filter when you want it in its own field. A city that is not itself a
        country is matched against the stored city and region.
      </p>
      <h2>Industry and keywords</h2>
      <p>
        <code>industry</code> is a fragment of the stored industry, so <code>software</code> matches
        “Enterprise Software”. <code>keywords</code> are extra words. A person matches if any
        keyword appears in the title, company, industry, or job function. Keywords are combined
        with the other filters, they do not replace a title.
      </p>
      <h2>Seniority</h2>
      <p>
        <code>c-level</code>, <code>vp</code>, <code>director</code>, <code>manager</code>, and
        <code> individual</code> match the stored seniority. Words such as “CEO” or “Vice President”
        are mapped onto those labels. People with no stored seniority will not match a seniority filter.
      </p>
      <h2>A useful request</h2>
      <Code lang="json">{`{
  "job_titles": ["VP Sales", "Head of Sales"],
  "industry": "logistics",
  "location": "Germany",
  "limit": 30
}`}</Code>
      <p>
        That asks for sales leaders in logistics in Germany, and stops at 30. Adding a company
        name makes it a search for people at that company instead of a whole industry.
      </p>
    </>
  );
}

function LimitsGuide() {
  return (
    <>
      <h1>Limits and pages</h1>
      <p className="lede">Each response is one page. The page is at most 40 leads, and the default is 30.</p>
      <h2>The cap</h2>
      <p>
        <code>limit</code> above 40 is a <code>422</code>, not a silent trim. <code>limit</code> below
        1 is the same. Omit it to get 30. The <code>returned</code> field is how many leads are in
        the body, which can be less than <code>limit</code> when fewer people match.
      </p>
      <h2>The next page</h2>
      <p>
        When <code>truncated</code> is true, <code>total_cached</code> is larger than this page.
        Call search again with <code>offset</code> set to <code>next_offset</code> (the same criteria
        and limit). That page is read from the cache only, so it stays fast and does not start
        another web search.
      </p>
      <Code lang="json">{`{ "job_titles": ["CTO"], "location": "Sweden", "limit": 40, "offset": 40 }`}</Code>
      <p>
        Offset is capped at 2000. Pages can overlap slightly if a live search on the first page
        wrote new people into the cache before you asked for the next offset. Treat lead
        <code> id</code> as the identity and drop duplicates.
      </p>
      <h2>Time budget</h2>
      <p>
        Live search, used only when offset is 0 and the cache cannot fill the page, stops around
        <code> budget_ms</code> (6000 by default). <code>complete: false</code> means the budget
        ended before the page filled. The leads you did get are still saved, and you can poll them
        for emails. Call again later; people found on the first call are in the cache, so the next
        call is often a cache read.
      </p>
      <h2>Rate limit</h2>
      <p>
        60 requests per minute per key, including polls, lead lookups, and MCP calls. A search and
        the poll that follows it are two requests.
      </p>
    </>
  );
}

function Practices() {
  return (
    <>
      <h1>Best practices</h1>
      <ul>
        <li>Ask for a title and a place together. A title alone is a very wide page of the cache.</li>
        <li>Use <code>limit: 30</code> unless you have a reason to take the full 40.</li>
        <li>Store <code>search_id</code> and poll it. Do not re-run the same search just to see if an email arrived.</li>
        <li>Treat <code>pattern-guessed</code> as a guess. Confirm it before you send mail.</li>
        <li>Treat <code>none</code> as finished. Polling again will not create an address.</li>
        <li>Page with <code>offset</code> when <code>truncated</code> is true, instead of raising <code>limit</code> past 40.</li>
        <li>Keep the API key in a secret store. Revoke it from API keys when a laptop or a bot is retired.</li>
        <li>Back off on <code>429</code> for the <code>Retry-After</code> seconds. The counter is per key, so a second key is not a workaround you should build.</li>
        <li>Expect the first search for a brand-new niche to take up to the time budget. The same search a moment later should be much faster, because new people were written to the cache.</li>
      </ul>
    </>
  );
}

function Faq() {
  return (
    <>
      <h1>FAQ</h1>
      <h2>Why is the email null?</h2>
      <p>
        Mark did not have an address stored for that person at the time of the call. Check
        <code> email_status</code>. <code>pending</code> means a lookup is queued. <code>none</code> means
        a lookup already finished without an address.
      </p>
      <h2>Will the call wait until emails are found?</h2>
      <p>No. The response returns as soon as the people are chosen. Email lookup is a separate job.</p>
      <h2>Where do new people go?</h2>
      <p>
        People found by the live search on an API call are written to the same shared cache the
        Mark app uses. A later call, including from the app, can read them.
      </p>
      <h2>Can I ask for 100 leads?</h2>
      <p>No. The maximum page is 40. Use <code>offset</code> to read further into the cache.</p>
      <h2>Does this use Hunter, Apollo, or another email API?</h2>
      <p>No. Discovery is public web search. Email lookup is the cache, public pages, and pattern guesses.</p>
      <h2>Can I use my login token on /api/v1?</h2>
      <p>
        No. <code>/api/v1</code> accepts only an <code>mk_live_</code> key. The login token is for
        the app, including creating keys at <code>/api/account/api-keys</code>.
      </p>
      <h2>Why did get_lead return 404 for an id I did not search?</h2>
      <p>Lead lookup only returns people this account has already received from a search.</p>
      <h2>Where is the OpenAPI file?</h2>
      <p>
        <a href="/api/openapi.json">/api/openapi.json</a>, with Swagger at <a href="/api/docs">/api/docs</a> and
        ReDoc at <a href="/api/redoc">/api/redoc</a>.
      </p>
    </>
  );
}

function Changelog() {
  return (
    <>
      <h1>Changelog</h1>
      <h2>2026-12-15 — Leads API v1</h2>
      <ul>
        <li><code>POST /api/v1/leads/search</code>, poll, and lead lookup.</li>
        <li>Mark API keys, created and revoked from the app. 60 requests per minute per key.</li>
        <li>Pages default to 30 leads and cannot exceed 40. Email lookup does not block the response.</li>
        <li>MCP tools <code>search_leads</code>, <code>get_search</code>, and <code>get_lead</code> at <code>/mcp</code>.</li>
        <li>This documentation site.</li>
      </ul>
    </>
  );
}

const PAGES = {
  overview: Overview,
  quickstart: Quickstart,
  authentication: Authentication,
  reference: Reference,
  mcp: Mcp,
  emails: EmailsGuide,
  criteria: CriteriaGuide,
  limits: LimitsGuide,
  practices: Practices,
  faq: Faq,
  changelog: Changelog,
};

export default function DocsSite() {
  const [path, setPath] = useState(window.location.pathname);
  const [menuOpen, setMenuOpen] = useState(false);
  const pageId = pageFromPath(path);
  const Page = PAGES[pageId] || Overview;

  useEffect(() => {
    document.title = `${TITLES[pageId] || "Docs"} · Mark Docs`;
    function onPop() {
      setPath(window.location.pathname);
    }
    function onKey(event) {
      if (event.key === "Escape") setMenuOpen(false);
    }
    window.addEventListener("popstate", onPop);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("popstate", onPop);
      window.removeEventListener("keydown", onKey);
    };
  }, [pageId]);

  function open(event, href) {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
    event.preventDefault();
    if (window.location.pathname !== href) {
      window.history.pushState(null, "", href);
    }
    setPath(href);
    setMenuOpen(false);
    window.scrollTo(0, 0);
  }

  function renderLink(item) {
    return (
      <a
        key={item.id}
        href={item.href}
        className={item.id === pageId ? "active" : ""}
        aria-current={item.id === pageId ? "page" : undefined}
        onClick={(event) => open(event, item.href)}
      >
        {item.label}
      </a>
    );
  }

  return (
    <div className="docs">
      {menuOpen && (
        <button type="button" className="docs-backdrop" aria-label="Close menu" onClick={() => setMenuOpen(false)} />
      )}
      <aside className={`docs-side${menuOpen ? " is-open" : ""}`} aria-hidden={!menuOpen && typeof window !== "undefined" && window.innerWidth < 860 ? true : undefined}>
        <button type="button" className="docs-side-close" onClick={() => setMenuOpen(false)}>
          Close
        </button>
        <a className="docs-brand" href="/">
          <span className="docs-mark">M</span>
          <span>Mark<small>Developer docs</small></span>
        </a>
        <nav className="docs-nav" aria-label="Documentation">
          {NAV.map((item) =>
            item.items ? (
              <div key={item.label}>
                <p className="docs-nav-label">{item.label}</p>
                {item.items.map(renderLink)}
              </div>
            ) : (
              renderLink(item)
            )
          )}
        </nav>
      </aside>
      <div className="docs-main">
        <div className="docs-top">
          <button type="button" className="docs-menu" onClick={() => setMenuOpen((open) => !open)}>
            {menuOpen ? "Close" : "Menu"}
          </button>
          <span />
          <a href="/">Back to Mark</a>
        </div>
        <article className="docs-article">
          <Page />
        </article>
      </div>
    </div>
  );
}
