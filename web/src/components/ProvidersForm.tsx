// Settings → Model providers: gateways given by their URL and key (settings.json's `providers`, atrium/providers.py),
// whose models the composer's model picker offers to each harness that can talk to them. The key is written, never read
// back: a saved one shows as its last characters, and stays unless a new one is typed.
import { useCallback, useEffect, useMemo, useState } from "react";
import { AlertTriangle, Check, Plus, RefreshCw, Trash2 } from "lucide-react";
import { api, ProviderInfo, ProviderInput, ProviderModel } from "../api";
import { useAppState } from "../store";
import { clsx } from "../util";
import { Spinner } from "./ui";
import { ModelIcon } from "./BrandIcons";

interface Row {
  key: string; // the form's own: a row being renamed is still the same row
  name: string;
  base_url: string;
  api_key: string; // typed here ("" = the saved one stays)
  saved?: ProviderInfo; // as saved: its name is the key's (key_from)
  test?: { busy: boolean; error?: string; models?: ProviderModel[]; counts?: Record<string, number> };
}

const rowOf = (p: ProviderInfo): Row => ({ key: p.name, name: p.name, base_url: p.base_url, api_key: "", saved: p });
const changed = (r: Row) => !r.saved || r.name !== r.saved.name || r.base_url !== r.saved.base_url || !!r.api_key;
const NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$/;

/** The form, and what the dialog's footer shows for it. */
export function useProvidersForm() {
  const { toast, refreshMeta, meta } = useAppState("toast", "refreshMeta", "meta");
  const [saved, setSaved] = useState<ProviderInfo[] | null>(null);
  const [rows, setRows] = useState<Row[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const labels = useMemo(() => Object.fromEntries((meta?.harnesses ?? []).map((h) => [h.id, h.label])), [meta]);

  const reset = useCallback((list: ProviderInfo[]) => {
    setSaved(list);
    setRows(list.map(rowOf));
    setError(null);
  }, []);
  useEffect(() => {
    api.providers().then((r) => reset(r.providers), (e) => setError(e.message || String(e)));
  }, [reset]);

  const dirty = !!saved && (rows.length !== saved.length || rows.some((r, i) => changed(r) || r.saved !== saved[i]));
  const patch = (key: string, p: Partial<Row>) => setRows((rs) => rs.map((r) => (r.key === key ? { ...r, ...p, test: "test" in p ? p.test : r.test } : r)));
  const problem = rows.map((r) => (!NAME.test(r.name.trim()) ? `“${r.name}”: a name has letters, digits, '.', '_' and '-' only`
    : rows.filter((x) => x.name.trim() === r.name.trim()).length > 1 ? `two providers are named “${r.name}”`
    : !/^https?:\/\/\S+$/.test(r.base_url.trim()) ? `${r.name}: the URL starts with http:// or https://` : null)).find(Boolean) ?? null;

  const input = (r: Row): ProviderInput => ({
    name: r.name.trim(), base_url: r.base_url.trim(), gemini_base_url: r.saved?.gemini_base_url ?? undefined,
    ...(r.api_key.trim() ? { api_key: r.api_key.trim() } : { key_from: r.saved?.name }),
  });

  const test = async (r: Row) => {
    patch(r.key, { test: { busy: true } });
    try {
      const res = await api.testProvider(input(r));
      patch(r.key, { test: { busy: false, models: res.models, counts: res.counts } });
    } catch (e: any) {
      patch(r.key, { test: { busy: false, error: e.message || String(e) } });
    }
  };

  const save = useCallback(async () => {
    if (!dirty || busy) return;
    if (problem) return setError(problem);
    setBusy(true);
    setError(null);
    try {
      const res = await api.saveProviders(rows.map(input));
      reset(res.providers);
      toast("Model providers saved", "ok");
      void refreshMeta();
    } catch (e: any) {
      setError(e.message || String(e));
    } finally {
      setBusy(false);
    }
  }, [dirty, busy, problem, rows, reset, toast, refreshMeta]);

  const add = () => {
    const taken = new Set(rows.map((r) => r.name));
    let n = rows.length + 1;
    while (taken.has(`provider-${n}`)) n++;
    const name = `provider-${n}`;
    setRows((rs) => [...rs, { key: `new-${Date.now()}`, name, base_url: "", api_key: "" }]);
  };

  const view = (
    <div className="settings-editor">
      <div className="settings-head">
        <div className="row" style={{ gap: 8 }}>
          <span style={{ fontWeight: 600 }}>Model providers</span>
        </div>
        <div className="muted" style={{ fontSize: 12.5 }}>
          Gateways whose models the composer's model picker offers. Atrium asks <span className="mono">&lt;URL&gt;/v1/models</span> with
          the key, and gives each harness the models it can talk to; a model picked from here runs on that gateway, whatever the
          harness's own config files say. Kept in Atrium's settings.json.
        </div>
      </div>
      <div className="providers-form">
        {!saved && !error && (
          <div className="empty-state">
            <Spinner />
          </div>
        )}
        {rows.map((r) => {
          const models = r.test?.models ?? (changed(r) ? undefined : r.saved?.models);
          const counts = r.test?.counts ?? (changed(r) ? undefined : r.saved?.counts);
          const err = r.test?.error ?? (changed(r) || r.test ? undefined : r.saved?.error);
          return (
            <div key={r.key} className="provider-card">
              <div className="provider-fields">
                <label className="field provider-name">
                  <span>Name</span>
                  <input className="input" value={r.name} spellCheck={false} autoCapitalize="off" onChange={(e) => patch(r.key, { name: e.target.value, test: undefined })} />
                </label>
                <label className="field provider-url">
                  <span>Base URL</span>
                  <input className="input mono" value={r.base_url} placeholder="https://gateway.example.com" spellCheck={false} autoCapitalize="off" inputMode="url"
                    onChange={(e) => patch(r.key, { base_url: e.target.value, test: undefined })} />
                </label>
                <label className="field provider-key">
                  <span>API key</span>
                  <input className="input mono" type="password" autoComplete="off" value={r.api_key}
                    placeholder={r.saved?.key_set ? `saved (${r.saved.key_hint || "…"}): type to replace` : "sent as x-api-key and as a Bearer token"}
                    onChange={(e) => patch(r.key, { api_key: e.target.value, test: undefined })} />
                </label>
              </div>
              <div className="provider-status">
                <button className="icon-btn" onClick={() => void test(r)} disabled={r.test?.busy || !r.base_url.trim()} aria-label="Fetch the models" data-tip="Fetch the models now">
                  {r.test?.busy ? <Spinner /> : <RefreshCw size={14} />}
                </button>
                <span className={clsx("grow provider-summary", err && "err")}>
                  {err ? (
                    <>
                      <AlertTriangle size={13} /> {err}
                    </>
                  ) : models ? (
                    <>
                      <Check size={13} /> {models.length} model{models.length === 1 ? "" : "s"}
                      {Object.entries(counts ?? {}).map(([h, n]) => (
                        <span key={h} className="pill">
                          {labels[h] ?? h} {n}
                        </span>
                      ))}
                    </>
                  ) : changed(r) ? (
                    "Fetch the models to check the URL and key"
                  ) : r.saved?.loading ? (
                    "Fetching the models…"
                  ) : null}
                </span>
                <button className="icon-btn" onClick={() => setRows((rs) => rs.filter((x) => x.key !== r.key))} aria-label={`Remove ${r.name}`} data-tip="Remove this provider">
                  <Trash2 size={14} />
                </button>
              </div>
              {models && models.length > 0 && (
                <details className="provider-models">
                  <summary>Models</summary>
                  <ul>
                    {models.map((m) => (
                      <li key={m.id}>
                        <ModelIcon model={m.id} size={13} />
                        <span className="mono grow">{m.id}</span>
                        <span className="muted">{m.harnesses.map((h) => labels[h] ?? h).join(", ") || "no harness"}</span>
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </div>
          );
        })}
        {saved && (
          <button className="btn provider-add" onClick={add}>
            <Plus size={14} /> Add provider
          </button>
        )}
      </div>
    </div>
  );

  const footer = (
    <>
      <span className={clsx("settings-status grow", (error || (dirty && problem)) && "err")}>
        {error || (dirty && problem) ? (
          <>
            <AlertTriangle size={13} /> {error || problem}
          </>
        ) : dirty ? (
          "Unsaved changes"
        ) : saved ? (
          <>
            <Check size={13} /> Saved in settings.json
          </>
        ) : null}
      </span>
      <button className="btn btn-ghost" disabled={!dirty || busy} onClick={() => saved && reset(saved)}>
        Revert
      </button>
      <button className="btn btn-primary" disabled={!dirty || busy || !!problem} onClick={() => void save()}>
        {busy && <Spinner />} Save
      </button>
    </>
  );
  return { view, footer, dirty, save };
}
