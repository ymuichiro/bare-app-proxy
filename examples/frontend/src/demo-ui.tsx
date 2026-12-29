import { useEffect, useRef, type ReactNode } from "react";
import styles from "./style.module.css";

export function Button({ children, onClick, disabled = false, secondary = false }: {
  children: ReactNode; onClick: () => void; disabled?: boolean; secondary?: boolean;
}) { return <button type="button" disabled={disabled} className={`nui-button ${secondary ? styles.secondary : styles.button}`} onClick={onClick}>{children}</button>; }
export function DemoSection({ title, children }: { title: string; children: ReactNode }) {
  return <section className={styles.section}><h2>{title}</h2>{children}</section>;
}
export function TechnicalDetails({ title, children }: { title: string; children: ReactNode }) {
  return <details className={styles.technicalDetails}>
    <summary className="nui-focus">{title}</summary>
    {children}
  </details>;
}
export function ErrorDialog({ error, dismiss }: { error: string; dismiss: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const element = dialog.current;
    if (error && element && !element.open) element.showModal();
  }, [error]);
  return <dialog className={styles.errorDialog} ref={dialog} onClose={dismiss}
    aria-labelledby="demo-error-title" aria-describedby="demo-error-message">
    <h2 id="demo-error-title">エラー</h2>
    <p id="demo-error-message">{error}</p>
    <form method="dialog" className={styles.dialogActions}>
      <button className={`nui-button nui-button--primary ${styles.button}`}>閉じる</button>
    </form>
  </dialog>;
}
export type Notice = { text: string; tone: "success" | "warning" };
