import { useCallback, useEffect, useRef, useState } from "react";
import * as api from "../../api";
import { badgeProps } from "../../../../../vendor/notelligent-ui/notelligent-ui.mjs";
import type { FileItem, Identity } from "../../api";
import { Button, DemoSection, TechnicalDetails, type Notice } from "../../demo-ui";
import styles from "../../style.module.css";
import { observeCompletion } from "./completion";

function size(n: number | null): string { return n === null ? "—" : n < 1024 ? `${n} B` : `${(n / 1024 / 1024).toFixed(2)} MiB`; }

export function FileTransfer({ identity, onNotice, onError }: {
  identity: Identity;
  onNotice: (notice: Notice | null) => void;
  onError: (error: unknown) => void;
}) {
  const [files, setFiles] = useState<FileItem[]>([]);
  const [uploading, setUploading] = useState(false);
  const picker = useRef<HTMLInputElement>(null);
  const active = useRef(false);
  const readVersion = useRef(0);
  useEffect(() => {
    active.current = true;
    return () => { active.current = false; readVersion.current++; };
  }, []);
  const loadFiles = useCallback(async (): Promise<void> => {
    const version = ++readVersion.current;
    try {
      const list = await api.listFiles();
      if (active.current && version === readVersion.current) setFiles(list);
    } catch (error) {
      if (active.current && version === readVersion.current) onError(error);
    }
  }, [onError]);
  useEffect(() => { void loadFiles(); }, [identity, loadFiles]);

  async function uploadFile(file: File): Promise<void> {
    setUploading(true);
    onNotice(null);
    try {
      const id = await api.upload(file);
      if (!active.current) return;
      onNotice({ text: `Storage に保存しました: ${id}。Application の完了通知を確認しています。`, tone: "success" });
      const status = await observeCompletion(id, api.listFiles, setFiles, () => active.current);
      if (status === "ready") {
        onNotice({ text: "保存と完了通知を確認しました。", tone: "success" });
      } else if (status === "pending") {
        onNotice({ text: "ストレージには保存済みです。完了通知を確認できませんでした。一覧を更新して状態を確認してください。", tone: "warning" });
      }
    } catch (error) {
      if (active.current) {
        onError(error);
        await loadFiles();
      }
    } finally {
      if (active.current) {
        setUploading(false);
        if (picker.current) picker.current.value = "";
      }
    }
  }

  return <DemoSection title="ファイル転送">
    <input ref={picker} className="nui-focus" type="file" disabled={uploading} onChange={(event) => { const file = event.target.files?.[0]; if (file) void uploadFile(file); }} aria-label="アップロードするファイル" />
    <div className={styles.actions}><Button secondary onClick={() => void loadFiles()}>一覧を更新</Button><span>{uploading ? "ストリーミング転送・通知確認中" : "上限 50 MiB / 上書き禁止"}</span></div>
    <div className={styles.fileList}>{files.length === 0 ? <p className={styles.hint}>このユーザーの登録ファイルはありません。</p> : files.map((file) => <article className={styles.file} key={file.id}>
      <div><strong>{file.filename}</strong><small>{size(file.size)} · {file.status}</small><code>{file.id}</code></div>
      {file.status === "ready" ? <a className="nui-focus" href={`/storage/files/${file.id}`} download>Download</a> : <span {...badgeProps({ tone: "neutral", className: styles.hint })}>未完了</span>}
    </article>)}</div>
    <TechnicalDetails title="転送手順"><p>ApplicationがIDを登録 → Proxyが認可を照会 → Storageへ転送 → Completion Hook。</p></TechnicalDetails>
  </DemoSection>;
}
