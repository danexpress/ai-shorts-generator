/* Review queue screen (keyboard-first); all network/state operations stay in the page controller. */
(function (root) {
  "use strict";
  const h = (...args) => root.React.createElement(...args);
  const LABELS = { hook: "Hook", clarity: "Clarity", campaign_fit: "Fit", length_fit: "Length" };
  const KEYS = [
    ["A", "Approve this cut"],
    ["R", "Reject"],
    ["E", "Edit hook or style"],
    ["V", "Next cut"],
    ["J / K", "Next / previous"],
    ["M", "Sound on/off"],
  ];

  function useKeys(v) {
    root.React.useEffect(() => {
      const onKey = (e) => {
        const tag = (e.target && e.target.tagName) || "";
        if (["INPUT", "TEXTAREA", "SELECT"].includes(tag) || e.metaKey || e.ctrlKey || e.altKey) return;
        if (v.reviewKey(e.key)) e.preventDefault();
      };
      root.addEventListener("keydown", onKey);
      return () => root.removeEventListener("keydown", onKey);
    });
  }

  function Review({ v }) {
    useKeys(v);
    const r = v.review,
      campaigns = v.campaigns.list || [];
    const item = r.items[r.index];
    const variant = item ? item.variants[r.variantIndex % item.variants.length] : null;
    const ahead = r.items.slice(r.index + 1, r.index + 4).map((i) => i.variants[0]);
    return h(
      "div",
      { className: "review-screen stack" },
      h(
        "header",
        { className: "row between wrap" },
        h("h1", { id: "page-title", tabIndex: -1 }, "Review"),
        h(
          "div",
          { className: "row wrap" },
          h(
            "select",
            { value: r.campaignId, "aria-label": "Campaign", onChange: (e) => v.reviewFilter(e.target.value) },
            h("option", { value: "" }, "All campaigns"),
            campaigns.map((c) => h("option", { key: c.id, value: c.id }, c.name)),
          ),
          r.stats &&
            h(
              "span",
              { className: "badge" },
              `${r.stats.decided_today} decided today · ${r.stats.median_seconds_per_clip ?? "–"} s per clip · ${r.remaining} left`,
            ),
        ),
      ),
      r.error && h("div", { className: "error-box", role: "alert" }, r.error),
      r.loading && !r.loaded && h("p", { role: "status" }, "Loading the queue…"),
      r.loaded && !item && h("div", { className: "panel pad" }, h("strong", null, "Queue clear."), h("p", { className: "muted" }, "New clips appear here once they pass QA.")),
      item &&
        h(
          "div",
          { className: "review-layout" },
          h(
            "div",
            { className: "review-player" },
            h("video", {
              key: variant.url,
              src: v.reviewVideo(variant.url),
              autoPlay: true,
              loop: true,
              muted: r.muted,
              playsInline: true,
              controls: false,
              "aria-label": `Clip: ${variant.hook_text}`,
            }),
            ahead.map((next) => next && h("video", { key: "pre-" + next.url, src: v.reviewVideo(next.url), preload: "auto", muted: true, hidden: true })),
          ),
          h(
            "aside",
            { className: "review-side stack" },
            h("span", { className: "small muted" }, `${item.campaign_name} · ${r.index + 1} of ${r.items.length}`),
            h("h2", null, variant.hook_text),
            item.decided && h("span", { className: "badge", role: "status" }, item.decided === "approved" ? "Approved" : item.decided === "rejected" ? "Rejected" : "Edited"),
            h(
              "p",
              { className: "small" },
              `Score ${item.score.toFixed(1)} · ` +
                Object.entries(item.scores).map(([k, val]) => `${LABELS[k] || k} ${Number(val).toFixed(0)}`).join(" · "),
            ),
            h("p", { className: "small muted" }, item.reason),
            h(
              "div",
              { className: "row wrap", role: "tablist", "aria-label": "Cuts" },
              item.variants.map((cut, i) =>
                h(
                  "button",
                  {
                    key: cut.id,
                    role: "tab",
                    "aria-selected": cut.id === variant.id,
                    className: "btn sm" + (cut.id === variant.id ? " primary" : ""),
                    onClick: () => v.reviewPickVariant(i),
                  },
                  `Cut ${cut.number} · ${cut.duration.toFixed(0)} s` + (cut.id === item.chosen_variant_id ? " ✓" : ""),
                ),
              ),
            ),
            h("p", { className: "small muted" }, `Style ${variant.caption_preset}`),
            r.mode === "reject" &&
              h(
                "div",
                { className: "stack", role: "group", "aria-label": "Rejection reason" },
                h("strong", null, "Why? Press a number"),
                Object.entries(r.reasons).map(([code, label], i) =>
                  h("button", { key: code, className: "btn sm", disabled: r.busy, onClick: () => v.reviewReject(code) }, `${i + 1} · ${label}`),
                ),
              ),
            r.mode === "edit" &&
              h(
                "form",
                { className: "stack", onSubmit: (e) => { e.preventDefault(); v.reviewSaveEdit(); } },
                h(
                  "label",
                  { className: "field" },
                  h("span", { className: "field-label" }, "Hook line"),
                  h("input", { value: r.edit.hookText, maxLength: 60, autoFocus: true, onChange: (e) => v.reviewEditField({ hookText: e.target.value }) }),
                ),
                h(
                  "label",
                  { className: "field" },
                  h("span", { className: "field-label" }, "Caption style"),
                  h(
                    "select",
                    { value: r.edit.captionPreset, onChange: (e) => v.reviewEditField({ captionPreset: e.target.value }) },
                    r.presets.map((p) => h("option", { key: p, value: p }, p)),
                  ),
                ),
                h(
                  "div",
                  { className: "row" },
                  h("button", { className: "btn primary sm", type: "submit", disabled: r.busy }, "Re-render"),
                  h("button", { className: "btn ghost sm", type: "button", onClick: v.reviewCancel }, "Cancel"),
                ),
              ),
            !r.mode &&
              h(
                "div",
                { className: "row wrap" },
                h("button", { className: "btn primary", disabled: r.busy, onClick: v.reviewApprove }, "Approve (A)"),
                h("button", { className: "btn", disabled: r.busy, onClick: v.reviewStartReject }, "Reject (R)"),
                h("button", { className: "btn ghost", disabled: r.busy, onClick: v.reviewStartEdit }, "Edit (E)"),
              ),
            h(
              "div",
              { className: "row wrap" },
              h("button", { className: "btn sm ghost", onClick: () => v.reviewMove(-1) }, "Previous (K)"),
              h("button", { className: "btn sm ghost", onClick: () => v.reviewMove(1) }, "Skip (J)"),
              h("button", { className: "btn sm ghost", onClick: v.reviewToggleMute }, r.muted ? "Sound on (M)" : "Mute (M)"),
            ),
            h("dl", { className: "facts small" }, KEYS.map(([k, label]) => h(root.React.Fragment, { key: k }, h("dt", null, k), h("dd", null, label)))),
          ),
        ),
    );
  }

  root.ShortsReviewUI = { Review };
})(window);
