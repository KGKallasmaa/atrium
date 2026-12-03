// The conversation's media, shown where it is (as Feishu does): a picture as a thumbnail of one size, a tap
// enlarging it over the page, and a video as a block that plays in place. Nothing here sends the human to Files.
import { useState } from "react";
import { clsx } from "../util";
import { ImageViewer } from "./ImageViewer";

/** A picture at one fixed size; a tap (or Enter) enlarges it over the page, in place. `sm`: small, in a tool's row
 *  (where its click must not also open the row). */
export function ChatThumb({ src, alt, sm }: { src: string; alt: string; sm?: boolean }) {
  const [open, setOpen] = useState(false);
  const name = alt || "image";
  return (
    <>
      {open && <ImageViewer src={src} alt={name} onClose={() => setOpen(false)} />}
      <button
        className={clsx("chat-thumb", sm && "sm")}
        onClick={(e) => {
          e.stopPropagation();
          setOpen(true);
        }}
        aria-label={`View ${name}`}
        data-tip={name}
      >
        <img src={src} alt={name} loading="lazy" />
      </button>
    </>
  );
}

/** A video as a block of its own: played here, in the chat. */
export function ChatVideo({ src, name }: { src: string; name: string }) {
  return <video className="chat-video" src={src} controls playsInline preload="metadata" aria-label={name} />;
}
