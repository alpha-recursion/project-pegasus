/**
 * Durable project knowledge, and the triage queue in front of it.
 *
 * Three states, and keeping them visually apart is the whole point of the
 * screen:
 *
 * **Proposals** - a conversation suggested it. Not a fact yet, used nowhere,
 * and waiting for a person. The memory rules forbid an agent writing unverified claims
 * about its own work, and a model mid-turn is exactly that; the confirmation is
 * what separates "the model asserted this" from "a person said this is true".
 *
 * **Confirmed** - written by a verified task through `harvest`, or agreed here
 * by a person. This is the only kind that reaches a context packet.
 *
 * **Revoked** - shown, dimmed, never hidden. A belief that turned out to be
 * wrong is itself a fact, and seeing what was invalidated is how somebody judges
 * whether this layer is earning its place.
 *
 * The one action that is *not* offered is writing a fact directly. That would be
 * a second writer with none of harvest's guarantees and none of the proposal's
 * review step.
 */

import { useCallback, useEffect, useState } from "react";
import { ScreenHeader } from "./ScreenHeader";
import { Async } from "./Async";
import { EmptyState } from "./EmptyState";
import { type AsyncData, loading, ready, failed } from "../async";
import { api, type MemoryView,
  errorText,
} from "../api";

const TITLE = "Memory";
const SUBTITLE =
  "What the project has learned - written by verified tasks, and by people";

export function MemoryScreen({ project }: { project: string | null }) {
  /* Three states, not a value and a null. `!view` meant both "the first read
     has not come back" and "there is nothing here", and the screen rendered
     nothing at all for the first - a blank column under no heading. The error
     branch was worse: a bare banner with no retry and no header, so the only
     recovery was reloading the page. */
  const [view, setView] = useState<AsyncData<MemoryView>>(loading);
  const [query, setQuery] = useState("");

  const load = useCallback(async (name: string, q: string) => {
    try {
      setView(ready(await api.memory(name, q)));
    } catch (exc) {
      setView(failed(errorText(exc)));
    }
  }, []);

  useEffect(() => {
    if (project) void load(project, query);
  }, [project, query, load]);

  if (!project) return <div className="chat-empty">Register a project first.</div>;

  return (
    <Async
      data={view}
      onRetry={() => void load(project, query)}
      title={TITLE}
      subtitle={SUBTITLE}
      loadingLabel="Reading what this project has learned…"
    >
      {(loaded) => (
        <MemoryBody
          view={loaded}
          project={project}
          query={query}
          setQuery={setQuery}
          reload={() => void load(project, query)}
        />
      )}
    </Async>
  );
}

function MemoryBody({
  view,
  project,
  query,
  setQuery,
  reload,
}: {
  view: MemoryView;
  project: string;
  query: string;
  setQuery: (next: string) => void;
  reload: () => void;
}) {
  return (
    <>
      <ScreenHeader title={TITLE} subtitle={SUBTITLE} />
    <div className="memory">
      <div className="memory-head">
        <input
          className="memory-search"
          placeholder="Search what this project has learned…"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
        <span className="memory-counts">
          {view.live} live
          {view.revoked > 0 && <span className="muted"> · {view.revoked} revoked</span>}
        </span>
      </div>

      {view.proposals.length > 0 && (
        <div className="memory-proposals">
          <h3>Suggested in conversation</h3>
          {/* Not facts yet. The memory rules forbid an agent writing unverified claims
              about its own work, and a conversation is exactly that situation -
              so a suggestion is stored, shown here, and used nowhere until a
              person agrees. */}
          <p className="small muted">
            A conversation suggested these. They are not used anywhere until you
            confirm them.
          </p>
          {view.proposals.map((entry) => (
            <div className="memory-proposal" key={entry.id}>
              <div className="memory-statement">{entry.statement}</div>
              {entry.detail && <div className="memory-detail">{entry.detail}</div>}
              <div className="memory-proposal-foot">
                {entry.proposed_by && (
                  <span className="memory-paths">from {entry.proposed_by}</span>
                )}
                <span className="spacer" />
                <button
                  type="button"
                  className="memory-discard"
                  onClick={async () => {
                    await api.discardProposal(project, entry.id);
                    reload();
                  }}
                >
                  Discard
                </button>
                <button
                  type="button"
                  className="memory-confirm"
                  onClick={async () => {
                    await api.confirmMemory(project, entry.id);
                    reload();
                  }}
                >
                  Confirm
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {view.conflicts.length > 0 && (
        <div className="memory-conflicts">
          <h3>Disagreements</h3>
          {/* Surfaced, never resolved: which of two disagreeing facts is true is
              not something a term overlap can decide, and guessing would be the
              confident-and-wrong failure this layer exists to avoid. */}
          <p className="small muted">
            These say different things about the same subject. Pegasus does not
            pick a winner — the repository is always the tiebreak.
          </p>
          {view.conflicts.map((pair, i) => (
            <div className="memory-conflict" key={i}>
              <div>{pair.left.statement}</div>
              <div>{pair.right.statement}</div>
            </div>
          ))}
        </div>
      )}

      {view.entries.length === 0 && view.proposals.length === 0 && (
        /* The shared empty state, like every other screen. A one-line div was
           the fourth distinct way this product said "nothing here", and the
           search case and the genuinely-empty case were one sentence apart in
           the same string - which is the loading-looks-like-empty mistake in
           miniature. */
        query ? (
          <EmptyState
            title={`Nothing matches “${query}”`}
            description="Memory is searched over statements and details, not over file contents."
          />
        ) : (
          <EmptyState
            title="Nothing learned yet"
            description="Memory is written when a task completes and its checks pass — or say something worth remembering in a conversation and confirm it here."
            linkText="Open a conversation"
            linkTo="/chat"
          />
        )
      )}

      <ul className="memory-list">
        {view.entries.map((entry) => (
          <li
            key={entry.id}
            className={`memory-entry ${entry.invalidated_at ? "is-revoked" : ""}`}
          >
            <div className="memory-entry-head">
              <span className="memory-kind">{entry.kind}</span>
              <span className="memory-confidence">
                {Math.round(entry.confidence * 100)}%
              </span>
              {entry.invalidated_at && <span className="memory-revoked">revoked</span>}
            </div>
            <div className="memory-statement">{entry.statement}</div>
            {entry.detail && <div className="memory-detail">{entry.detail}</div>}
            {entry.invalidated_reason && (
              <div className="memory-reason">Revoked: {entry.invalidated_reason}</div>
            )}
            {entry.source_paths.length > 0 && (
              <div className="memory-paths">{entry.source_paths.join(" · ")}</div>
            )}
          </li>
        ))}
      </ul>
    </div>
    </>
  );
}

