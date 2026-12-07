/* Report screen: earnings per hour, approval rates, what gets views, timer and views entry.
   All network/state operations stay in the page controller. */
(function (root) {
  "use strict";
  const h = (...args) => root.React.createElement(...args);
  const LABELS = { hook_type: "Hook type", length: "Length", caption_style: "Caption style", platform: "Platform", post_hour: "Posting time" };
  const money = (n) => (n == null ? "—" : "$" + Number(n).toLocaleString(undefined, { maximumFractionDigits: 2 }));
  const pct = (n) => (n == null ? "—" : Math.round(n * 100) + "%");

  function Report({ v }) {
    const r = v.report,
      data = r.data,
      campaigns = v.campaigns.list || [];
    return h(
      "div",
      { className: "narrow stack" },
      h(
        "header",
        { className: "row between wrap" },
        h("h1", { id: "page-title", tabIndex: -1 }, "Report"),
        h(
          "select",
          { value: r.days, "aria-label": "Period", onChange: (e) => v.setReportDays(e.target.value) },
          [7, 14, 30, 90].map((d) => h("option", { key: d, value: d }, `Last ${d} days`)),
        ),
      ),
      r.error && h("div", { className: "error-box", role: "alert" }, r.error),
      r.loading && !data && h("p", { role: "status" }, "Loading the report…"),
      h(
        "section",
        { className: "panel pad stack" },
        h("h2", null, "Time tracking"),
        data && data.timer
          ? h(
              "div",
              { className: "row between" },
              h("span", { role: "status" }, `Timing ${data.timer.campaign_name} since ${new Date(data.timer.started_at).toLocaleTimeString()}`),
              h("button", { className: "btn", disabled: r.busy, onClick: v.stopTimer }, "Stop"),
            )
          : h(
              "div",
              { className: "row" },
              h(
                "select",
                { value: r.timerCampaign, "aria-label": "Campaign to time", onChange: (e) => v.setTimerCampaign(e.target.value) },
                h("option", { value: "" }, "Campaign…"),
                campaigns.map((c) => h("option", { key: c.id, value: c.id }, c.name)),
              ),
              h("button", { className: "btn primary", disabled: r.busy || !r.timerCampaign, onClick: v.startTimer }, "Start"),
            ),
      ),
      data && h(Campaigns, { v }),
      data && data.guidance.length > 0 &&
        h(
          "section",
          { className: "panel pad stack" },
          h("h2", null, "What mining now favours"),
          h("ul", { className: "small" }, data.guidance.map((g, i) => h("li", { key: i }, g))),
        ),
      data && h(Breakdowns, { v }),
      data && h(Posts, { v }),
    );
  }

  function Campaigns({ v }) {
    const r = v.report,
      data = r.data;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Earnings per hour"),
      h(
        "div",
        { className: "row wrap" },
        h("span", { className: "small" }, "Deprioritise campaigns earning under $"),
        h("input", { type: "number", min: 0, step: "any", value: r.threshold, "aria-label": "Earnings per hour threshold", onChange: (e) => v.setThreshold(e.target.value) }),
        h("span", { className: "small" }, "an hour"),
        h("button", { className: "btn sm", disabled: r.busy, onClick: v.saveThreshold }, "Save"),
      ),
      h(
        "table",
        { className: "small" },
        h("thead", null, h("tr", null, ["Campaign", "Hours", "Posts", "Views", "Earned", "Per hour", "Review approval", "Submission approval"].map((t) => h("th", { key: t }, t)))),
        h(
          "tbody",
          null,
          data.campaigns.map((c) =>
            h(
              "tr",
              { key: c.campaign_id },
              h("td", null, c.campaign_name, c.deprioritised && h("span", { className: "badge small" }, " deprioritised")),
              h("td", null, c.hours.toFixed(1)),
              h("td", null, c.posts),
              h("td", null, c.views.toLocaleString()),
              h("td", null, c.paid_usd != null ? `${money(c.paid_usd)} paid` : `${money(c.estimated_usd)} est.`),
              h("td", null, money(c.earnings_per_hour)),
              h("td", null, pct(c.review_approval_rate)),
              h("td", null, pct(c.submission_approval_rate)),
            ),
          ),
        ),
      ),
      h("p", { className: "small muted" }, `Review approval overall: ${pct(data.review_approval_rate)}. Estimates use the campaign's minimum views, CPM and per-clip cap; entered payouts replace them.`),
      data.rejection_reasons.length > 0 && h("p", { className: "small" }, "Rejected for: " + data.rejection_reasons.map((x) => `${x.label} (${x.count})`).join(", ")),
    );
  }

  function Breakdowns({ v }) {
    const data = v.report.data;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "What gets views"),
      Object.entries(data.breakdowns).map(([dimension, rows]) =>
        rows.length > 0 &&
        h(
          "div",
          { key: dimension },
          h("h3", null, LABELS[dimension] || dimension),
          h(
            "ul",
            { className: "small" },
            rows.map((row) => h("li", { key: row.value }, `${row.value}: ${row.avg_views.toLocaleString()} avg views over ${row.posts} post(s)` + (row.lift != null ? ` (${row.lift}×)` : ""))),
          ),
        ),
      ),
    );
  }

  function Posts({ v }) {
    const r = v.report,
      posts = r.data.posts;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Posts"),
      h("p", { className: "small muted" }, "Views from connected accounts are read every 6 hours where enabled; type them in for the rest."),
      !posts.length && h("p", { className: "muted" }, "No live posts in this period."),
      posts.map((p) =>
        h(
          "div",
          { key: p.submission_id, className: "row between wrap" },
          h(
            "span",
            null,
            h("strong", null, p.campaign_name),
            ` · ${p.platform} · ${p.views == null ? "no views yet" : p.views.toLocaleString() + " views"} · ${money(p.estimated)} est.` + (p.retention != null ? ` · ${p.retention}% watched` : "") + ` · ${p.status}`,
          ),
          h(
            "span",
            { className: "row" },
            h("a", { href: p.live_url, target: "_blank", rel: "noopener noreferrer" }, "Open"),
            h("input", { type: "number", min: 0, placeholder: "Views", "aria-label": "Views", value: r.views[p.submission_id] ?? "", onChange: (e) => v.setViews(p.submission_id, e.target.value) }),
            h("button", { className: "btn sm", disabled: r.busy || r.views[p.submission_id] === undefined || r.views[p.submission_id] === "", onClick: () => v.saveViews(p.submission_id) }, "Save"),
          ),
        ),
      ),
    );
  }

  root.ShortsReportUI = { Report };
})(window);
