// Settings → Model providers: gateways given by their URL and key (settings.json's `providers`, atrium/providers.py),
// whose models the composer's model picker offers to each harness that can talk to them. The key is written, never read
// back: a saved one shows as its last characters, and stays unless a new one is typed. Under Models, each model's
// harnesses: as the gateway's labels give them (every harness for a model it doesn't label), or as set here by hand.
import { useCallback, useEffect, useMemo, useState } from "react";
import { AlertTriangle, Check, Plus, RefreshCw, RotateCcw, Trash2 } from "lucide-react";
import { api, ProviderInfo, ProviderInput, ProviderModel } from "../api";
import { useAppState } from "../store";
import { clsx } from "../util";
import { Spinner } from "./ui";
import { HarnessIcon, ModelIcon } from "./BrandIcons";

interface Row {
  key: string; // the form's own: a row being renamed is still the same row
  name: string;
  base_url: string;
  api_key: string; // typed here ("" = the saved one stays)
  models: Record<string, string[]>; // model id → the harnesses it goes to, set by hand (the provider's `models`)
  saved?: ProviderInfo; // as saved: its name is the key's (key_from)
  test?: { busy: boolean; error?: string; models?: ProviderModel[] };
}

const rowOf = (p: ProviderInfo): Row => ({ key: p.name, name: p.name, base_url: p.base_url, api_key: "", models: { ...p.overrides }, saved: p });
const sameSet = (a: string[], b: string[]) => a.length === b.length && a.every((x) => b.includes(x));
const sameModels = (a: Record<string, string[]>, b: Record<string, string[]>) =>
  Object.keys(a).length === Object.keys(b).length && Object.entries(a).every(([id, hs]) => !!b[id] && sameSet(hs, b[id]));
// the saved list may not be this gateway's any more: fetched again before it shows
const moved = (r: Row) => !r.saved || r.base_url !== r.saved.base_url || !!r.api_key;
const changed = (r: Row) => moved(r) || r.name !== r.saved!.name || !sameModels(r.models, r.saved!.overrides ?? {});
// where a model goes: as set by hand, else as its labels say (an older server's list: where it went)
const autoOf = (m: ProviderModel) => m.auto ?? m.harnesses;
const NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$/;

/** The form, and what the dialog's footer shows for it. */
export function useProvidersForm() {
  const { toast, refreshMeta, meta } = useAppState("toast", "refreshMeta", "meta");
  const [saved, setSaved] = useState<ProviderInfo[] | null>(null);
  const [rows, setRows] = useState<Row[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const harnesses = useMemo(() => (meta?.harnesses ?? []).map((h) => ({ id: h.id, label: h.label })), [meta]);
  const byHand = !!meta?.features?.includes("provider_models"); // an older server drops what is set by hand
  const labels = useMemo(() => Object.fromEntries(harnesses.map((h) => [h.id, h.label])), [harnesses]);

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
    name: r.name.trim(), base_url: r.base_url.trim(), gemini_base_url: r.saved?.gemini_base_url ?? undefined, models: r.models,
    ...(r.api_key.trim() ? { api_key: r.api_key.trim() } : { key_from: r.saved?.name }),
  });

  // a harness ticked or unticked for a model: set by hand, or back to automatic once that is what its labels give
  const toggle = (r: Row, m: ProviderModel, h: string) => {
    const now = r.models[m.id] ?? autoOf(m);
    const next = harnesses.map((x) => x.id).filter((x) => (x === h ? !now.includes(x) : now.includes(x)));
    setModel(r, m.id, sameSet(next, autoOf(m)) ? undefined : next);
  };
  const setModel = (r: Row, id: string, hs: string[] | undefined) => {
    const { [id]: _was, ...rest } = r.models;
    patch(r.key, { models: hs ? { ...rest, [id]: hs } : rest });
  };

  const test = async (r: Row) => {
    patch(r.key, { test: { busy: true } });
    try {
      const res = await api.testProvider(input(r));
      patch(r.key, { test: { busy: false, models: res.models } });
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
    setRows((rs) => [...rs, { key: `new-${Date.now()}`, name, base_url: "", api_key: "", models: {} }]);
  };

  const view = (
    <div className="settings-editor">
      <div className="settings-head">
        <div className="row" style={{ gap: 8 }}>
          <span style={{ fontWeight: 600 }}>Model providers</span>
        </div>
        <div className="muted" style={{ fontSize: 12.5 }}>
          Gateways whose models the composer's model picker offers. Atrium asks <span className="mono">&lt;URL&gt;/v1/models</span> with
          the key, and gives each harness the models the gateway says it can talk to (one it doesn't label, every harness; change
          that under Models); a model picked from here runs on that gateway, whatever the harness's own config files say. Kept in
          Atrium's settings.json.
        </div>
      </div>
      <div className="providers-form">
        {!saved && !error && (
          <div className="empty-state">
            <Spinner />
          </div>
        )}
        {rows.map((r) => {
          const models = r.test?.models ?? (moved(r) ? undefined : r.saved?.models);
          const counts: Record<string, number> = {};
          for (const m of models ?? []) for (const h of r.models[m.id] ?? autoOf(m)) counts[h] = (counts[h] ?? 0) + 1;
          const unlabelled = (models ?? []).filter((m) => m.labelled === false && !r.models[m.id]).length;
          const err = r.test?.error ?? (moved(r) || r.test ? undefined : r.saved?.error);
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
                      {harnesses.filter((h) => counts[h.id]).map((h) => (
                        <span key={h.id} className="pill">
                          {h.label} {counts[h.id]}
                        </span>
                      ))}
                    </>
                  ) : moved(r) ? (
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
                  <summary>Models{unlabelled > 0 && <span className="muted"> · {unlabelled} not labelled by the gateway</span>}</summary>
                  <div className="provider-models-hint">
                    Where each model is offered: as the gateway labels it, and a model it doesn't label in every harness.{" "}
                    {byHand ? "Tap a harness to change that." : "Restart Atrium to change that here (its server is older than this page)."}
                  </div>
                  <ul>
                    {models.map((m) => {
                      const hand = r.models[m.id];
                      const on = hand ?? autoOf(m);
                      return (
                        <li key={m.id} className={clsx(hand && "hand")}>
                          <ModelIcon model={m.id} size={13} />
                          <span className="mono provider-model-id">{m.id}</span>
                          {m.labelled === false && !hand && <span className="muted provider-model-note">not labelled</span>}
                          <span className="provider-model-to">
                            {harnesses.map((h) => {
                              const offered = on.includes(h.id);
                              const tip = `${h.label}: ${offered ? "offered" : "not offered"}${hand ? " (set here)" : ""}`;
                              return (
                                <button key={h.id} className={clsx("icon-btn sm harness-toggle", offered && "on")} aria-pressed={offered} disabled={!byHand}
                                  aria-label={`${m.id} · ${tip}`} data-tip={tip} onClick={() => toggle(r, m, h.id)}>
                                  <HarnessIcon id={h.id} size={14} />
                                </button>
                              );
                            })}
                            <button className="icon-btn sm provider-model-reset" disabled={!hand || !byHand} aria-label={`${m.id}: back to the gateway's labels`}
                              data-tip={hand ? `Back to ${autoOf(m).map((h) => labels[h] ?? h).join(", ") || "none"} (the gateway's labels)` : "As the gateway labels it"}
                              onClick={() => setModel(r, m.id, undefined)}>
                              <RotateCcw size={13} />
                            </button>
                          </span>
                        </li>
                      );
                    })}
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
