import type { FileItem } from "../../api";

type Completion = "ready" | "pending" | "cancelled";

export async function observeCompletion(
  id: string,
  readFiles: () => Promise<FileItem[]>,
  updateFiles: (files: FileItem[]) => void,
  active: () => boolean,
  wait: (milliseconds: number) => Promise<void> = (milliseconds) => new Promise(resolve => setTimeout(resolve, milliseconds)),
): Promise<Completion> {
  for (let attempt = 0; attempt < 12; attempt++) {
    if (!active()) return "cancelled";
    const files = await readFiles();
    // A result from a closed or signed-out workspace must not update its successor.
    if (!active()) return "cancelled";
    updateFiles(files);
    if (files.find(file => file.id === id)?.status === "ready") return "ready";
    await wait(350);
  }
  return active() ? "pending" : "cancelled";
}
