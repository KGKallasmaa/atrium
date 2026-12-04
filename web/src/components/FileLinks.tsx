// The files an agent names in what it writes, as links: a tap opens one in the Files panel, shown as itself when it
// renders (Markdown, a page, a picture…), at the line when one is given (`api.ts:42`, `api.ts#L42`). A path in
// backticks, a Markdown link's or one in the prose itself; only those the server finds a file for are linked
// (fs.resolve_paths: relative to the agent's directory, or the end of one file's path in its checkout; a file outside
// the project, such as a report in /tmp, opens read-only).
import type { ReactNode } from "react";
import { createContext, useContext, useEffect, useMemo, useRef } from "react";
import type { Components } from "react-markdown";
import { create } from "zustand";
import { api } from "../api";
import { useApp } from "../store";
import { basename, clsx, previewKind } from "../util";
import { socket } from "../ws";
import { ChatThumb, ChatVideo } from "./ChatMedia";

/** The conversation's project and agent directory, which its paths are taken from; none: nothing is linked. */
const Scope = createContext<{ pid: string; cwd: string } | null>(null);

/** Round an agent's conversation: the files it names in Markdown (components/ui) become links. When its turn ends
 *  (`running` goes), its paths are asked again: it may have named a file before writing it, where the watcher doesn't
 *  look (build/, dist/…). */
export function FileLinks({ cwd, running, children }: { cwd: string; running?: boolean; children: ReactNode }) {
  const pid = useApp((s) => s.project?.id);
  const scope = useMemo(() => (pid ? { pid, cwd } : null), [pid, cwd]);
  const was = useRef(running);
  useEffect(() => {
    if (was.current && !running && pid) recheck(`${pid}\n${cwd}\n`);
    was.current = running;
  }, [running, pid, cwd]);
  return <Scope.Provider value={scope}>{children}</Scope.Provider>;
}

export const useFileLinks = () => useContext(Scope) !== null;

// ---------------------------------------------------------------------------- what reads as a path
/** where in the file: `:12`, `:12:5`, `:12-20`, `#L12`, `#L12C5`, `#L12-L20` */
const AT = /(?::(\d+)(?::(\d+))?(?:-\d+)?|#L(\d+)(?:C(\d+))?(?:-L?\d+(?:C\d+)?)?)$/;
const NAMES = new Set(["Makefile", "Dockerfile", "LICENSE", "README", "Procfile", "Gemfile", "Rakefile", "Justfile", "Vagrantfile", "CODEOWNERS"]);

function parseRef(spec: string): { path: string; line?: number; column?: number } {
  const m = AT.exec(spec);
  if (!m || m.index === 0) return { path: spec };
  return { path: spec.slice(0, m.index), line: Number(m[1] ?? m[3]) || undefined, column: Number(m[2] ?? m[4]) || undefined };
}

/** Could it name a file: a path with a name at its end, a name with an extension, or one of the usual ones without. */
function fileLike(path: string): boolean {
  if (path.length < 2 || path.length > 300 || !/[A-Za-z]/.test(path) || path.includes("://")) return false;
  const name = basename(path);
  return path.includes("/") ? !path.endsWith("/") : /\.[A-Za-z][\w-]*$/.test(name) || NAMES.has(name);
}

/** What is in backticks, if all of it is a path (a command with one in it is not) */
function codeRef(code: string): string | null {
  const s = code.trim();
  if (!s || s.length > 300 || /[\n\t`]/.test(s)) return null;
  const { path } = parseRef(s);
  return fileLike(path) && (!/\s/.test(path) || path.includes("/")) ? s : null;
}

/** A Markdown link's target, if it is a file rather than a page: no scheme (but file:; `api.ts:42` is a line, not
 *  one), and not a heading's #id */
function linkRef(href: string): string | null {
  const file = href.startsWith("file://");
  if (!file && /^([a-z][a-z\d+.-]*:(?!\d+(:\d+)?$)|\/\/|#|\?)/i.test(href)) return null;
  let s = (file ? href.slice(7) : href).replace(/\?[^#]*/, "").replace(/#(?!L\d).*$/, "");
  try {
    s = decodeURIComponent(s);
  } catch {
    /* as written */
  }
  return !/[\n\0]/.test(s) && fileLike(parseRef(s).path) ? s : null;
}

// a run of what paths are written with (ASCII: the words round one, in Chinese too, are not part of it), then where
const RUN = /[\w.~@+%/-]+/g;
const RUN_AT = /:\d+(?::\d+)?(?:-\d+)?|#L\d+(?:C\d+)?(?:-L\d+)?/y;

/** The paths in a run of prose, as [start, end) */
function bareRefs(text: string): [number, number][] {
  const out: [number, number][] = [];
  RUN.lastIndex = 0;
  for (let m; (m = RUN.exec(text)); ) {
    RUN_AT.lastIndex = m.index + m[0].length;
    const at = RUN_AT.exec(text);
    // on from past all of it, never back: what is cut off below (a full stop, a dash) starts no path, and a search
    // that went back to it would find it again, for ever
    RUN.lastIndex = m.index + m[0].length + (at ? at[0].length : 0);
    const path = at ? m[0] : m[0].replace(/[.-]+$/, ""); // "see foo.ts." links foo.ts
    if (path && fileLike(path)) out.push([m.index, m.index + path.length + (at ? at[0].length : 0)]);
  }
  return out;
}

// ---------------------------------------------------------------------------- Markdown
type MdNode = { type: string; value?: string; url?: string; children?: MdNode[]; data?: { hName?: string; hProperties?: Record<string, unknown> } };
const OPAQUE = new Set(["link", "linkReference", "code", "html", "definition", "image", "imageReference"]);

const mark = (node: MdNode, spec: string, solo = false) =>
  void (node.data = { ...node.data, hProperties: { ...node.data?.hProperties, dataPath: spec, ...(solo ? { dataSolo: "1" } : {}) } });

function splitText(node: MdNode, solo = false): MdNode[] {
  const text = node.value ?? "";
  const refs = bareRefs(text);
  // alone: the whole of what is written here is this one path (some blank space around it), nothing else
  const alone = solo && refs.length === 1 && !text.slice(0, refs[0][0]).trim() && !text.slice(refs[0][1]).trim();
  const out: MdNode[] = [];
  let at = 0;
  for (const [start, end] of refs) {
    if (start > at) out.push({ type: "text", value: text.slice(at, start) });
    out.push({ type: "text", value: text.slice(start, end), data: { hName: "a", hProperties: { dataPath: text.slice(start, end), ...(alone ? { dataSolo: "1" } : {}) } } });
    at = end;
  }
  if (!out.length) return [node];
  if (at < text.length) out.push({ type: "text", value: text.slice(at) });
  return out;
}

/** Whether a paragraph holds this alone (some blank space around it): an agent writing a path on a line of its own
 *  means the file itself, not a mention of it. */
function onlyChild(node: MdNode, child: MdNode): boolean {
  const kids = (node.children ?? []).filter((c) => !(c.type === "text" && !(c.value ?? "").trim()));
  return kids.length === 1 && kids[0] === child;
}

function walk(node: MdNode, solo = false) {
  if (node.type === "inlineCode") {
    const spec = codeRef(node.value ?? "");
    if (spec) mark(node, spec, solo);
  } else if (node.type === "link") {
    const spec = linkRef(node.url ?? "");
    if (spec) mark(node, spec, solo);
  } else if (node.children && !OPAQUE.has(node.type)) {
    node.children = node.children.flatMap((c) => {
      const soloChild = node.type === "paragraph" && onlyChild(node, c);
      return c.type === "text" ? splitText(c, soloChild) : (walk(c, soloChild), [c]);
    });
  }
}

/** remark: puts a data-path on what may be a file (its <a> or <code>), for FILE_COMPONENTS to link it */
export const remarkFileRefs = () => (tree: MdNode) => walk(tree);

type Marked = { "data-path"?: string; "data-solo"?: string; children?: ReactNode };

export const FILE_COMPONENTS: Components = {
  a: ({ node: _n, ...props }) => {
    const { "data-path": spec, "data-solo": solo, ...rest } = props as typeof props & Marked;
    const plain = rest.href ? <a {...rest} target="_blank" rel="noreferrer" /> : <>{rest.children}</>; // a path in the prose has none
    if (!spec) return plain;
    return solo ? (
      <StandaloneMedia spec={spec} plain={plain}>
        {rest.children}
      </StandaloneMedia>
    ) : (
      <FileLink spec={spec} plain={plain}>
        {rest.children}
      </FileLink>
    );
  },
  code: ({ node: _n, ...props }) => {
    const { "data-path": spec, "data-solo": solo, ...rest } = props as typeof props & Marked;
    const code = <code {...rest} />;
    if (!spec) return code;
    return solo ? (
      <StandaloneMedia spec={spec} plain={code} code>
        {code}
      </StandaloneMedia>
    ) : (
      <FileLink spec={spec} plain={code} code>
        {code}
      </FileLink>
    );
  },
  img: ({ node: _n, src, alt, ...rest }) => <MarkdownImg src={src} alt={alt ?? ""} rest={rest} />,
};

/** A URL's text as it was before percent-encoding (as written, if it doesn't decode). */
function decoded(s: string): string {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
}

/** What a path's file is shown as, once found: a picture or a video as such, the rest as the Markdown had it. */
const foundKind = (hit: Found | null | undefined): "image" | "video" | null => {
  if (!hit) return null;
  const kind = previewKind(hit.path);
  return kind === "image" || kind === "video" ? kind : null;
};

/** An image the Markdown of a conversation holds. A path (or the URL of a file beside the text) is found as a file
 *  and shown as a thumbnail, a tap enlarging it; a page's image (https:, data:) is shown as it is. */
function MarkdownImg({ src, alt, rest }: { src?: string; alt: string; rest: Record<string, unknown> }) {
  const scope = useContext(Scope);
  // the Markdown renderer percent-encodes a source (`截图 1.png` -> `%E6%88%AA…%201.png`): the path as it is written
  // decodes back, or there would be no file to find for a name not entirely of ASCII without a space
  const path = src && !/^([a-z][a-z\d+.-]*:|\/\/)/i.test(src) ? decoded(src) : undefined;
  const ref = path ? parseRef(path) : null;
  const hit = useFileHit(ref?.path);
  const kind = foundKind(hit);
  if (hit && scope && kind) {
    const file = api.rawFileUrl(scope.pid, hit.path, hit.root);
    const name = alt || basename(hit.path);
    return kind === "video" ? <ChatVideo key={file} src={file} name={name} /> : <ChatThumb key={file} src={file} alt={name} />;
  }
  // a path in the conversation, before the server has said what it is: nothing yet, or a big guess would flash full
  // size and shrink into a thumbnail a moment later. (A page's image, or a file that is no picture, is shown as written.)
  if (ref && scope && hit === undefined) return null;
  return <img src={src} alt={alt} loading="lazy" {...rest} />;
}

// ---------------------------------------------------------------------------- which are files
type Found = { root: string; path: string } | null; // root "": outside the project, path absolute
/** what the server said, by `pid \n cwd \n path` (a key missing: not answered yet); an answer stays shown while it
 *  is asked again, so a link doesn't blink each time its file is saved */
const useFound = create<{ found: Record<string, Found> }>(() => ({ found: {} }));
const STALE = 10_000; // ms an answer is trusted for a link that mounts: the watcher can't vouch for build/, dist/…
const answered = new Map<string, number>(); // key -> when its answer came; none: asked again when next shown
const shown = new Map<string, number>(); // key -> how many links on the page have it
const asked = new Set<string>(); // keys on their way to the server
const again = new Set<string>(); // ... asked again since: the answer on its way may be from before what changed
const fresh = new Set<string>(); // keys whose file may have come where the watcher doesn't look: past the server's file list
let queue: string[] = [];
let timer = 0;

const split = (key: string) => {
  const a = key.indexOf("\n");
  const b = key.indexOf("\n", a + 1);
  return { pid: key.slice(0, a), cwd: key.slice(a + 1, b), path: key.slice(b + 1) };
};
const same = (a: Found | undefined, b: Found) => a === b || (!!a && !!b && a.root === b.root && a.path === b.path);

function request(key: string) {
  asked.add(key);
  queue.push(key);
  timer ||= window.setTimeout(flush, 30); // the paths of every message on the page, in a request or a few
}

/** Something happened that may change its answer: asked again now if a link shows it, else when one next does. */
function renew(key: string) {
  fresh.add(key);
  if (asked.has(key)) again.add(key);
  else if (shown.has(key)) request(key);
  else answered.delete(key);
}

function flush() {
  timer = 0;
  const groups = new Map<string, string[]>();
  for (const key of queue) {
    const { pid, cwd } = split(key);
    const group = groups.get(`${pid}\n${cwd}`);
    if (group) group.push(key);
    else groups.set(`${pid}\n${cwd}`, [key]);
  }
  queue = [];
  for (const keys of groups.values())
    for (let i = 0; i < keys.length; i += 200) {
      const batch = keys.slice(i, i + 200);
      const { pid, cwd } = split(batch[0]);
      const paths = batch.map((k) => split(k).path);
      const past = batch.filter((k) => fresh.delete(k)).length > 0;
      // no answer (a server from before this, or one going away): what was known stays, the rest unlinked for now
      const settle = (files: Record<string, Found> | null) => {
        useFound.setState((s) => {
          const found = { ...s.found };
          batch.forEach((k, j) => {
            const answer = files ? (files[paths[j]] ?? null) : (s.found[k] ?? null);
            if (!same(s.found[k], answer)) found[k] = answer; // the same one kept: its links needn't render again
          });
          return { found };
        });
        const now = Date.now();
        for (const k of batch) {
          asked.delete(k);
          answered.set(k, now);
          if (again.delete(k)) renew(k);
        }
      };
      api.resolvePaths(pid, cwd, paths, past).then((r) => settle(r.files), () => settle(null));
    }
}

/** Files changed (the watcher; the server's file lists already know): a path that wasn't a file may be one now, and
 *  one that was may be gone. */
function changed(paths: string[]) {
  const abs = new Set(paths);
  const names = new Set(paths.map(basename));
  for (const [key, hit] of Object.entries(useFound.getState().found)) {
    if (hit) {
      if (abs.has(hit.root ? `${hit.root}/${hit.path}` : hit.path)) renew(key);
      continue;
    }
    const path = split(key).path.replace(/^(\.\/)+/, "");
    if (names.has(basename(path)) && paths.some((p) => (path.startsWith("/") ? p === path : p.endsWith(`/${path}`)))) renew(key);
  }
}
useApp.subscribe((s, prev) => void (s.fsVersion !== prev.fsVersion && changed(s.fsPaths)));
// what changed while the socket was down went unheard, and a restarted server may know more: all of it asked again
socket.onReconnect(() => Object.keys(useFound.getState().found).forEach(renew));

/** The paths shown for a conversation (`pid \n cwd \n`), asked again. */
function recheck(prefix: string) {
  for (const key of shown.keys()) if (key.startsWith(prefix)) renew(key);
}

let pressed = [0, 0]; // where the last press on a file link began: a click that has moved since is a drag, selecting the path

/** The file a path names in this conversation, once the server has found it (null until then, and if there is none);
 *  asked for here, once, and kept current as files change. */
function useFileHit(path: string | undefined): Found | undefined {
  const scope = useContext(Scope);
  const key = scope && path ? `${scope.pid}\n${scope.cwd}\n${path}` : "";
  const hit = useFound((s) => (key ? s.found[key] : null));
  useEffect(() => {
    if (!key) return;
    shown.set(key, (shown.get(key) ?? 0) + 1);
    // not answered yet, or long ago: a new message naming a file again is when one written since, where the watcher
    // doesn't look, is found (and the older links to it with it)
    const known = key in useFound.getState().found;
    if (!asked.has(key) && (!known || Date.now() - (answered.get(key) ?? 0) > STALE)) {
      if (known) fresh.add(key);
      request(key);
    }
    return () => {
      const n = (shown.get(key) ?? 1) - 1;
      if (n > 0) shown.set(key, n);
      else shown.delete(key);
    };
  }, [key]);
  return hit;
}

/** A path in a reply: a link once the server has found its file, as written until then (and if there is none). On a line
 *  of its own, a picture or a video is shown as that, as a file named in the chat's Markdown is. */
function FileLink({ spec, plain, code, children }: { spec: string; plain: ReactNode; code?: boolean; children: ReactNode }) {
  const ref = parseRef(spec);
  const hit = useFileHit(ref.path);
  if (!hit) return <>{plain}</>;
  const open = () => useApp.getState().openFile(hit.path, hit.root, ref.line ? { line: ref.line, column: ref.column } : undefined);
  // no tabIndex: Chrome starts no text selection in a focusable element, and paths are copied out of replies
  return (
    <a
      className={clsx("file-link", code && "code")}
      role="link"
      onMouseDown={(e) => (pressed = [e.clientX, e.clientY])}
      onClick={(e) => (e.preventDefault(), (e.detail === 0 || Math.hypot(e.clientX - pressed[0], e.clientY - pressed[1]) < 5) && open())}
    >
      {children}
    </a>
  );
}

/** A path on a line of its own, for a picture or a video: shown as itself, a tap on a picture enlarging it. Anything
 *  else, or a path in the middle of a sentence, stays what FileLink makes of it. */
function StandaloneMedia({ spec, plain, code, children }: { spec: string; plain: ReactNode; code?: boolean; children: ReactNode }) {
  const scope = useContext(Scope);
  const ref = parseRef(spec);
  const hit = useFileHit(ref.path);
  const kind = ref.line || ref.column ? null : foundKind(hit);
  // anything that isn't a picture or a video is the same link it was: a path in backticks keeps its code styling
  if (!hit || !kind || !scope) {
    return (
      <FileLink spec={spec} plain={plain} code={code}>
        {children}
      </FileLink>
    );
  }
  const url = api.rawFileUrl(scope.pid, hit.path, hit.root);
  const name = basename(hit.path);
  return kind === "video" ? <ChatVideo key={url} src={url} name={name} /> : <ChatThumb key={url} src={url} alt={name} />;
}

/** A media path in a tool call's input (what it read, viewed or made), as a small picture in its row; null: not one. */
export function ToolMedia({ path, cwd }: { path?: string | null; cwd: string }) {
  const scope = useContext(Scope);
  const kind = path ? previewKind(path) : null;
  // the server takes a path relative to the agent's directory or an absolute one; both as they are
  const rel = path && scope && kind === "image" && !/^([a-z][a-z\d+.-]*:|\/\/)/i.test(path)
    ? (path.startsWith(cwd + "/") ? path.slice(cwd.length + 1) : path)
    : null;
  const hit = useFileHit(rel ?? undefined);
  if (!hit || !scope) return null;
  return <ChatThumb src={api.rawFileUrl(scope.pid, hit.path, hit.root)} alt={basename(hit.path)} sm />;
}
