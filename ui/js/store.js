// What the page remembers between pages and reloads (sessionStorage, so per browser tab):
//
//   threadId          the run followed on the Research page
//   reportThreadId    the run open on the Report page (stored only once the API knows it)
//   reportResearchId  the Research run of the moment reportThreadId was opened
//   lastChange        { thread_id, version, change }: the last change request's result
//   chats             per run: { sessionId, turns, ingestedVersion }

const KEY = "researchpilot";
const listeners = new Set();

function read() {
  try {
    return JSON.parse(sessionStorage.getItem(KEY)) || {};
  } catch {
    return {};
  }
}

let state = read();

export const store = {
  get: (key, fallback = null) => (key in state && state[key] !== null ? state[key] : fallback),

  set(key, value) {
    state[key] = value;
    this.save();
  },

  /** Persist after changing a nested value in place (e.g. a chat's turns). */
  save() {
    try {
      sessionStorage.setItem(KEY, JSON.stringify(state));
    } catch {
      // Storage full or unavailable: the page still works for this visit.
    }
    for (const listener of listeners) listener();
  },

  onChange: (listener) => listeners.add(listener),
};

/**
 * The run the Report and Chat pages start on: the one open on the Report page while the
 * Research page still follows the run it followed then; otherwise the Research page's
 * run. Once a new run is started there, it wins.
 */
export function openRunId() {
  const researchId = store.get("threadId", "");
  if (store.get("reportResearchId", "") === researchId && store.get("reportThreadId")) {
    return store.get("reportThreadId");
  }
  return researchId;
}

/** The chat state of one run, created on first use. */
export function chatFor(threadId) {
  const chats = store.get("chats") || {};
  if (!chats[threadId]) chats[threadId] = { sessionId: null, turns: [], ingestedVersion: null };
  state.chats = chats;
  return chats[threadId];
}
