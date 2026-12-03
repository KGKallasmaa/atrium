// An image over the whole page. Its own module: the chat's thumbnails and the Markdown renderer both open it, and
// neither may depend on ui.tsx (which renders Markdown).
import { useEffect } from "react";
import { createPortal } from "react-dom";
import { X } from "lucide-react";

/** An image over the whole page, fit to the window; ✕, Escape or a tap beside the image closes it. Opening it in a
 *  new tab instead would strand the Home Screen app, which has no back button. In a portal: the panes are size
 *  containers, which would hold a fixed box inside them. */
export function ImageViewer({ src, alt, onClose }: { src: string; alt: string; onClose: () => void }) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  return createPortal(
    <div
      className="image-viewer"
      role="dialog"
      aria-label={alt}
      // a portal's events still bubble up the React tree: without this, closing one opened from a tool's row would
      // open or close that row too
      onMouseDown={(e) => e.stopPropagation()}
      onClick={(e) => {
        e.stopPropagation();
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <img src={src} alt={alt} />
      <button className="image-viewer-x" onClick={onClose} aria-label="Close" data-tip="Close (Esc)" autoFocus>
        <X size={20} />
      </button>
    </div>,
    document.body,
  );
}
