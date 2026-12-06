// Evaluation page: the results of the evaluation runs (GET /evaluation reads the CSV files
// the eval runner, eval/run.py, writes to eval/results/), what is measured and how to run it.
// The page never starts an evaluation: it spends LLM quota and takes a long time, so that
// stays a command-line job. "Refresh" re-reads the files, e.g. while a run is still going.

import { api } from "../api.js";
import { add, fill, h } from "../dom.js";
import { alertBox, button, card, loading, pageHead, withBusy } from "../ui.js";

const METRICS = [
  ["Citation validity", "Report", "Cited URLs exist and support the claim (HTTP check + LLM judge)."],
  ["Groundedness", "Report", "Share of claims backed by their cited passages; hallucination rate = 1 − score."],
  ["Coverage", "Report", "Share of the topic's expected aspects the report covers (LLM judge)."],
  ["Source diversity", "Report", "Spread of cited domains; flags one site supplying over 40%."],
  ["Structure & readability", "Report", "Clarity, organisation and flow, 1–5 (LLM judge)."],
  ["Faithfulness, relevancy, context precision / recall", "Chatbot", "RAGAS scores on each topic's chat questions."],
  ["Refusal accuracy", "Chatbot", "Says “I don't know” to unanswerable questions, and only to those."],
  ["Latency, tokens, cost, calls", "System", "Read from LangSmith traces, per run."],
];

const LABELS = {
  citation_validity: "Citation validity",
  groundedness: "Groundedness",
  hallucination_rate: "Hallucination rate",
  coverage: "Coverage",
  source_diversity: "Source diversity",
  structure: "Structure (1–5)",
  faithfulness: "Faithfulness",
  answer_relevancy: "Answer relevancy",
  context_precision: "Context precision",
  context_recall: "Context recall",
  correct_refusal_rate: "Correct refusals",
  false_refusal_rate: "False refusals",
  latency_s: "Latency per run (s)",
  total_tokens: "Total tokens",
  cost_usd: "Estimated cost (USD)",
};
const REPORT_COLUMNS = ["citation_validity", "groundedness", "hallucination_rate", "coverage", "source_diversity", "structure"];
const VERSION_TITLES = { "with-verify": "With verify", "without-verify": "Without verify" };

/** A metric value for display: scores to 2 places, tokens as whole numbers, none as a dash. */
function format(name, value) {
  if (value === undefined || value === null) return "–";
  if (name === "total_tokens") return Math.round(value).toLocaleString();
  if (name === "cost_usd") return value.toFixed(4);
  if (name === "latency_s") return value.toFixed(1);
  return value.toFixed(2);
}

function table(headers, rows) {
  return h(
    "div",
    { class: "table-wrap" },
    h(
      "table",
      { class: "table" },
      h("thead", {}, h("tr", {}, headers.map((text) => h("th", {}, text)))),
      h("tbody", {}, rows),
    ),
  );
}

function statusChip(topic) {
  const ok = topic.status === "ok";
  return h("span", { class: `chip chip-small ${ok ? "chip-section" : ""}`.trim(), title: topic.error || "" }, ok ? "ok" : "failed");
}

/** Version A against version B: means over the topics both have, and which one is better. */
function comparisonCard(comparison) {
  const rows = comparison.metrics
    .filter((m) => m.mean_a !== null || m.mean_b !== null)
    .map((m) => {
      const winner = m.winner === "a" ? "With verify" : m.winner === "b" ? "Without verify" : m.winner === "tie" ? "Tie" : "–";
      return h(
        "tr",
        {},
        h("td", {}, h("strong", {}, LABELS[m.name] || m.label)),
        h("td", {}, format(m.name, m.mean_a)),
        h("td", {}, format(m.name, m.mean_b)),
        h("td", {}, winner),
        h("td", { class: "muted" }, m.winner === null ? "" : `${m.wins_a} – ${m.wins_b} of ${m.topics} topics`),
      );
    });
  return card(
    { title: "With verify vs without verify", iconName: "evaluation" },
    h("p", { class: "muted" }, `Means over the ${comparison.topics.length} topics both versions completed.`),
    table(["Metric", "With verify", "Without verify", "Better", "Topic wins"], rows),
  );
}

/** One version's topics with their report-quality scores, and the means. */
function versionCard(version) {
  const title = VERSION_TITLES[version.name] || version.name;
  if (!version.topics.length) {
    return card(
      { title, iconName: "evaluation" },
      h("p", { class: "muted" }, "No results yet. Run: ", h("code", {}, `uv run python -m eval.run --version ${version.name}`)),
    );
  }
  const rows = version.topics.map((t) =>
    h(
      "tr",
      {},
      h("td", {}, h("strong", {}, t.topic || t.topic_id), t.error ? h("div", { class: "faint" }, t.error.slice(0, 140)) : null),
      h("td", {}, statusChip(t)),
      ...REPORT_COLUMNS.map((name) => h("td", {}, format(name, t.metrics[name]))),
    ),
  );
  rows.push(
    h(
      "tr",
      {},
      h("td", {}, h("strong", {}, "Mean of ok topics")),
      h("td", {}),
      ...REPORT_COLUMNS.map((name) => h("td", {}, h("strong", {}, format(name, version.means[name])))),
    ),
  );
  const failed = version.topics.filter((t) => t.status !== "ok").length;
  const count = version.topics.length;
  return card(
    { title: `${title}: per topic`, iconName: "evaluation" },
    h(
      "p",
      { class: "muted" },
      `${count} topic${count === 1 ? "" : "s"} so far${failed ? `, ${failed} failed` : ""}. Source: `,
      h("code", {}, version.file),
    ),
    table(["Topic", "Status", ...REPORT_COLUMNS.map((c) => LABELS[c])], rows),
  );
}

/** Chatbot and system means per version, for the metrics that have values. */
function otherMetricsCard(versions) {
  const names = Object.keys(LABELS).filter(
    (n) => !REPORT_COLUMNS.includes(n) && versions.some((v) => v.means[n] !== undefined),
  );
  if (!names.length) return null;
  const rows = names.map((n) =>
    h("tr", {}, h("td", {}, h("strong", {}, LABELS[n])), ...versions.map((v) => h("td", {}, format(n, v.means[n])))),
  );
  return card(
    { title: "Chatbot and system metrics", iconName: "evaluation" },
    h(
      "p",
      { class: "muted" },
      "Means over each version's ok topics. A dash means the metric was not recorded (for example, LangSmith tracing was off).",
    ),
    table(["Metric", ...versions.map((v) => VERSION_TITLES[v.name] || v.name)], rows),
  );
}

function reportCard(markdown) {
  return card(
    { title: "Saved comparison report", iconName: "evaluation" },
    h("p", { class: "muted" }, "The same report is saved as ", h("code", {}, "eval/results/comparison.md"), "."),
    h("pre", { class: "code-block" }, h("code", {}, markdown)),
  );
}

function showResults(target, data) {
  const cards = [];
  if (!data.versions.some((v) => v.topics.length)) {
    cards.push(
      alertBox(
        "info",
        "No evaluation results yet. Run the commands at the bottom of this page, then press Refresh: results appear here as each topic finishes.",
      ),
    );
  } else {
    cards.push(
      data.comparison
        ? comparisonCard(data.comparison)
        : alertBox("info", "The comparison appears once both versions have a finished topic in common."),
    );
    data.versions.forEach((v) => cards.push(versionCard(v)));
    const other = otherMetricsCard(data.versions);
    if (other) cards.push(other);
    if (data.report_markdown) cards.push(reportCard(data.report_markdown));
  }
  fill(target, ...cards);
}

export function renderEvaluation(root, context) {
  const results = h("div", { class: "stack" }, loading("Loading results…"));

  async function load() {
    try {
      const data = await api.getEvaluation();
      if (context.alive) showResults(results, data);
    } catch (error) {
      if (context.alive) fill(results, alertBox("error", error.message));
    }
  }

  const refresh = button("Refresh", { variant: "secondary" });
  refresh.addEventListener("click", () => withBusy(refresh, "Reading…", load));
  load();

  add(root,
    pageHead(
      "Step 5",
      "Evaluation",
      "The system is scored on a fixed set of test topics, and two versions are compared: with and without the verify step.",
    ),
    h("div", { class: "row" }, refresh),
    results,
    card(
      { title: "What is measured", iconName: "evaluation" },
      h(
        "div",
        { class: "table-wrap" },
        h(
          "table",
          { class: "table" },
          h("thead", {}, h("tr", {}, h("th", {}, "Metric"), h("th", {}, "Scope"), h("th", {}, "How"))),
          h(
            "tbody",
            {},
            METRICS.map(([metric, scope, how]) =>
              h(
                "tr",
                {},
                h("td", {}, h("strong", {}, metric)),
                h("td", {}, h("span", { class: `chip chip-small scope-${scope.toLowerCase()}` }, scope)),
                h("td", { class: "muted" }, how),
              ),
            ),
          ),
        ),
      ),
    ),
    card(
      { title: "Run it", iconName: "steps" },
      h("p", { class: "muted" }, "One command runs every test topic through one version and appends a row per topic:"),
      h(
        "pre",
        { class: "code-block" },
        h(
          "code",
          {},
          "uv sync --group eval                                # once: RAGAS, for the chatbot metrics\n" +
            "uv run python -m eval.run                           # with-verify    -> eval/results/with-verify.csv\n" +
            "uv run python -m eval.run --version without-verify  # without-verify -> eval/results/without-verify.csv",
        ),
      ),
      h(
        "p",
        { class: "faint" },
        "It spends LLM quota: a full research run plus the judge calls for every topic. " +
          "See the README's Evaluation section for the columns and the version comparison.",
      ),
    ),
  );
}
