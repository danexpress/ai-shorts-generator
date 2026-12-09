/* Ops screen: clips in each stage, today's spend against the caps, estimated vs actual
   earnings, the factory process's heartbeat and alerts. State lives in the controller. */
(function (root) {
  "use strict";
  const h = (...args) => root.React.createElement(...args);
  const money = (n) => (n == null ? "—" : "$" + Number(n).toFixed(2));
  const when = (ms) => (ms ? new Date(ms).toLocaleString() : "—");
  const ago = (ms) => {
    if (!ms) return "never";
    const minutes = Math.round((Date.now() - ms) / 60000);
    return minutes < 1 ? "just now" : minutes < 90 ? `${minutes} min ago` : `${Math.round(minutes / 60)} h ago`;
  };

  function Ops({ v }) {
    const o = v.ops,
      data = o.data;
    return h(
      "div",
      { className: "narrow stack" },
      h(
        "header",
        { className: "row between wrap" },
        h("h1", { id: "page-title", tabIndex: -1 }, "Ops"),
        h("button", { className: "btn sm", disabled: o.loading, onClick: v.loadOps }, "Refresh"),
      ),
      o.error && h("div", { className: "error-box", role: "alert" }, o.error),
      o.loading && !data && h("p", { role: "status" }, "Loading…"),
      data && h(Runner, { data }),
      data && h(Stages, { data }),
      data && h(Budget, { v }),
      data && h(Earnings, { data }),
      data && h(Alerts, { data }),
    );
  }

  function Runner({ data }) {
    const r = data.runner;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Factory process"),
      !r
        ? h("p", { className: "muted" }, "`make factory` hasn't run yet. Start it in the evening; it stops at 07:00 with the review queue ready.")
        : h(
            "p",
            { role: "status" },
            r.running ? "Running" : "Not running",
            ` · last pass ${ago(r.last_pass_at)} · ${r.passes} pass(es) since ${when(r.started_at)}`,
            r.stop_at ? ` · stops ${when(r.stop_at)}` : "",
            r.last_error ? ` · last error: ${r.last_error}` : "",
          ),
    );
  }

  function Stages({ data }) {
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Clips in each stage"),
      h(
        "ol",
        { className: "row wrap", style: { listStyle: "none", padding: 0, gap: "8px" } },
        data.stages.map((s) =>
          h("li", { key: s.key, className: "panel pad", style: { minWidth: "9em" } }, h("strong", { style: { fontSize: "1.4em", display: "block" } }, s.count), h("span", { className: "small" }, s.label)),
        ),
      ),
    );
  }

  function Budget({ v }) {
    const o = v.ops,
      b = o.data.budget;
    const line = (label, x) =>
      h(
        "p",
        { key: label },
        `${label}: ${money(x.spent_usd)} of ${money(x.cap_usd)} today (UTC)`,
        x.open && h("strong", { className: "badge" }, " cap reached — paused until tomorrow"),
      );
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Today's spend"),
      line("AI (mining)", b.ai),
      line("GPU (paid renders)", b.gpu),
      b.smart_edit &&
        h(
          "p",
          { className: "small" },
          `Smart Edit today: ${b.smart_edit.stock_calls} of ${b.smart_edit.stock_cap} stock searches, ` +
            `${b.smart_edit.images} of ${b.smart_edit.images_cap} AI images (${money(b.smart_edit.image_usd)} of ${money(b.smart_edit.image_usd_cap)}).`,
        ),
      b.renders_paused_until &&
        h(
          "div",
          { className: "row between wrap", role: "alert" },
          h("span", null, `Renders paused after repeated failures until ${when(b.renders_paused_until)}.`),
          h("button", { className: "btn sm", disabled: o.busy, onClick: v.resumeRenders }, "Resume now"),
        ),
      h(
        "div",
        { className: "row wrap" },
        h("label", null, "AI cap $", h("input", { type: "number", min: 0, step: "any", value: o.aiCap, onChange: (e) => v.setOpsCap("aiCap", e.target.value) })),
        h("label", null, "GPU cap $", h("input", { type: "number", min: 0, step: "any", value: o.gpuCap, onChange: (e) => v.setOpsCap("gpuCap", e.target.value) })),
        h("button", { className: "btn sm", disabled: o.busy, onClick: v.saveCaps }, "Save caps"),
      ),
      h("p", { className: "small muted" }, "At a cap, no new footage is mined (AI) or no paid render starts (GPU) until the next UTC day; work already running finishes. Leave a field empty to use the server default."),
      o.data.cost_days.length > 0 &&
        h("ul", { className: "small" }, o.data.cost_days.map((d) => h("li", { key: d.day + d.kind }, `${d.day} ${d.kind.toUpperCase()}: ${money(d.amount_usd)}`))),
    );
  }

  function Earnings({ data }) {
    const e = data.earnings;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, `Earnings, last ${e.days} days`),
      h(
        "p",
        null,
        `Estimated ${money(e.total.estimated_usd)} · paid ${money(e.total.paid_usd)}`,
        e.total.paid_vs_estimate != null ? ` · paid posts earned ${Math.round(e.total.paid_vs_estimate * 100)}% of their estimate` : "",
      ),
      e.campaigns.length > 0 &&
        h(
          "table",
          { className: "small" },
          h("thead", null, h("tr", null, ["Campaign", "Posts", "Estimated", "Paid", "Estimate for paid posts"].map((t) => h("th", { key: t }, t)))),
          h(
            "tbody",
            null,
            e.campaigns.map((c) =>
              h("tr", { key: c.campaign_id }, h("td", null, c.campaign_name), h("td", null, c.posts), h("td", null, money(c.estimated_usd)), h("td", null, money(c.paid_usd)), h("td", null, money(c.estimated_for_paid_usd))),
            ),
          ),
        ),
    );
  }

  function Alerts({ data }) {
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Alerts, last 7 days"),
      !data.alerts.length && h("p", { className: "muted" }, "Nothing has gone wrong."),
      h(
        "ul",
        { className: "small" },
        data.alerts.map((a) => h("li", { key: a.id, className: a.resolved ? "muted" : "" }, `${when(a.created_at)} — ${a.message}` + (a.resolved ? " (resolved)" : ""))),
      ),
    );
  }

  root.ShortsOpsUI = { Ops };
})(window);
