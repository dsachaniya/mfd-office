"use client";

import clsx from "clsx";
import { useCallback, useRef, useState } from "react";
import { Button, Modal } from "./ui";

export type ConfirmOptions = {
  /** The question, short: "Delete Asha Mehta?" */
  title: string;
  /** What happens if they go ahead, in a sentence or two. */
  message?: React.ReactNode;
  /** The button that goes ahead: "Delete", "Switch off". Defaults to "Continue". */
  confirmLabel?: string;
  /** The button that backs out. Defaults to "Cancel". */
  cancelLabel?: string;
  /** Red confirm button, for anything that removes or switches off. */
  danger?: boolean;
};

type Props = ConfirmOptions & {
  open: boolean;
  /** Called on the confirm button. Close the dialog yourself (or leave it open while `busy`). */
  onConfirm: () => void;
  /** Called on Cancel, the close button, Escape, a tap outside or a drag down on a phone. */
  onClose: () => void;
  /** Disables both buttons while the action runs. */
  busy?: boolean;
};

/**
 * A yes/no question in place of `window.confirm`: a centred dialog on a computer, a bottom sheet with
 * full-width buttons on a phone (the shared `Modal`). The safe choice, Cancel, takes the focus.
 */
export function ConfirmModal({ open, title, message, confirmLabel = "Continue", cancelLabel = "Cancel", danger, busy, onConfirm, onClose }: Props) {
  return (
    <Modal title={title} open={open} onClose={busy ? () => {} : onClose}>
      {message && <div className="text-sm leading-relaxed text-muted">{message}</div>}
      <div className={clsx("flex flex-col-reverse gap-2 lg:flex-row lg:justify-end", message && "mt-5")}>
        <Button autoFocus onClick={onClose} disabled={busy} className="w-full lg:w-auto">
          {cancelLabel}
        </Button>
        <Button variant={danger ? "danger" : "primary"} onClick={onConfirm} disabled={busy} className="w-full lg:w-auto" data-confirm>
          {busy ? "Working…" : confirmLabel}
        </Button>
      </div>
    </Modal>
  );
}

/**
 * `window.confirm` as a promise, drawn with ConfirmModal. Render `dialog` once in the component:
 *
 *   const { confirm, dialog } = useConfirm();
 *   onClick={async () => (await confirm({ title: "Delete this goal?", confirmLabel: "Delete", danger: true })) && remove.mutate()}
 *   …
 *   {dialog}
 */
export function useConfirm() {
  const [ask, setAsk] = useState<ConfirmOptions | null>(null);
  const [open, setOpen] = useState(false);
  const answer = useRef<((yes: boolean) => void) | null>(null);

  const settle = useCallback((yes: boolean) => {
    answer.current?.(yes);
    answer.current = null;
    setOpen(false);
  }, []);

  const confirm = useCallback((opts: ConfirmOptions) => {
    answer.current?.(false); // a second question replaces an unanswered first one
    return new Promise<boolean>((resolve) => {
      answer.current = resolve;
      setAsk(opts);
      setOpen(true);
    });
  }, []);

  const dialog = ask ? <ConfirmModal {...ask} open={open} onConfirm={() => settle(true)} onClose={() => settle(false)} /> : null;
  return { confirm, dialog };
}
