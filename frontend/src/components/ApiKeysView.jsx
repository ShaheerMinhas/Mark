import { useCallback, useEffect, useState } from "react";
import { api } from "../api/client.js";

function formatWhen(value) {
  if (!value) return "Never";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "Never";
  return date.toLocaleString();
}

export default function ApiKeysView() {
  const [keys, setKeys] = useState([]);
  const [name, setName] = useState("");
  const [secret, setSecret] = useState("");
  const [copied, setCopied] = useState(false);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    const rows = await api("/api/account/api-keys");
    setKeys(rows);
  }, []);

  useEffect(() => {
    load().catch((err) => setMessage(err.message));
  }, [load]);

  async function createKey(event) {
    event.preventDefault();
    if (!name.trim()) return;
    setBusy(true);
    setMessage("");
    setCopied(false);
    try {
      const created = await api("/api/account/api-keys", {
        method: "POST",
        body: { name: name.trim() },
      });
      setSecret(created.key);
      setName("");
      await load();
    } catch (err) {
      setMessage(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function revoke(row) {
    if (row.revoked_at) return;
    if (!window.confirm(`Revoke “${row.name}”? Apps using it will stop working.`)) return;
    setMessage("");
    setSecret("");
    try {
      await api(`/api/account/api-keys/${row.id}`, { method: "DELETE" });
      await load();
    } catch (err) {
      setMessage(err.message);
    }
  }

  async function copySecret() {
    try {
      await navigator.clipboard.writeText(secret);
      setCopied(true);
    } catch {
      setCopied(false);
      setMessage("Could not copy. Select the key and copy it manually.");
    }
  }

  return (
    <section className="api-keys">
      <p className="app-kicker">Developers</p>
      <h1>API keys</h1>
      <p className="lede">
        Keys call the leads API and the MCP server. Mark stores only a hash, so the full key is shown once.
        Read the <a href="/docs">docs</a> for the endpoints, the email cache, and client setup.
      </p>

      <form className="api-key-form" onSubmit={createKey}>
        <input
          className="note-input"
          value={name}
          onChange={(event) => setName(event.target.value)}
          placeholder="Key name, e.g. Claude Desktop"
          maxLength={120}
          aria-label="Key name"
          required
        />
        <button type="submit" className="btn-new-search" disabled={busy}>
          {busy ? "Creating…" : "Create key"}
        </button>
      </form>

      {secret && (
        <div className="api-key-banner" role="status">
          <p>Copy this key now. Mark will not show it again.</p>
          <div className="api-key-secret">
            <code>{secret}</code>
            <button type="button" className="btn-new-search" onClick={copySecret}>
              {copied ? "Copied" : "Copy"}
            </button>
          </div>
        </div>
      )}

      {message && <p className="people-sub">{message}</p>}

      {keys.length === 0 ? (
        <p className="people-sub">No keys yet.</p>
      ) : (
        <ul className="api-key-list">
          {keys.map((row) => (
            <li key={row.id} className={`api-key-row${row.revoked_at ? " is-revoked" : ""}`}>
              <div>
                <strong>{row.name}</strong>
                <span className="api-key-meta">
                  {row.prefix}… · created {formatWhen(row.created_at)} · last used {formatWhen(row.last_used_at)}
                  {row.revoked_at ? ` · revoked ${formatWhen(row.revoked_at)}` : ""}
                </span>
              </div>
              {row.revoked_at ? (
                <span>Revoked</span>
              ) : (
                <button type="button" className="api-key-revoke" onClick={() => revoke(row)}>
                  Revoke
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
