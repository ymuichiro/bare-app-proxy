import { StrictMode, useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import * as api from "./api";
import type { Identity, FileItem } from "./api";
import styles from "./style.module.css";

function Button({ children, onClick, disabled = false, secondary = false }: {
  children: ReactNode; onClick: () => void; disabled?: boolean; secondary?: boolean;
}) { return <button type="button" disabled={disabled} className={secondary ? styles.secondary : styles.button} onClick={onClick}>{children}</button>; }
function DemoSection({ title, children }: { title: string; children: ReactNode }) {
  return <section className={styles.section}><h2>{title}</h2>{children}</section>;
}
function TechnicalDetails({ title, children }: { title: string; children: ReactNode }) {
  return <details className={styles.technicalDetails}>
    <summary>{title}</summary>
    {children}
  </details>;
}
function ErrorDialog({ error, dismiss }: { error: string; dismiss: () => void }) {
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
      <button className={styles.button}>閉じる</button>
    </form>
  </dialog>;
}
type Notice = { text: string; tone: "success" | "warning" };
function message(e: unknown): string { return e instanceof Error ? e.message : String(e); }
function size(n: number | null): string { return n === null ? "—" : n < 1024 ? `${n} B` : `${(n / 1024 / 1024).toFixed(2)} MiB`; }

function App() {
  const [user, setUser] = useState<Identity | null>(null);
  const [loading, setLoading] = useState(true);
  const [sessionUnavailable, setSessionUnavailable] = useState(false);
  const [sessionAttempt, setSessionAttempt] = useState(0);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [error, setError] = useState("");
  const [files, setFiles] = useState<FileItem[]>([]);
  const [uploading, setUploading] = useState(false);
  const [output, setOutput] = useState("");
  const [results, setResults] = useState<number[]>([]);
  const [busy, setBusy] = useState(false);
  const [stream, setStream] = useState<string[]>([]);
  const [mode, setMode] = useState("normal");
  const [completionFail, setCompletionFail] = useState(false);
  const picker = useRef<HTMLInputElement>(null);
  const retryButton = useRef<HTMLButtonElement>(null);
  const signInLink = useRef<HTMLAnchorElement>(null);
  const sessionIdentity = useRef<HTMLDivElement>(null);
  const retryRequested = useRef(false);
  const events = useRef<EventSource | null>(null);
  const socket = useRef<WebSocket | null>(null);
  const showError = useCallback((e: unknown) => { setNotice(null); setError(message(e)); }, []);
  const loadFiles = useCallback(async () => { try { setFiles(await api.listFiles()); } catch (e) { showError(e); } }, [showError]);
  useEffect(() => {
    let alive = true;
    api.session().then((identity) => {
      if (!alive) return;
      setUser(identity);
      setSessionUnavailable(false);
    }).catch((e: unknown) => {
      if (!alive) return;
      if (e instanceof api.ApiError && e.status === 401) {
        setSessionUnavailable(false);
      } else {
        setSessionUnavailable(true);
        showError(e);
      }
    }).finally(() => { if (alive) setLoading(false); });
    return () => { alive = false; };
  }, [sessionAttempt, showError]);
  useEffect(() => () => { events.current?.close(); socket.current?.close(); }, []);
  useEffect(() => {
    if (loading || !retryRequested.current) return;
    retryRequested.current = false;
    if (!sessionUnavailable) (user ? sessionIdentity.current : signInLink.current)?.focus();
  }, [loading, sessionUnavailable, user]);
  useEffect(() => { if (user) void loadFiles(); }, [user, loadFiles]);
  useEffect(() => {
    if (!user?.refreshAvailable) return;
    const delay = Math.max(1000, new Date(user.sessionExpiresAt).getTime() - Date.now() - 60000);
    const timer = setTimeout(() => { api.refresh().then(setUser).catch(showError); }, delay);
    return () => clearTimeout(timer);
  }, [user, showError]);
  function retrySession() {
    if (loading) return;
    retryRequested.current = true;
    setLoading(true);
    setSessionAttempt((attempt) => attempt + 1);
  }
  function dismissError() {
    setError("");
    if (sessionUnavailable && document.activeElement === document.body) retryButton.current?.focus();
  }
  async function run(action: () => Promise<unknown>) {
    try { setNotice(null); const result = await action(); if (result !== undefined) setOutput(JSON.stringify(result, null, 2)); }
    catch (e) { showError(e); }
  }
  async function uploadFile(file: File) {
    setUploading(true); setNotice(null);
    try {
      const id = await api.upload(file);
      setNotice({ text: `Storage に保存しました: ${id}。Application の完了通知を確認しています。`, tone: "success" });
      for (let i = 0; i < 12; i++) {
        const updated = await api.listFiles(); setFiles(updated);
        if (updated.find((f) => f.id === id)?.status === "ready") {
          setNotice({ text: "保存と完了通知を確認しました。", tone: "success" });
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, 350));
      }
      setNotice({ text: "ストレージには保存済みです。完了通知を確認できませんでした。一覧を更新して状態を確認してください。", tone: "warning" });
    } catch (e) { showError(e); await loadFiles(); }
    finally { setUploading(false); if (picker.current) picker.current.value = ""; }
  }
  async function burst(path: string, count: number) {
    setBusy(true); setResults([]);
    const codes = await Promise.all(Array.from({ length: count }, async () => {
      try { return (await api.request(path)).status; }
      catch (e) { return e instanceof api.ApiError ? e.status : 0; }
    }));
    setResults(codes); setBusy(false);
  }
  function startSse() {
    events.current?.close(); setStream([]);
    const source = new EventSource("/api/stream/events"); events.current = source;
    source.addEventListener("tick", (event: MessageEvent<string>) => setStream((old) => [...old.slice(-39), `SSE ${event.data}`]));
    source.addEventListener("done", () => { source.close(); setStream((old) => [...old, "SSE completed"]); });
    source.onerror = () => { source.close(); showError("SSE disconnected. No automatic application retry was requested."); };
  }
  function startWs() {
    socket.current?.close(); setStream([]);
    const ws = new WebSocket(`${location.protocol === "https:" ? "wss:" : "ws:"}//${location.host}/api/ws/echo`);
    socket.current = ws;
    ws.onopen = () => ws.send("Hello through BareAppProxy");
    ws.onmessage = (event: MessageEvent<string>) => setStream((old) => [...old, `WebSocket ${event.data}`]);
    ws.onerror = () => showError("WebSocket connection failed");
  }
  return <div className={styles.page}>
    <header className={styles.header}><h1>BareAppProxy</h1></header>
    <main>
    <aside className={styles.caution}>ローカル接続試験用のコンソールです。この画面・Backend・IdPを本番公開しないでください。</aside>
    <div className={styles.notice} data-tone={notice?.tone} role="status">{notice?.text}</div>
    <div className={user ? styles.grid : styles.signInGrid}>
      <DemoSection title="セッションと認証">
        {loading && <p role="status">Sessionを確認しています。</p>}
        {user ? <>
          <div className={styles.user} ref={sessionIdentity} tabIndex={-1}>{user.displayName ?? "Authenticated"}<span className={styles.ok}>認証済み</span></div>
          <dl><dt>Principal ID</dt><dd className={styles.mono}>{user.principalId}</dd><dt>Session JWT期限</dt><dd>{new Date(user.sessionExpiresAt).toLocaleString()}</dd><dt>Refresh</dt><dd>{user.refreshAvailable ? "サーバー側で管理 / 期限前更新" : "再ログイン方式"}</dd></dl>
          <div className={styles.actions}><Button onClick={() => void run(async () => { setUser(await api.refresh()); })}>Sessionを更新</Button><Button secondary onClick={() => void run(async () => { await api.logout(); setUser(null); setFiles([]); setOutput(""); setResults([]); setStream([]); events.current?.close(); socket.current?.close(); })}>ログアウト</Button></div>
        </> : (!loading || sessionUnavailable) && <>
          <p>Alice / Bobのデモアカウントを選択できます。</p>
          <div className={styles.actions}>
            {sessionUnavailable && <button type="button" ref={retryButton} className={styles.button}
              aria-disabled={loading} onClick={retrySession}>Sessionを再確認</button>}
            <a ref={signInLink} className={sessionUnavailable ? styles.secondary : styles.linkButton}
              href="/auth/login?provider=demo&return_to=%2Fapp%2F">デモIdPでログイン</a>
          </div>
        </>}
        {user && <TechnicalDetails title="認証情報の扱い"><p>JWTはHttpOnly Cookie。画面は /auth/me の許可された情報だけを使用します。</p></TechnicalDetails>}
      </DemoSection>
      {user && <>
      <DemoSection title="HTTP転送">
        <div className={styles.actions}><Button disabled={!user} onClick={() => void run(async () => (await api.request("/api/echo?demo=1")).json())}>GETで確認</Button><Button secondary disabled={!user} onClick={() => void run(async () => (await api.request("/api/echo", { method: "POST", body: "hello" })).json())}>POST + CSRF</Button></div>
        {output && <pre className={styles.console} tabIndex={0} aria-label="操作結果" role="status">{output}</pre>}
        <TechnicalDetails title="転送の仕組み"><p>Backendには署名済みJWTではなく、Proxyが生成したIdentity Headerが届きます。</p></TechnicalDetails>
      </DemoSection>
      <DemoSection title="ファイル転送">
        <input ref={picker} type="file" disabled={!user || uploading} onChange={(e) => { const file = e.target.files?.[0]; if (file) void uploadFile(file); }} aria-label="アップロードするファイル" />
        <div className={styles.actions}><Button secondary disabled={!user} onClick={() => void loadFiles()}>一覧を更新</Button><span>{uploading ? "ストリーミング転送・通知確認中" : "上限 50 MiB / 上書き禁止"}</span></div>
        <div className={styles.fileList}>{files.length === 0 ? <p className={styles.hint}>このユーザーの登録ファイルはありません。</p> : files.map((file) => <article className={styles.file} key={file.id}>
          <div><strong>{file.filename}</strong><small>{size(file.size)} · {file.status}</small><code>{file.id}</code></div>
          {file.status === "ready" ? <a href={`/storage/files/${file.id}`} download>Download</a> : <span className={styles.hint}>未完了</span>}
        </article>)}</div>
        <TechnicalDetails title="転送手順"><p>ApplicationがIDを登録 → Proxyが認可を照会 → Storageへ転送 → Completion Hook。</p></TechnicalDetails>
      </DemoSection>
      <DemoSection title="同時実行・頻度制限">
        <p>デモでは待機対象Poolを同時実行2・待機4・2秒に設定しています。頻度制限ルートは2 req/s、burst 3です。</p>
        <div className={styles.actions}><Button disabled={!user || busy} onClick={() => void burst("/api/limited/work?ms=700", 12)}>12要求 / Queue</Button><Button secondary disabled={!user || busy} onClick={() => void burst("/api/rate/ping", 12)}>12要求 / Rate</Button></div>
        <div className={styles.results}>{results.map((status, i) => <span key={i} className={status === 200 ? styles.resultOk : styles.resultDenied}>{status || "ERR"}</span>)}</div>
        <p className={styles.hint}>429 = 頻度制限、503 = 同時数・待機枠の不足。待機キューはBodyなしのHTTP要求だけが対象です。</p>
      </DemoSection>
      <DemoSection title="SSE / WebSocket">
        <div className={styles.actions}><Button disabled={!user} onClick={startSse}>SSE開始</Button><Button secondary disabled={!user} onClick={startWs}>WebSocket Echo</Button><Button secondary onClick={() => { events.current?.close(); socket.current?.close(); }}>接続を閉じる</Button></div>
        {stream.length > 0 && <pre className={styles.console} tabIndex={0} aria-label="ストリームの内容">{stream.join("\n")}</pre>}
      </DemoSection>
      <DemoSection title="Hook障害の試験">
        <p>試験用Backendにのみ適用します。</p>
        <label>Authorization Hook<select value={mode} onChange={(e) => setMode(e.target.value)}><option value="normal">通常</option><option value="deny">403 拒否</option><option value="timeout">Timeout</option><option value="unavailable">503 障害</option><option value="redirect">302（追跡しない）</option></select></label>
        <label className={styles.check}><input type="checkbox" checked={completionFail} onChange={(e) => setCompletionFail(e.target.checked)} />Completion Hookを503にする</label>
        <Button disabled={!user} onClick={() => void run(async () => (await api.request("/api/demo/control", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({authorization:mode,completion_fail:completionFail})})).json())}>試験設定を適用</Button>
        <p className={styles.hint}>完了通知失敗時、ファイルは保存済みでも一覧はpendingのままです。Proxyは自動復旧しません。</p>
        <TechnicalDetails title="障害時の挙動"><p>認可障害はFail Closed、完了通知の欠落はApplication側で扱います。</p></TechnicalDetails>
      </DemoSection>
      </>}
    </div>
    </main>
    <ErrorDialog error={error} dismiss={dismissError} />
  </div>;
}

const root = document.getElementById("root");
if (!root) throw new Error("Missing application root");
createRoot(root).render(<StrictMode><App /></StrictMode>);
