import type { DraftImage } from "./images";

/*
 * Home starts a chat and sends its first message in one action
 * (docs/PLAN-CHAT-FIRST.md §5). Home owns no socket, so it does not send: it
 * creates the thread, leaves the text as that thread's draft, and marks it to
 * be sent once the chat screen is connected. The chat screen then sends it
 * exactly as if it had been typed there - so a refusal (not signed in, folder
 * missing) leaves the text in the composer instead of losing it.
 */
const queuedImages = new Map<string, DraftImage[]>();

function messageKey(project: string, ref: string): string {
  return `${project}\0${ref}`;
}

export function draftKey(project: string, ref: string): string {
  return `pegasus.draft.${project}.${ref}`;
}

function sendKey(project: string, ref: string): string {
  return `pegasus.send-on-open.${project}.${ref}`;
}

export function queueFirstMessage(project: string, ref: string, text: string, images: DraftImage[] = []): void {
  const key = messageKey(project, ref);
  if (images.length > 0) queuedImages.set(key, [...images]);
  else queuedImages.delete(key);
  try {
    localStorage.setItem(draftKey(project, ref), text);
    sessionStorage.setItem(sendKey(project, ref), "1");
  } catch {
    /* storage unavailable: the chat opens empty and the person types again */
  }
}

/** Images stay in memory only; they are never copied into browser storage. */
export function takeQueuedImages(project: string, ref: string): DraftImage[] {
  const key = messageKey(project, ref);
  const images = queuedImages.get(key) ?? [];
  queuedImages.delete(key);
  return images;
}

/** True once per queued message; the mark is removed whether or not it is then sent. */
export function takeQueuedSend(project: string, ref: string): boolean {
  try {
    const key = sendKey(project, ref);
    const queued = sessionStorage.getItem(key) === "1";
    if (queued) sessionStorage.removeItem(key);
    return queued;
  } catch {
    return false;
  }
}
