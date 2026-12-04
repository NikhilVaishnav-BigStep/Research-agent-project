// Analysis page: run the analysis of a finished report and show sentiment badges,
// recommendation cards and per-source sentiment.
//
// The run is the one open on the Report page (`reportThreadId`) or followed on the
// Research page (`threadId`); paste another ID to analyse an earlier run. This page
// reads those keys but never writes them. The analysis is stored by the API: opening
// the page shows the last result (GET /analysis/{id}) without spending LLM calls, and
// warns when the report has changed since; "Run the analysis" (POST) redoes it.

import { api } from "../api.js";
import { add, clear, externalLink, fill, h, icon } from "../dom.js";
import { outcome } from "../run.js";
import { store } from "../store.js";
import { alertBox, button, card, emptyState, loading, notes, pageHead, runIdForm, sentimentBadge, withBusy } from "../ui.js";

const RECOMMENDATIONS = [
  ["takeaways", "Key takeaways", "bulb"],
  ["opportunities", "Opportunities", "trend"],
  ["risks", "Risks", "shield"],
  ["next_steps", "Suggested next steps", "steps"],
];
const LABELS = ["positive", "neutral", "negative"];

export function renderAnalysis(root, context) {
  const body = h("div", { class: "stack" });
  const startId = store.get("reportThreadId") || store.get("threadId", "");

  add(root, 
    pageHead(
      "Step 3",
      "Analysis",
      "Sentiment per section and per source, and recommendations that name the sections they rest on.",
    ),
    card(
      { className: "card-slim" },
      runIdForm({
        value: startId,
        help: "Filled in from the Report or Research page. Paste an ID to analyse an earlier run.",
        onOpen: (id) => load(id),
      }),
    ),
    body,
  );

  async function load(threadId) {
    if (!threadId) {
      fill(body, 
        emptyState(
          "analysis",
          "Nothing to analyse yet",
          "Sentiment and recommendations for a finished report appear here. " +
            "Start a run on the Research page first, or paste a run ID.",
          h("a", { class: "btn btn-primary", href: "#/research" }, "Go to Research"),
        ),
      );
      return;
    }
    fill(body, loading("Loading…"));
    let analysis;
    try {
      const run = await api.getRun(threadId);
      if (!context.alive) return;
      if (outcome(run) !== "ready") {
        fill(body, 
          alertBox(
            "info",
            "The analysis needs a finished report with verified sections. Follow the run on the Research page.",
          ),
        );
        return;
      }
      analysis = await api.getAnalysis(threadId);
    } catch (error) {
      if (context.alive) fill(body, alertBox("error", error.message));
      return;
    }
    if (context.alive) show(threadId, analysis);
  }

  function show(threadId, analysis) {
    clear(body);
    const messages = h("div", { class: "stack" });
    const fresh = analysis !== null && !analysis.stale;

    if (analysis === null) {
      add(messages, alertBox("info", "This report hasn't been analysed yet."));
    } else if (analysis.stale) {
      add(messages, 
        alertBox(
          "warning",
          "The report has changed since this analysis (e.g. after a change request). Run it again to update it.",
        ),
      );
    }

    const run = button(analysis !== null ? "Run the analysis again" : "Run the analysis", {
      variant: fresh ? "secondary" : "primary",
      iconName: fresh ? "refresh" : "analysis",
      onclick: async () => {
        const note = loading(
          "Analysing: sentiment per section and per source, then recommendations. This can take a few " +
            "minutes; the first run also downloads the sentiment model.",
        );
        add(messages, note);
        try {
          const result = await withBusy(run, "Analysing…", () => api.analyse(threadId));
          if (context.alive) show(threadId, result);
        } catch (error) {
          note.remove();
          if (context.alive) add(messages, alertBox("error", error.message));
        }
      },
    });

    add(body, messages, h("div", { class: "row" }, run));
    if (analysis === null) return;

    const titles = new Map(analysis.report.sections.map((section) => [section.id, section.title]));
    add(body, 
      overallCard(analysis),
      sectionsCard(analysis, titles),
      recommendationsBlock(analysis, titles),
      sourcesCard(analysis),
      notes("Analysis notes", analysis.errors),
    );
  }

  load(startId);
}

// ---------------------------------------------------------------------- pieces

function overallCard(analysis) {
  const overall = analysis.overall_sentiment;
  return card(
    { title: "Overall sentiment", iconName: "analysis", className: "overall" },
    overall
      ? h(
          "div",
          { class: "overall-body" },
          sentimentBadge(overall.label, { large: true }),
          h("p", { class: "muted" }, overall.justification),
        )
      : h("p", { class: "faint" }, "Not available: not every section got a sentiment (see the analysis notes)."),
  );
}

/** One horizontal bar split by label; `values` maps label -> number. */
function splitBar(values, { title }) {
  const total = LABELS.reduce((sum, label) => sum + (values[label] || 0), 0);
  const bar = h("div", { class: "split-bar", role: "img", "aria-label": title });
  for (const label of LABELS) {
    const share = total ? (values[label] || 0) / total : 0;
    if (!share) continue;
    const part = h("span", { class: `split-part split-${label}`, title: `${label}: ${Math.round(share * 100)}%` });
    part.style.width = `${share * 100}%`;
    add(bar, part);
  }
  return bar;
}

function sectionsCard(analysis, titles) {
  const counts = { positive: 0, neutral: 0, negative: 0 };
  for (const sentiment of analysis.section_sentiments) counts[sentiment.label] += 1;
  const total = analysis.section_sentiments.length;

  return card(
    { title: "Sentiment per section", iconName: "outline" },
    total
      ? h(
          "div",
          { class: "distribution" },
          splitBar(counts, {
            title: `Sections: ${counts.positive} positive, ${counts.neutral} neutral, ${counts.negative} negative`,
          }),
          h(
            "ul",
            { class: "legend" },
            LABELS.map((label) =>
              h("li", {}, h("span", { class: `legend-dot split-${label}` }), `${counts[label]} ${label}`),
            ),
          ),
        )
      : h("p", { class: "faint" }, "No section got a sentiment."),
    h(
      "ul",
      { class: "sentiment-list" },
      analysis.section_sentiments.map((sentiment) =>
        h(
          "li",
          { class: "sentiment-row" },
          h(
            "div",
            { class: "sentiment-row-head" },
            h("h3", {}, titles.get(sentiment.section_id) || sentiment.section_id),
            sentimentBadge(sentiment.label),
          ),
          h("p", { class: "muted" }, sentiment.justification),
        ),
      ),
    ),
  );
}

function recommendationsBlock(analysis, titles) {
  const recommendations = analysis.recommendations;
  const cards = recommendations
    ? RECOMMENDATIONS.filter(([key]) => recommendations[key] && recommendations[key].length)
    : [];
  return h(
    "section",
    { class: "stack" },
    h("h2", { class: "block-title" }, "Recommendations"),
    cards.length
      ? h(
          "div",
          { class: "rec-grid" },
          cards.map(([key, heading, iconName]) =>
            h(
              "article",
              { class: `card rec-card rec-${key}` },
              h("h3", { class: "rec-title" }, h("span", { class: "rec-icon" }, icon(iconName)), heading),
              h(
                "ul",
                { class: "rec-list" },
                recommendations[key].map((item) =>
                  h(
                    "li",
                    {},
                    h("p", {}, item.text),
                    h(
                      "p",
                      { class: "rec-based faint" },
                      "Based on: ",
                      item.section_ids.map((id) => h("span", { class: "chip chip-small" }, titles.get(id) || id)),
                    ),
                  ),
                ),
              ),
            ),
          ),
        )
      : h("p", { class: "faint" }, "No recommendations."),
  );
}

/** Cited sources in first-citation order, numbered like the report's reference list. */
function referenceNumbers(report) {
  const numbers = new Map();
  for (const section of report.sections) {
    for (const claim of section.claims) {
      for (const id of claim.source_ids) {
        if (!numbers.has(id)) numbers.set(id, numbers.size + 1);
      }
    }
  }
  return numbers;
}

function sourcesCard(analysis) {
  if (!analysis.source_sentiments.length) return null;
  const numbers = referenceNumbers(analysis.report);
  const score = (value) => value.toFixed(2);

  return card(
    { title: "Sentiment per source", iconName: "book" },
    h(
      "p",
      { class: "faint" },
      "Each cited source's text, classified by a local sentiment model and averaged over its passages. " +
        "The model was trained on tweets, so on factual articles “neutral” often means “factual”; " +
        "the scores show how close the other labels came.",
    ),
    h(
      "ul",
      { class: "source-list" },
      analysis.source_sentiments.map((result) => {
        const source = analysis.report.sources[result.source_id];
        const scores = result.scores;
        return h(
          "li",
          { class: "source-row" },
          h(
            "div",
            { class: "source-head" },
            h(
              "div",
              { class: "source-title" },
              h("span", { class: "source-number" }, `${numbers.get(result.source_id) || "–"}.`),
              source ? externalLink(source.url, source.title) : result.source_id,
            ),
            sentimentBadge(result.label),
          ),
          splitBar(scores, {
            title: `positive ${score(scores.positive)}, neutral ${score(scores.neutral)}, negative ${score(scores.negative)}`,
          }),
          h(
            "p",
            { class: "faint" },
            `positive ${score(scores.positive)} · neutral ${score(scores.neutral)} · negative ${score(scores.negative)}` +
              ` · ${result.passages} passage${result.passages === 1 ? "" : "s"}`,
          ),
        );
      }),
    ),
  );
}
