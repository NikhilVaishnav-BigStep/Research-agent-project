// Chat page: add a finished report to the knowledge base and ask about it, with the
// conversation kept and every answer's citations shown as section/source chips.
//
// The run is picked like on the Report page (`openRunId`); paste another ID to chat
// about an earlier run. This page reads those keys but never writes them. Per run,
// `chats[threadId]` keeps the API's session ID (so follow-ups like "and in 2024?" are
// understood), the turns shown so far, and the report version this page last added to
// the knowledge base (to suggest adding it again after the report changed). The API
// doesn't say which version the knowledge base holds, so when a question is answered
// with no ingest recorded in this browser tab the version is UNKNOWN, never assumed
// current. Answers are the API's plain text; "I don't know" answers say why.

import { api } from "../api.js";
import { add, clear, externalLink, fill, h, icon } from "../dom.js";
import { outcome } from "../run.js";
import { chatFor, openRunId, store } from "../store.js";
import { alertBox, button, card, emptyState, loading, pageHead, runIdForm, withBusy } from "../ui.js";

const UNKNOWN = "unknown"; // some version is ingested, but none was recorded in this tab
const QUESTION_MAX = 500;

const NOT_FOUND_NOTES = {
  no_relevant_chunks: "Nothing in the report matched the question closely enough.",
  not_in_passages: "The closest parts of the report don't answer this question.",
  no_cited_paragraph: "The answer couldn't be backed by a citation, so it was withheld.",
};

export function renderChat(root, context) {
  const body = h("div", { class: "stack" });

  add(root, 
    pageHead("Step 4", "Chat", "Ask questions about a finished report. Answers cite its sections and sources."),
    card(
      { className: "card-slim" },
      runIdForm({
        value: openRunId(),
        help: "Filled in from the Report or Research page. Paste an ID to chat about an earlier run.",
        onOpen: (id) => load(id),
      }),
    ),
    body,
  );

  async function load(threadId) {
    if (!threadId) {
      fill(body, 
        emptyState(
          "chat",
          "No report to chat about",
          "Ask questions about a finished report here; answers cite its sections and sources. " +
            "Start a run on the Research page first, or paste a run ID.",
          h("a", { class: "btn btn-primary", href: "#/research" }, "Go to Research"),
        ),
      );
      return;
    }
    fill(body, loading("Loading…"));
    let run;
    try {
      run = await api.getRun(threadId);
    } catch (error) {
      if (context.alive) fill(body, alertBox("error", error.message));
      return;
    }
    if (!context.alive) return;
    const state = outcome(run);
    if (state === "failed") {
      const message = run.error ? run.error.message : "The run failed, so there is no report to chat about.";
      fill(body, alertBox("error", message));
    } else if (state === "empty") {
      fill(body, 
        alertBox("warning", "The run finished, but no section passed verification, so there is no report to chat about."),
      );
    } else if (state !== "ready" || !run.report) {
      fill(body, 
        alertBox("info", "Chat needs a finished report with verified sections. Follow the run on the Research page."),
      );
    } else {
      show(threadId, run);
    }
  }

  function show(threadId, run, notice = null) {
    const chat = chatFor(threadId);
    const sources = run.report.sources;
    clear(body);

    // --- knowledge base
    const ingested = chat.ingestedVersion;
    const kbMessages = h("div", { class: "stack" });
    if (ingested === null) {
      add(kbMessages, alertBox("info", "Add the report to the knowledge base before asking (once per report version)."));
    } else if (ingested === UNKNOWN) {
      add(kbMessages, 
        alertBox(
          "info",
          "The knowledge base holds a version of this report, but this page can't tell which one. " +
            "If the report changed since it was added, add it again so answers use the latest version.",
        ),
      );
    } else if (ingested !== run.version) {
      add(kbMessages, 
        alertBox("warning", "The report has changed since it was added. Add it again so answers use the latest version."),
      );
    }
    if (notice) add(kbMessages, alertBox(notice.kind, notice.text));

    const ingest = button(ingested === null ? "Add the report to the knowledge base" : "Add the report again", {
      variant: ingested !== run.version ? "primary" : "secondary",
      iconName: "database",
      onclick: async () => {
        const note = loading(
          "Adding the report: its verified sections are chunked and embedded " +
            "(the first time also downloads the embeddings model)…",
        );
        add(kbMessages, note);
        try {
          const result = await withBusy(ingest, "Adding…", () => api.ingest(threadId));
          chat.ingestedVersion = run.version;
          store.save();
          if (context.alive) {
            show(threadId, run, {
              kind: "success",
              text: `Added ${result.sections} sections (${result.chunks} passages) to the knowledge base.`,
            });
          }
        } catch (error) {
          note.remove();
          if (context.alive) add(kbMessages, alertBox("error", error.message));
        }
      },
    });

    const newChat = chat.turns.length
      ? button("New conversation", {
          variant: "ghost",
          iconName: "plus",
          onclick: () => {
            archive(chat);
            chat.sessionId = null;
            chat.turns = [];
            store.save();
            show(threadId, run);
          },
        })
      : null;

    add(body, 
      card(
        { title: "Knowledge base", iconName: "database", className: "card-slim" },
        h("p", { class: "muted kb-topic" }, run.topic),
        kbMessages,
        h("div", { class: "row" }, ingest),
      ),
    );

    // --- conversation
    const turns = h("div", { class: "turns" });
    for (const turn of chat.turns) add(turns, ...turnNodes(turn, sources));
    if (!chat.turns.length) {
      add(turns, h("p", { class: "turns-empty faint" }, "No questions yet. Ask something the report covers."));
    }

    const messages = h("div", { class: "stack" });
    const input = h("input", {
      type: "text",
      name: "question",
      maxlength: QUESTION_MAX,
      placeholder: "Ask about the report",
      autocomplete: "off",
      "aria-label": "Ask about the report",
    });
    const send = button("Send", { variant: "primary", iconName: "send", type: "submit" });

    const form = h(
      "form",
      {
        class: "chat-form",
        onsubmit: async (event) => {
          event.preventDefault();
          const question = input.value.trim();
          if (!question) return;
          clear(messages);
          const empty = turns.querySelector(".turns-empty");
          if (empty) empty.remove();
          const pending = [
            bubble("user", h("p", {}, question)),
            bubble("assistant", loading("Searching the report and writing an answer…")),
          ];
          add(turns, ...pending);
          pending[1].scrollIntoView({ block: "nearest" });
          input.disabled = true;
          try {
            const reply = await withBusy(send, "Sending…", () => api.chat(threadId, question, chat.sessionId));
            chat.sessionId = reply.session_id;
            chat.turns.push(reply);
            // It answered, so some version is in the knowledge base.
            if (chat.ingestedVersion === null) chat.ingestedVersion = UNKNOWN;
            store.save();
            if (context.alive) show(threadId, run);
          } catch (error) {
            for (const node of pending) node.remove();
            input.disabled = false;
            if (!context.alive) return;
            if (error.code === "NOT_INGESTED") {
              // Whatever this page added is gone (e.g. the knowledge base was reset):
              // show "add", not "add again".
              chat.ingestedVersion = null;
              store.save();
              show(threadId, run, {
                kind: "warning",
                text: "The knowledge base doesn't hold this report. Add it with the button above, then ask again.",
              });
            } else if (error.code === "REINGEST_REQUIRED") {
              add(messages, 
                alertBox(
                  "warning",
                  "The knowledge base was built with another embeddings model. " +
                    "Add the report again with the button above, then ask again.",
                ),
              );
            } else if (error.code === "SESSION_CONFLICT") {
              chat.sessionId = null;
              store.save();
              add(messages, 
                alertBox("warning", "That conversation belonged to another report, so a new one was started. Ask again."),
              );
            } else {
              add(messages, alertBox("error", error.message));
            }
          }
        },
      },
      input,
      send,
    );

    add(body, 
      card({ title: "Conversation", iconName: "chat", actions: newChat, className: "chat-card" }, turns, messages, form),
    );
    if (chat.history.length) {
      add(body, historyCard(chat, (index) => {
        // Reopen an earlier conversation; the one on screen is kept in the history.
        const [picked] = chat.history.splice(index, 1);
        archive(chat);
        chat.sessionId = picked.sessionId;
        chat.turns = picked.turns;
        store.save();
        show(threadId, run);
      }, (index) => {
        chat.history.splice(index, 1);
        store.save();
        show(threadId, run);
      }));
    }
    if (chat.turns.length) turns.lastElementChild.scrollIntoView({ block: "nearest" });
    input.focus({ preventScroll: true });
  }

  load(openRunId());
}

// ---------------------------------------------------------------------- pieces

/** Move the conversation on screen (if it has any questions) to the top of the history. */
function archive(chat) {
  if (!chat.turns.length) return;
  chat.history.unshift({ sessionId: chat.sessionId, turns: chat.turns, at: Date.now() });
}

/** Earlier conversations about this report: reopen one to read it or carry on, or delete it. */
function historyCard(chat, onOpen, onDelete) {
  const items = chat.history.map((past, index) => {
    const first = past.turns[0].question;
    const when = new Date(past.at).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
    return h(
      "li",
      { class: "history-item" },
      h(
        "button",
        { type: "button", class: "history-open", onclick: () => onOpen(index), title: "Reopen this conversation" },
        h("span", { class: "history-title" }, first),
        h("span", { class: "history-meta faint" }, `${past.turns.length} question${past.turns.length === 1 ? "" : "s"} · ${when}`),
      ),
      h(
        "button",
        {
          type: "button",
          class: "icon-btn",
          title: "Delete this conversation",
          "aria-label": "Delete this conversation",
          onclick: () => onDelete(index),
        },
        icon("close"),
      ),
    );
  });
  return card({ title: "Previous conversations", iconName: "chat", className: "card-slim" }, h("ul", { class: "history-list" }, items));
}

function bubble(role, ...content) {
  return h(
    "div",
    { class: `turn turn-${role}`, dataset: { role } },
    h("div", { class: "turn-avatar" }, icon(role === "user" ? "user" : "book")),
    h("div", { class: "turn-body" }, ...content),
  );
}

/** One citation: its number, the report section as a chip, and the sources as links. */
function citationChip(citation, sources) {
  const links = citation.source_ids.map((sourceId, index) => {
    const source = sources[sourceId];
    // If the report no longer holds the source, fall back to the citation's own URL.
    return source
      ? externalLink(source.url, source.title, { class: "citation-source" })
      : externalLink(citation.source_urls[index], sourceId, { class: "citation-source" });
  });
  return h(
    "li",
    { class: "citation" },
    h("span", { class: "citation-number" }, `[${citation.number}]`),
    h("span", { class: "chip chip-section" }, citation.section_title),
    links.map((link) => [h("span", { class: "faint" }, "·"), link]),
  );
}

function turnNodes(reply, sources) {
  const paragraphs = reply.answer.split("\n").filter((line) => line.trim());
  const rewritten = reply.standalone_question.trim() !== reply.question.trim();
  return [
    bubble("user", h("p", {}, reply.question)),
    bubble(
      "assistant",
      paragraphs.map((text) => h("p", {}, text)),
      reply.status === "not_found"
        ? h("p", { class: "turn-note faint" }, NOT_FOUND_NOTES[reply.reason] || "The report doesn't cover that.")
        : null,
      reply.citations.length
        ? h("ul", { class: "citations" }, reply.citations.map((citation) => citationChip(citation, sources)))
        : null,
      rewritten ? h("p", { class: "turn-note faint" }, `Understood as: ${reply.standalone_question}`) : null,
    ),
  ];
}
