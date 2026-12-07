import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown, ChevronUp, Pencil, Plus, Route, Sparkles, X } from "lucide-react";
import { api, RoadmapStep, RoadmapStepStatus, SessionRoadmap, SessionRow } from "../api";
import { useApp } from "../store";
import { tipLayer } from "../tips";
import { clsx } from "../util";
import { Modal, useFullscreenElement } from "./ui";

const MAX_STEPS = 40;
const autoTriedSessions = new Set<string>();

const STATUS_ORDER: RoadmapStepStatus[] = ["todo", "in_progress", "done", "blocked"];

export const ROADMAP_STATUS_META: Record<RoadmapStepStatus, { label: string; short: string }> = {
  done: { label: "Done", short: "Done" },
  in_progress: { label: "In Progress", short: "Active" },
  todo: { label: "Not Started", short: "Todo" },
  blocked: { label: "Blocked", short: "Blocked" },
};

function nextStatus(st: RoadmapStepStatus): RoadmapStepStatus {
  const idx = STATUS_ORDER.indexOf(st);
  return STATUS_ORDER[(idx + 1) % STATUS_ORDER.length]!;
}

interface RoadmapWindow {
  start: number;
  end: number;
  leftHidden: number;
  rightHidden: number;
  leftAllDone: boolean;
}

/** Pick a focus slice centered on the active step so arbitrarily long roadmaps stay 1 clean row by default. */
function computeRoadmapWindow(steps: RoadmapStep[], cap: number): RoadmapWindow {
  const n = steps.length;
  if (n <= cap) {
    return { start: 0, end: n, leftHidden: 0, rightHidden: 0, leftAllDone: false };
  }
  let focus = steps.findIndex((s) => s.status === "in_progress");
  if (focus < 0) focus = steps.findIndex((s) => s.status === "blocked");
  if (focus < 0) focus = steps.findIndex((s) => s.status === "todo");
  if (focus < 0) focus = n - 1;

  const half = Math.floor((cap - 1) / 2);
  let start: number;
  let end: number;
  if (focus <= half) {
    start = 0;
    end = cap - 1;
  } else if (focus >= n - 1 - half) {
    start = n - (cap - 1);
    end = n;
  } else {
    const mid = Math.max(1, cap - 2);
    start = focus - Math.floor(mid / 2);
    end = start + mid;
    if (start === 1) {
      start = 0;
      end = cap - 1;
    } else if (end === n - 1) {
      start = n - (cap - 1);
      end = n;
    }
  }
  const leftHidden = start;
  const rightHidden = n - end;
  const leftAllDone = leftHidden > 0 && steps.slice(0, start).every((s) => s.status === "done");
  return { start, end, leftHidden, rightHidden, leftAllDone };
}

/** Anchored step detail + one-tap status switcher rendered in a portal so it clears .topbar/.chatcol layers. */
function StepPopover({
  anchor,
  step,
  index,
  total,
  busy,
  onSelectStatus,
  onEdit,
  onClose,
}: {
  anchor: HTMLElement;
  step: RoadmapStep;
  index: number;
  total: number;
  busy: boolean;
  onSelectStatus: (status: RoadmapStepStatus) => void;
  onEdit: () => void;
  onClose: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const place = () => {
      if (!anchor.isConnected) {
        onClose();
        return;
      }
      const r = anchor.getBoundingClientRect();
      const w = el.offsetWidth;
      const h = el.offsetHeight;
      const container = anchor.closest(".roadmap-bar, .chatcol")?.getBoundingClientRect();
      const minLeft = container ? Math.max(8, container.left + 8) : 8;
      const maxRight = container ? Math.min(window.innerWidth - 8, container.right - 8) : window.innerWidth - 8;
      const left = Math.max(minLeft, Math.min(maxRight - w, r.left + r.width / 2 - w / 2));
      const below = r.bottom + 8;
      const top = below + h <= window.innerHeight - 8 ? below : Math.max(8, r.top - h - 8);
      el.style.left = `${Math.round(left)}px`;
      el.style.top = `${Math.round(top)}px`;
      el.style.opacity = "1";
    };
    place();
    const track = anchor.closest(".rm-track");
    const onScroll = () => onClose();
    window.addEventListener("resize", place);
    track?.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      window.removeEventListener("resize", place);
      track?.removeEventListener("scroll", onScroll);
    };
  }, [anchor, step, onClose]);

  useEffect(() => {
    const onDown = (e: PointerEvent) => {
      const target = e.target as Node;
      if (ref.current?.contains(target) || anchor.contains(target)) return;
      onClose();
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        onClose();
        if (anchor.isConnected) anchor.focus();
      }
    };
    document.addEventListener("pointerdown", onDown);
    window.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [anchor, onClose]);

  return createPortal(
    <div ref={ref} className="rm-popover" role="dialog" aria-label={`Step ${index + 1}: ${step.label}`}>
      <div className="rm-pop-head">
        <span className="rm-pop-idx">
          {index + 1}/{total}
        </span>
        <span className="rm-pop-title">{step.label}</span>
      </div>
      {step.note && <div className="rm-pop-note">{step.note}</div>}
      <div className="rm-pop-statuses">
        {(["done", "in_progress", "todo", "blocked"] as RoadmapStepStatus[]).map((st) => (
          <button
            key={st}
            className={clsx("rm-pop-st", `st-${st}`, step.status === st && "on")}
            disabled={busy}
            onClick={() => onSelectStatus(st)}
          >
            <span className={clsx("rm-pop-dot", `st-${st}`)} />
            <span>{ROADMAP_STATUS_META[st].short}</span>
          </button>
        ))}
      </div>
      <div className="rm-pop-foot">
        <button
          className="btn btn-sm btn-ghost"
          onClick={() => {
            onClose();
            onEdit();
          }}
        >
          <Pencil size={12} />
          Edit roadmap
        </button>
      </div>
    </div>,
    tipLayer(),
  );
}

/** Compact node-and-line roadmap pinned directly underneath the session header. */
export function SessionRoadmapBar({
  pid,
  session,
  onEdit,
}: {
  pid: string;
  session: SessionRow | undefined;
  onEdit: () => void;
}) {
  const setSessionRoadmap = useApp((s) => s.setSessionRoadmap);
  const setRoadmapInferring = useApp((s) => s.setRoadmapInferring);
  const toast = useApp((s) => s.toast);
  const roadmap = session?.roadmap;
  const inferring = useApp((s) => (session ? !!s.roadmapInferring[session.id] : false));
  const barRef = useRef<HTMLDivElement>(null);
  const [selected, setSelected] = useState<{ id: string; index: number; el: HTMLElement } | null>(null);
  const [busy, setBusy] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [cap, setCap] = useState(() => (typeof window !== "undefined" && window.innerWidth < 560 ? 5 : 7));

  useEffect(() => {
    setSelected(null);
    setExpanded(false);
  }, [session?.id]);

  const steps = roadmap?.steps ?? [];
  const goal = roadmap?.goal ?? "";
  const hasContent = !!(roadmap && (goal || steps.length > 0));

  useEffect(() => {
    if (!session || hasContent || session.role !== "worker") return;
    // Let active/starting sessions use the agent's own board.roadmap or on_turn_end backfill
    if (session.live === "starting" || session.live === "running") return;
    const key = `${pid}:${session.id}`;
    if (autoTriedSessions.has(key)) return;
    let cancelled = false;
    const timer = window.setTimeout(() => {
      if (cancelled) return;
      autoTriedSessions.add(key);
      const startedAt = Date.now();
      api
        .inferRoadmap(pid, session.id, { auto: true })
        .then((res) => {
          if (cancelled || useApp.getState().project?.id !== pid) return;
          if (res.roadmap) setSessionRoadmap(session.id, res.roadmap);
          else if (res.inferring) setRoadmapInferring(session.id, true, startedAt);
        })
        .catch(() => {
          // Allow retry on next visit if the request itself failed (e.g. server restarting)
          autoTriedSessions.delete(key);
        });
    }, 450);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [pid, session?.id, session?.role, session?.live, hasContent, setSessionRoadmap, setRoadmapInferring]);

  useEffect(() => {
    setSelected(null);
  }, [cap]);

  useEffect(() => {
    if (steps.length <= cap && expanded) {
      setExpanded(false);
    }
  }, [steps.length, cap, expanded]);

  useEffect(() => {
    if (!selected) return;
    const curSteps = roadmap?.steps ?? [];
    const cur = curSteps[selected.index];
    if (!cur || (cur.id || String(selected.index)) !== selected.id || !selected.el.isConnected) {
      setSelected(null);
    }
  }, [roadmap, selected]);

  useEffect(() => {
    const el = barRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const update = () => {
      const w = el.clientWidth;
      if (w <= 0) return;
      const next = w < 300 ? 4 : w < 520 ? 5 : 7;
      setCap((cur) => (cur === next ? cur : next));
    };
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, [hasContent]);

  const closePopover = useCallback(() => setSelected(null), []);

  const triggerManualAuto = () => {
    if (!session || inferring) return;
    const sid = session.id;
    const startedAt = Date.now();
    setRoadmapInferring(sid, true);
    api
      .inferRoadmap(pid, sid, { auto: false })
      .then((res) => {
        if (useApp.getState().project?.id !== pid) return;
        if (res.roadmap) {
          setSessionRoadmap(sid, res.roadmap);
        } else if (!res.inferring) {
          setRoadmapInferring(sid, false);
          toast("No roadmap could be inferred yet — try adding one manually.", "info");
        } else {
          setRoadmapInferring(sid, true, startedAt);
        }
      })
      .catch((e: any) => {
        if (useApp.getState().project?.id !== pid) return;
        setRoadmapInferring(sid, false);
        toast(e?.message || "Failed to generate roadmap", "error");
      });
  };

  if (!hasContent) {
    if (inferring) {
      return (
        <div ref={barRef} className="roadmap-bar is-empty" aria-label="Session roadmap" aria-live="polite">
          <div className="rm-empty-row">
            <button
              type="button"
              className="rm-empty-btn is-inferring"
              disabled={!session}
              onClick={onEdit}
              aria-busy="true"
              aria-label="Generating session roadmap — click to edit manually"
              data-tip="Automatically building Roadmap from session history — click to edit manually"
            >
              <span className="rm-empty-dots" aria-hidden="true">
                <span className="rm-empty-dot" />
                <span className="rm-empty-line" />
                <span className="rm-empty-dot" />
                <span className="rm-empty-line" />
                <span className="rm-empty-dot" />
              </span>
              <span className="rm-empty-text ellipsis">
                Roadmap · Analyzing session history…
              </span>
            </button>
          </div>
        </div>
      );
    }
    return (
      <div ref={barRef} className="roadmap-bar is-empty" aria-label="Session roadmap">
        <div className="rm-empty-row">
          <button
            type="button"
            className="rm-empty-btn"
            disabled={!session}
            onClick={onEdit}
            aria-label="Set session roadmap"
            data-tip="Set session roadmap manually, or tell the agent in chat"
          >
            <span className="rm-empty-dots" aria-hidden="true">
              <span className="rm-empty-dot" />
              <span className="rm-empty-line" />
              <span className="rm-empty-dot" />
              <span className="rm-empty-line" />
              <span className="rm-empty-dot" />
            </span>
            <span className="rm-empty-text ellipsis">
              Roadmap · Click to set goal &amp; steps, or tell the agent
            </span>
            <span className="rm-empty-cta">
              <Plus size={12} />
              <span>Set</span>
            </span>
          </button>
          {session && session.role === "worker" && (
            <button
              type="button"
              className="rm-auto-btn"
              onClick={triggerManualAuto}
              aria-label="Auto-generate roadmap from history"
              data-tip="Auto-generate Roadmap from this session's history"
            >
              <Sparkles size={12} />
              <span>Auto</span>
            </button>
          )}
        </div>
      </div>
    );
  }

  if (!session) return null;

  const doneCount = steps.filter((s) => s.status === "done").length;
  const allDone = steps.length > 0 && doneCount === steps.length;
  const isFoldable = steps.length > cap;
  const showExpanded = isFoldable && expanded;
  const win = showExpanded
    ? { start: 0, end: steps.length, leftHidden: 0, rightHidden: 0, leftAllDone: false }
    : computeRoadmapWindow(steps, cap);
  const visibleSteps = steps.slice(win.start, win.end);
  const activeStep =
    selected && steps[selected.index] && (steps[selected.index]!.id || String(selected.index)) === selected.id
      ? steps[selected.index]!
      : null;

  const toggleExpanded = () => {
    setSelected(null);
    setExpanded((e) => !e);
  };

  const updateStepStatus = async (idx: number, status: RoadmapStepStatus) => {
    if (busy) return;
    const nextSteps = steps.map((s, i) => (i === idx ? { ...s, status } : s));
    setBusy(true);
    try {
      const res = await api.setRoadmap(pid, session.id, { goal, steps: nextSteps });
      setSessionRoadmap(session.id, res.roadmap);
      setSelected(null);
    } catch (e: any) {
      toast(e?.message || "Failed to update roadmap", "error");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div ref={barRef} className="roadmap-bar" aria-label="Session roadmap">
      <div className="rm-head">
        <Route size={13} className="rm-ico" />
        <span className="rm-goal ellipsis" data-tip={goal || "Session roadmap"}>
          {goal || "Roadmap"}
        </span>
        {inferring && <span className="rm-count">Updating…</span>}
        {steps.length > 0 &&
          (isFoldable ? (
            <button
              type="button"
              className={clsx("rm-count", "is-toggle", allDone && "done", showExpanded && "open")}
              aria-expanded={showExpanded}
              aria-label={showExpanded ? "Collapse roadmap" : `Expand all ${steps.length} steps`}
              data-tip={showExpanded ? "Collapse to active window" : `Show all ${steps.length} steps`}
              onClick={toggleExpanded}
            >
              <span>
                {doneCount}/{steps.length}
              </span>
              {showExpanded ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
            </button>
          ) : (
            <span className={clsx("rm-count", allDone && "done")}>
              {doneCount}/{steps.length}
            </span>
          ))}
        <button
          className="icon-btn sm rm-edit"
          onClick={onEdit}
          aria-label="Edit roadmap"
          data-tip="Edit roadmap"
        >
          <Pencil size={13} />
        </button>
      </div>

      {steps.length > 0 && (
        <div className={clsx("rm-track", showExpanded && "is-expanded")} role="group" aria-label="Roadmap steps">
          {!showExpanded && win.leftHidden > 0 && (
            <button
              type="button"
              className={clsx("rm-fold-btn", win.leftAllDone && "done")}
              aria-label={`Show ${win.leftHidden} earlier step${win.leftHidden === 1 ? "" : "s"}`}
              data-tip={`${win.leftHidden} earlier step${win.leftHidden === 1 ? "" : "s"} — click to expand all ${steps.length}`}
              onClick={toggleExpanded}
            >
              <span className="rm-rail" aria-hidden="true">
                <span className="rm-line none" />
                <span className={clsx("rm-fold-chip", win.leftAllDone && "done")}>
                  {win.leftAllDone ? `✓${win.leftHidden}` : `+${win.leftHidden}`}
                </span>
                <span className={clsx("rm-line", steps[win.start - 1]?.status === "done" && "done")} />
              </span>
              <span className="rm-label">{win.leftAllDone ? "done" : "earlier"}</span>
            </button>
          )}

          {visibleSteps.map((step, offset) => {
            const i = win.start + offset;
            const prev = i > 0 ? steps[i - 1] : null;
            const leftLine =
              i === 0
                ? "none"
                : prev?.status === "done"
                  ? step.status === "in_progress"
                    ? "done-to-prog"
                    : "done"
                  : "";
            const rightLine =
              i === steps.length - 1
                ? "none"
                : step.status === "done"
                  ? "done"
                  : "";
            const stLabel = ROADMAP_STATUS_META[step.status]?.label ?? step.status;
            const tip = step.note ? `${step.label} · ${stLabel} — ${step.note}` : `${step.label} · ${stLabel}`;
            const stepKey = step.id || String(i);
            const isSel = selected?.index === i && selected.id === stepKey;

            return (
              <button
                key={stepKey}
                type="button"
                className={clsx("rm-step", `st-${step.status}`, isSel && "selected")}
                aria-label={`${step.label} (${stLabel})`}
                aria-haspopup="dialog"
                aria-expanded={isSel}
                data-tip={tip}
                onClick={(e) => {
                  const btn = e.currentTarget;
                  setSelected((cur) => (cur?.index === i && cur.id === stepKey ? null : { id: stepKey, index: i, el: btn }));
                }}
              >
                <span className="rm-rail" aria-hidden="true">
                  <span className={clsx("rm-line", leftLine)} />
                  <span className={clsx("rm-node", `st-${step.status}`)}>
                    {step.status === "done" && <Check size={8} strokeWidth={3.2} />}
                    {step.status === "blocked" && <span className="rm-bang">!</span>}
                  </span>
                  <span className={clsx("rm-line", rightLine)} />
                </span>
                <span className="rm-label">{step.label}</span>
              </button>
            );
          })}

          {!showExpanded && win.rightHidden > 0 && (
            <button
              type="button"
              className="rm-fold-btn"
              aria-label={`Show ${win.rightHidden} more step${win.rightHidden === 1 ? "" : "s"}`}
              data-tip={`${win.rightHidden} more step${win.rightHidden === 1 ? "" : "s"} — click to expand all ${steps.length}`}
              onClick={toggleExpanded}
            >
              <span className="rm-rail" aria-hidden="true">
                <span className={clsx("rm-line", steps[win.end - 1]?.status === "done" && "done")} />
                <span className="rm-fold-chip">+{win.rightHidden}</span>
                <span className="rm-line none" />
              </span>
              <span className="rm-label">more</span>
            </button>
          )}
        </div>
      )}

      {selected && activeStep && (
        <StepPopover
          anchor={selected.el}
          step={activeStep}
          index={selected.index}
          total={steps.length}
          busy={busy}
          onSelectStatus={(st) => void updateStepStatus(selected.index, st)}
          onEdit={onEdit}
          onClose={closePopover}
        />
      )}
    </div>
  );
}

/** Tiny read-only node-and-line summary shown in Rail hover tips and Agents flyout. */
export function RoadmapMini({ roadmap }: { roadmap: SessionRoadmap | null | undefined }) {
  if (!roadmap) return null;
  const steps = roadmap.steps ?? [];
  const goal = roadmap.goal ?? "";
  if (!goal && steps.length === 0) return null;
  const done = steps.filter((s) => s.status === "done").length;
  const active = steps.find((s) => s.status === "in_progress") ?? steps.find((s) => s.status === "blocked");
  const summary = active ? active.label : goal;
  const miniWin = steps.length > 8 ? computeRoadmapWindow(steps, 7) : { start: 0, end: steps.length, leftHidden: 0, rightHidden: 0, leftAllDone: false };
  const shown = steps.slice(miniWin.start, miniWin.end);

  return (
    <div className="rm-mini">
      {shown.length > 0 && (
        <span className="rm-mini-dots" aria-hidden="true">
          {miniWin.leftHidden > 0 && <span className="rm-mini-ellipsis">…</span>}
          {shown.map((s, offset) => {
            const i = miniWin.start + offset;
            return (
              <span key={s.id || i} className="rm-mini-seg">
                {offset > 0 && <span className={clsx("rm-mini-line", steps[i - 1]?.status === "done" && "done")} />}
                <span className={clsx("rm-mini-dot", `st-${s.status}`)} />
              </span>
            );
          })}
          {miniWin.rightHidden > 0 && <span className="rm-mini-ellipsis">…</span>}
        </span>
      )}
      {steps.length > 0 && (
        <span className="rm-mini-cnt">
          {done}/{steps.length}
        </span>
      )}
      {summary && <span className="rm-mini-txt ellipsis">{summary}</span>}
    </div>
  );
}

interface DraftStep {
  id?: string;
  label: string;
  status: RoadmapStepStatus;
  note: string;
}

/** Modal editor for creating, editing, or clearing a session's Roadmap. */
export function RoadmapModal({
  pid,
  sid,
  roadmap,
  onClose,
}: {
  pid: string;
  sid: string;
  roadmap: SessionRoadmap | null | undefined;
  onClose: () => void;
}) {
  const setSessionRoadmap = useApp((s) => s.setSessionRoadmap);
  const setRoadmapInferring = useApp((s) => s.setRoadmapInferring);
  const inferring = useApp((s) => Boolean(s.roadmapInferring[sid]));
  const toast = useApp((s) => s.toast);
  const fullscreen = useFullscreenElement();
  const [goal, setGoal] = useState(() => roadmap?.goal ?? "");
  const [steps, setSteps] = useState<DraftStep[]>(() => {
    if (roadmap?.steps?.length) {
      return roadmap.steps.map((s) => ({ id: s.id, label: s.label, status: s.status, note: s.note ?? "" }));
    }
    return [
      { label: "", status: "in_progress", note: "" },
      { label: "", status: "todo", note: "" },
      { label: "", status: "todo", note: "" },
    ];
  });
  const [saving, setSaving] = useState(false);

  const updateStep = (idx: number, patch: Partial<DraftStep>) => {
    setSteps((xs) => xs.map((s, i) => (i === idx ? { ...s, ...patch } : s)));
  };

  const addStep = () => {
    if (steps.length >= MAX_STEPS) return;
    setSteps((xs) => [...xs, { label: "", status: "todo", note: "" }]);
  };

  const removeStep = (idx: number) => {
    setSteps((xs) => xs.filter((_, i) => i !== idx));
  };

  const save = async () => {
    const cleanGoal = goal.trim();
    const cleanSteps = steps
      .map((s) => ({
        ...(s.id ? { id: s.id } : {}),
        label: s.label.trim(),
        status: s.status,
        ...(s.note.trim() ? { note: s.note.trim() } : {}),
      }))
      .filter((s) => s.label.length > 0);
    if (!cleanGoal && cleanSteps.length === 0) {
      toast("Enter a goal or at least one step", "error");
      return;
    }
    setSaving(true);
    try {
      const res = await api.setRoadmap(pid, sid, { goal: cleanGoal, steps: cleanSteps });
      setSessionRoadmap(sid, res.roadmap);
      onClose();
    } catch (e: any) {
      toast(e?.message || "Failed to save roadmap", "error");
    } finally {
      setSaving(false);
    }
  };

  const clear = async () => {
    setSaving(true);
    try {
      await api.clearRoadmap(pid, sid);
      autoTriedSessions.add(`${pid}:${sid}`);
      setSessionRoadmap(sid, null);
      onClose();
    } catch (e: any) {
      toast(e?.message || "Failed to clear roadmap", "error");
    } finally {
      setSaving(false);
    }
  };

  const regenerate = async () => {
    if (saving || inferring) return;
    setSaving(true);
    const startedAt = Date.now();
    try {
      setRoadmapInferring(sid, true);
      const res = await api.inferRoadmap(pid, sid, { auto: false, force: true });
      const cur = useApp.getState();
      if (cur.project?.id !== pid) return;
      if (res.roadmap) {
        setSessionRoadmap(sid, res.roadmap);
        if (cur.sessionId === sid) onClose();
      } else if (!res.inferring) {
        setRoadmapInferring(sid, false);
        toast(
          res.skipped === "busy"
            ? "Roadmap updater is busy — please try again in a moment."
            : "Cannot auto-rewrite roadmap for this session right now.",
          "info",
        );
      } else {
        setRoadmapInferring(sid, true, startedAt);
        if (cur.sessionId === sid) onClose();
      }
    } catch (e: any) {
      if (useApp.getState().project?.id === pid) {
        setRoadmapInferring(sid, false);
      }
      toast(e?.message || "Failed to regenerate roadmap", "error");
    } finally {
      setSaving(false);
    }
  };

  return createPortal(
    <Modal
      title="Session Roadmap"
      onClose={onClose}
      footer={
        <>
          {roadmap && (
            <button className="btn btn-ghost btn-danger" disabled={saving} onClick={() => void clear()}>
              Clear
            </button>
          )}
          <button
            className="btn btn-ghost"
            disabled={saving || inferring}
            data-tip="Re-summarize this session in plain language from chat history"
            onClick={() => void regenerate()}
          >
            <Sparkles size={13} />
            {inferring ? "Updating…" : roadmap ? "Auto-rewrite" : "Auto-generate"}
          </button>
          <span className="grow" />
          <button className="btn btn-ghost" disabled={saving} onClick={onClose}>
            Cancel
          </button>
          <button className="btn btn-primary" disabled={saving} onClick={() => void save()}>
            Save
          </button>
        </>
      }
    >
      <div className="field">
        <label htmlFor="rm-goal-input">Goal</label>
        <input
          id="rm-goal-input"
          className="input"
          autoFocus
          maxLength={120}
          placeholder="What is this session trying to accomplish?"
          value={goal}
          onChange={(e) => setGoal(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.nativeEvent.isComposing) {
              e.preventDefault();
              void save();
            }
          }}
        />
      </div>

      <div className="field" style={{ marginBottom: 8 }}>
        <div className="row" style={{ justifyContent: "space-between" }}>
          <label>Steps ({steps.length})</label>
          <span className="rm-legend">
            <span className="rm-leg-item"><span className="rm-pop-dot st-done" />Done</span>
            <span className="rm-leg-item"><span className="rm-pop-dot st-in_progress" />Active</span>
            <span className="rm-leg-item"><span className="rm-pop-dot st-todo" />Todo</span>
            <span className="rm-leg-item"><span className="rm-pop-dot st-blocked" />Blocked</span>
          </span>
        </div>

        <div className="rm-edit-list">
          {steps.map((s, i) => (
            <div key={i} className="rm-edit-row">
              <button
                type="button"
                className={clsx("rm-status-cycle", `st-${s.status}`)}
                aria-label={`Step ${i + 1} status: ${ROADMAP_STATUS_META[s.status].label} (tap to cycle)`}
                data-tip={`${ROADMAP_STATUS_META[s.status].label} — tap to switch`}
                onClick={() => updateStep(i, { status: nextStatus(s.status) })}
              >
                <span className={clsx("rm-node", `st-${s.status}`)}>
                  {s.status === "done" && <Check size={8} strokeWidth={3.2} />}
                  {s.status === "blocked" && <span className="rm-bang">!</span>}
                </span>
              </button>
              <div className="rm-edit-fields">
                <input
                  className="input rm-step-input"
                  maxLength={48}
                  placeholder={`Step ${i + 1} label`}
                  value={s.label}
                  onChange={(e) => updateStep(i, { label: e.target.value })}
                />
                <input
                  className="input rm-note-input"
                  maxLength={160}
                  placeholder="Optional note (shown on tap/hover)"
                  value={s.note}
                  onChange={(e) => updateStep(i, { note: e.target.value })}
                />
              </div>
              <button
                type="button"
                className="icon-btn sm"
                aria-label={`Remove step ${i + 1}`}
                data-tip="Remove step"
                onClick={() => removeStep(i)}
              >
                <X size={14} />
              </button>
            </div>
          ))}
        </div>

        <div className="row" style={{ marginTop: 6 }}>
          <button type="button" className="btn btn-sm" disabled={steps.length >= MAX_STEPS} onClick={addStep}>
            <Plus size={13} />
            Add step
          </button>
        </div>
        <div className="hint" style={{ marginTop: 4 }}>
          Start with any number of steps and add more anytime as the task grows — or tell the agent in chat.
        </div>
      </div>
    </Modal>,
    fullscreen ?? document.body,
  );
}
