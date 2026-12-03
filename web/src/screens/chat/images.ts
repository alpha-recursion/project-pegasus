import { useCallback, useRef, useState } from "react";

/** Mirrors pegasus/attachments.py. The server re-checks every one of these, and refuses on its own word. */
export const IMAGE_LIMITS = {
  count: 4,
  each: 5 * 1024 * 1024,
  total: 10 * 1024 * 1024,
  types: ["image/png", "image/jpeg", "image/gif", "image/webp"],
};

export interface DraftImage {
  id: string;
  media_type: string;
  /** base64, no `data:` prefix: what the socket carries and the server stores. */
  data: string;
  /** A `data:` URL for the thumbnail. */
  preview: string;
  name: string;
  bytes: number;
}

const mb = (n: number) => `${Math.round(n / 1048576)} MB`;

function read(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result));
    r.onerror = () => reject(r.error ?? new Error("could not read the file"));
    r.readAsDataURL(file);
  });
}

/** Image files in a paste or a drop. Text on the clipboard yields none, so it pastes as usual. */
export function imageFilesFrom(transfer: DataTransfer | null): File[] {
  if (!transfer) return [];
  const files = Array.from(transfer.files ?? []);
  if (files.length > 0) return files.filter((f) => f.type.startsWith("image/"));
  return Array.from(transfer.items ?? [])
    .filter((i) => i.kind === "file" && i.type.startsWith("image/"))
    .map((i) => i.getAsFile())
    .filter((f): f is File => f !== null);
}

export function hasFiles(transfer: DataTransfer | null): boolean {
  return !!transfer && Array.from(transfer.types ?? []).includes("Files");
}

/**
 * The pictures waiting to go with the next message. Held here, not persisted:
 * a draft's text survives a reload, but megabytes of base64 do not belong in
 * localStorage.
 */
export function useImageDraft(onProblem: (message: string) => void) {
  const [images, setImages] = useState<DraftImage[]>([]);
  // The limits are judged against what is there *now*, not what this render saw:
  // two pastes in quick succession would otherwise each pass on their own.
  const current = useRef<DraftImage[]>([]);
  const commit = (next: DraftImage[]) => {
    current.current = next;
    setImages(next);
  };

  const add = useCallback(
    async (files: File[]) => {
      const accepted: DraftImage[] = [];
      let bytes = current.current.reduce((n, i) => n + i.bytes, 0);
      for (const file of files) {
        const name = file.name || "pasted image";
        if (!IMAGE_LIMITS.types.includes(file.type)) {
          onProblem(`${name}: only PNG, JPEG, GIF and WebP images can be sent.`);
          continue;
        }
        if (current.current.length + accepted.length >= IMAGE_LIMITS.count) {
          onProblem(`At most ${IMAGE_LIMITS.count} images per message.`);
          break;
        }
        if (file.size > IMAGE_LIMITS.each) {
          onProblem(`${name} is ${mb(file.size)}; the limit is ${mb(IMAGE_LIMITS.each)} each.`);
          continue;
        }
        if (bytes + file.size > IMAGE_LIMITS.total) {
          onProblem(`Images are limited to ${mb(IMAGE_LIMITS.total)} per message in total.`);
          break;
        }
        try {
          const preview = await read(file);
          accepted.push({
            id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
            media_type: file.type,
            data: preview.slice(preview.indexOf(",") + 1),
            preview,
            name,
            bytes: file.size,
          });
          bytes += file.size;
        } catch {
          onProblem(`Couldn't read ${name}.`);
        }
      }
      if (accepted.length > 0) commit([...current.current, ...accepted]);
    },
    [onProblem],
  );

  const remove = useCallback((id: string) => commit(current.current.filter((i) => i.id !== id)), []);
  const clear = useCallback(() => commit([]), []);
  const replace = useCallback((next: DraftImage[]) => commit(next), []);

  return { images, add, remove, clear, replace };
}
