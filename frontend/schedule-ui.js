/* Schedule screen: limits, planning, manual bundles, submissions, budgets, digest.
   All network/state operations stay in the page controller. */
(function (root) {
  "use strict";
  const h = (...args) => root.React.createElement(...args);
  const when = (ms) => new Date(ms).toLocaleString([], { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });

  function Schedule({ v }) {
    const s = v.schedule;
    return h(
      "div",
      { className: "narrow stack" },
      h(
        "header",
        null,
        h("h1", { id: "page-title", tabIndex: -1 }, "Schedule"),
        h("p", { className: "muted" }, "Approved clips go to accounts the brief allows, within each account's daily cap, spacing and window."),
      ),
      s.error && h("div", { className: "error-box", role: "alert" }, s.error),
      s.loading && !s.data && h("p", { role: "status" }, "Loading the schedule…"),
      s.data && h(Budgets, { v }),
      s.data && h(Plan, { v }),
      s.bundle && h(Bundle, { v }),
      s.data && h(Due, { v }),
      s.data && h(Ready, { v }),
      s.data && h(Upcoming, { v }),
      h(Limits, { v }),
      s.digest && h(DigestBox, { v }),
    );
  }

  function Budgets({ v }) {
    const s = v.schedule,
      campaigns = v.campaigns.list || [];
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Budgets"),
      s.data.budget_alerts.map((a) =>
        h("p", { key: a.campaign_id, className: "notice", role: "status" }, `${a.campaign_name}: $${a.remaining_usd.toLocaleString()} left${a.used_up ? " — used up, not scheduled" : " — running low, scheduled first"}`),
      ),
      campaigns.map((c) => {
        const form = s.budgets[c.id] || {};
        return h(
          "div",
          { key: c.id, className: "row wrap" },
          h("strong", null, c.name),
          h("input", { type: "number", step: "any", min: 0, placeholder: "Remaining $", "aria-label": `${c.name} remaining budget`, value: form.remaining ?? "", onChange: (e) => v.editBudget(c.id, { remaining: e.target.value }) }),
          h("input", { type: "number", step: "any", min: 0, placeholder: "Warn below $", "aria-label": `${c.name} warning level`, value: form.alertBelow ?? "", onChange: (e) => v.editBudget(c.id, { alertBelow: e.target.value }) }),
          h("button", { className: "btn sm", disabled: s.busy, onClick: () => v.saveBudget(c.id) }, "Save"),
        );
      }),
    );
  }

  function Plan({ v }) {
    const s = v.schedule,
      result = s.planResult;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Schedule approved clips"),
      h("p", { className: "small muted" }, `${s.data.approved_waiting} approved clip(s) waiting. Low-budget campaigns get the first slots. Every slot passes the brief, duplicate and repost checks first.`),
      h(
        "div",
        { className: "row" },
        h(
          "select",
          { value: s.horizonDays, "aria-label": "How far ahead", onChange: (e) => v.setHorizon(e.target.value) },
          [1, 3, 7, 14].map((d) => h("option", { key: d, value: d }, `Next ${d} day${d > 1 ? "s" : ""}`)),
        ),
        h("button", { className: "btn primary", disabled: s.busy || !s.data.approved_waiting, onClick: v.planSchedule }, s.busy ? "Working…" : "Schedule"),
      ),
      result &&
        h(
          "div",
          { className: "stack", role: "status" },
          h("strong", null, `${result.scheduled.length} scheduled, ${result.skipped.length} not scheduled`),
          result.skipped.map((k) => h("p", { key: k.variant_id, className: "small" }, `“${k.hook}”: ${k.reason}`)),
        ),
    );
  }

  function Bundle({ v }) {
    const b = v.schedule.bundle,
      s = v.schedule;
    return h(
      "section",
      { className: "panel pad stack", "aria-label": "Manual post" },
      h("div", { className: "row between" }, h("h2", null, `Post by hand: ${b.slot.account_label}`), h("button", { className: "btn sm ghost", onClick: v.closeBundle }, "Close")),
      h("a", { className: "btn", href: b.downloadUrl, download: b.filename }, "Download MP4"),
      h("textarea", { rows: 5, readOnly: true, value: b.slot.caption, "aria-label": "Caption" }),
      h("button", { className: "btn sm", onClick: () => v.copyText(b.slot.caption) }, "Copy caption"),
      h("ol", { className: "small" }, b.checklist.map((item, i) => h("li", { key: i }, item))),
      h(
        "div",
        { className: "row wrap" },
        h("input", { type: "url", placeholder: "Live post link", "aria-label": "Live post link", value: s.liveUrls[b.slot.id] || "", onChange: (e) => v.setLiveUrl(b.slot.id, e.target.value) }),
        h("button", { className: "btn primary sm", disabled: s.busy || !(s.liveUrls[b.slot.id] || "").trim(), onClick: () => v.logLive(b.slot.id) }, "Log post"),
      ),
    );
  }

  function Due({ v }) {
    const due = v.schedule.data.bundles_due;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Post by hand in the next 24 hours"),
      !due.length && h("p", { className: "muted" }, "Nothing to post by hand."),
      due.map((slot) =>
        h(
          "div",
          { key: slot.id, className: "row between" },
          h("span", null, h("strong", null, when(slot.slot_at)), ` · ${slot.account_label} · ${slot.campaign_name}`, slot.note && h("span", { className: "small muted" }, ` · ${slot.note}`)),
          h("button", { className: "btn sm", onClick: () => v.openBundle(slot.id) }, "Open bundle"),
        ),
      ),
    );
  }

  function Ready({ v }) {
    const ready = v.schedule.data.ready_to_submit;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Ready to submit"),
      !ready.length && h("p", { className: "muted" }, "Nothing waiting to be submitted."),
      ready.map((sub) =>
        h(
          "div",
          { key: sub.id, className: "stack" },
          h("strong", null, sub.campaign_name),
          h(
            "div",
            { className: "row wrap" },
            h("a", { href: sub.live_url, target: "_blank", rel: "noopener noreferrer" }, sub.live_url),
            h("button", { className: "btn sm", onClick: () => v.copyText(sub.live_url) }, "Copy link"),
            sub.campaign_url && h("a", { className: "btn sm", href: sub.campaign_url, target: "_blank", rel: "noopener noreferrer" }, "Open campaign"),
            h("button", { className: "btn sm primary", onClick: () => v.markSubmission(sub.id, "submitted") }, "Mark submitted"),
          ),
        ),
      ),
    );
  }

  function Upcoming({ v }) {
    const slots = v.schedule.data.upcoming;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Upcoming"),
      !slots.length && h("p", { className: "muted" }, "Nothing scheduled."),
      slots.map((slot) =>
        h(
          "div",
          { key: slot.id, className: "row between" },
          h("span", null, h("strong", null, when(slot.slot_at)), ` · ${slot.account_label} · ${slot.campaign_name} · ${slot.method === "api" ? "posts automatically" : "post by hand"}`),
          h("button", { className: "btn sm ghost", onClick: () => v.cancelSlot(slot.id) }, "Cancel"),
        ),
      ),
    );
  }

  function Limits({ v }) {
    const s = v.schedule;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Posting limits"),
      h("p", { className: "small muted" }, "Required for every account before anything is scheduled on it. Limits count every campaign's posts on that account."),
      !s.accounts.length && h("p", { className: "muted" }, "Map accounts to a campaign first (Campaigns → Accounts)."),
      s.accounts.map((a) => {
        const form = s.limits[a.account_key] || {};
        return h(
          "div",
          { key: a.account_key, className: "stack" },
          h("strong", null, `${a.platform} · ${a.label}`, a.limits ? "" : h("span", { className: "badge small" }, " not set — nothing scheduled")),
          h("span", { className: "small muted" }, a.campaigns.join(", ")),
          h(
            "div",
            { className: "row wrap" },
            h("label", null, "Per day ", h("input", { type: "number", min: 1, max: 25, value: form.dailyCap ?? "", onChange: (e) => v.editLimits(a.account_key, { dailyCap: e.target.value }) })),
            h("label", null, "Minutes apart ", h("input", { type: "number", min: 15, value: form.minSpacingMinutes ?? "", onChange: (e) => v.editLimits(a.account_key, { minSpacingMinutes: e.target.value }) })),
            h("label", null, "From ", h("input", { type: "time", value: form.windowStart || "", onChange: (e) => v.editLimits(a.account_key, { windowStart: e.target.value }) })),
            h("label", null, "To ", h("input", { type: "time", value: form.windowEnd || "", onChange: (e) => v.editLimits(a.account_key, { windowEnd: e.target.value }) })),
            h("label", null, "Time zone ", h("input", { value: form.timezone || "", onChange: (e) => v.editLimits(a.account_key, { timezone: e.target.value }) })),
            h("button", { className: "btn sm", disabled: s.busy, onClick: () => v.saveLimits(a) }, a.limits ? "Save" : "Set limits"),
          ),
        );
      }),
    );
  }

  function DigestBox({ v }) {
    const text = v.schedule.digest.text;
    return h(
      "section",
      { className: "panel pad stack" },
      h("div", { className: "row between" }, h("h2", null, "Today's digest"), h("button", { className: "btn sm", onClick: () => v.copyText(text) }, "Copy")),
      h("pre", { className: "small digest" }, text),
    );
  }

  root.ShortsScheduleUI = { Schedule };
})(window);
