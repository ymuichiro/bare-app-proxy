import { useEffect, useRef, type ReactNode } from "react";
import { buttonProps, dialogProps, openDialog, statusProps } from "../../../vendor/notelligent-ui/notelligent-ui.mjs";
import styles from "./style.module.css";

export function Button({ children, onClick, disabled = false, secondary = false }: {
  children: ReactNode; onClick: () => void; disabled?: boolean; secondary?: boolean;
}) {
  return <button {...buttonProps({
    disabled, variant: secondary ? "quiet" : "default", className: secondary ? styles.secondary : styles.button,
  })} onClick={onClick}>{children}</button>;
}
export function DemoSection({ title, children }: { title: string; children: ReactNode }) {
  return <section className={styles.section}><h2>{title}</h2>{children}</section>;
}
export function TechnicalDetails({ title, children }: { title: string; children: ReactNode }) {
  return <details className={`nui-disclosure ${styles.technicalDetails}`}>
    <summary className="nui-focus">{title}</summary>
    {children}
  </details>;
}
export function ErrorDialog({ error, dismiss }: { error: string; dismiss: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const element = dialog.current;
    if (error && element) openDialog(element);
  }, [error]);
  return <dialog {...dialogProps({
    className: styles.errorDialog, labelledBy: "demo-error-title", describedBy: "demo-error-message",
  })} ref={dialog} onClose={() => { if (!dialog.current?.open) dismiss(); }}>
    <h2 id="demo-error-title">エラー</h2>
    <p id="demo-error-message">{error}</p>
    <form method="dialog" className={`nui-dialog__actions ${styles.dialogActions}`}>
      <button {...buttonProps({ variant: "primary", type: "submit", className: styles.button })}>閉じる</button>
    </form>
  </dialog>;
}
export type Notice = { text: string; tone: "success" | "warning" };

export function Notice({ notice }: { notice: Notice | null }) {
  return <div {...statusProps({ tone: notice?.tone ?? "neutral", className: styles.notice })}>{notice?.text}</div>;
}
