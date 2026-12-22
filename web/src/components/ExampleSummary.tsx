import { useLayoutEffect, useRef, useState } from "react";
import { useExampleSummary } from "../relatedSearches";

/**
 * What the open example's pages say, above its results: two lines until "More" is pressed.
 * Left out of share images, where the map needs the room.
 */
export function ExampleSummary() {
  const summary = useExampleSummary();
  return summary && !("__USNM_SHARE_CAPTURE__" in window) ? <Text key={summary} text={summary} /> : null;
}

function Text({ text }: { text: string }) {
  const paragraph = useRef<HTMLParagraphElement>(null);
  const [open, setOpen] = useState(false);
  const [cut, setCut] = useState(false);
  useLayoutEffect(() => {
    if (open) return;
    const measure = () => {
      const p = paragraph.current;
      if (p) setCut(p.scrollHeight > p.clientHeight + 1);
    };
    measure();
    window.addEventListener("resize", measure);
    return () => window.removeEventListener("resize", measure);
  }, [open]);
  return (
    <div className="example-summary">
      <p ref={paragraph} id="example-summary-text" className={open ? undefined : "example-summary__cut"}>
        {text}
      </p>
      {(cut || open) && (
        <button
          type="button"
          className="link-button"
          aria-expanded={open}
          aria-controls="example-summary-text"
          onClick={() => setOpen(!open)}
        >
          {open ? "Less" : "More"}
        </button>
      )}
    </div>
  );
}
