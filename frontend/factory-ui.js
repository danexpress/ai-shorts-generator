/* Clip Factory screen; all network/state operations remain in the page controller. */
(function (root) {
  "use strict";
  const h = (...args) => root.React.createElement(...args);
  const STAGES = [
    ["sources_waiting", "Waiting"],
    ["sources_mining", "Transcribing / mining"],
    ["sources_ready", "Mined"],
    ["sources_rejected", "Rejected files"],
    ["moments_approved", "Moments approved"],
    ["variants_queued", "Variants queued"],
    ["variants_rendering", "Rendering"],
    ["variants_rendered", "Rendered"],
    ["variants_failed", "Failed renders"],
    ["qa_passed", "Passed QA"],
    ["qa_discarded", "Discarded by QA"],
  ];
  const SCORE_NAMES = { hook: "Hook", clarity: "Clarity", campaign_fit: "Campaign fit", length_fit: "Length fit" };

  function Factory({ v }) {
    const f = v.factory,
      data = f.data,
      campaigns = v.campaigns.list || [];
    const name = (id) => campaigns.find((c) => c.id === id)?.name || "Unknown campaign";
    return h(
      "div",
      { className: "narrow stack" },
      h(
        "header",
        { className: "row between" },
        h(
          "div",
          null,
          h("h1", { id: "page-title", tabIndex: -1 }, "Clip Factory"),
          h("p", { className: "muted" }, "Drop footage in a campaign's folder; run make factory overnight; review in the morning."),
        ),
        h("button", { className: "btn", disabled: f.busy, onClick: v.scanFactory }, f.busy ? "Working…" : "Scan folders now"),
      ),
      f.error && h("div", { className: "error-box", role: "alert" }, f.error),
      f.loading && !data && h("p", { role: "status" }, "Loading the factory…"),
      data &&
        h(
          "section",
          { className: "panel pad stack" },
          h(
            "div",
            { className: "row between" },
            h("h2", null, "Pipeline"),
            h("span", { className: "badge" }, `Spent today $${data.cost_today_usd.toFixed(2)}`),
          ),
          h(
            "label",
            { className: "field" },
            h("span", { className: "field-label" }, "Campaign"),
            h(
              "select",
              { value: f.campaignId, onChange: (e) => v.filterFactory(e.target.value) },
              h("option", { value: "" }, "All campaigns"),
              campaigns.map((c) => h("option", { key: c.id, value: c.id }, c.name)),
            ),
          ),
          h(
            "dl",
            { className: "facts" },
            STAGES.map(([key, label]) =>
              h(root.React.Fragment, { key }, h("dt", null, label), h("dd", null, String(data.stages[key] || 0))),
            ),
          ),
        ),
      data && h(Folders, { v, name }),
      data && h(Sources, { v, name }),
      f.projectId && h(Moments, { v }),
    );
  }

  function Folders({ v, name }) {
    const f = v.factory,
      form = f.folder,
      campaigns = v.campaigns.list || [];
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Watched folders"),
      h("p", { className: "small muted" }, `Local folders live under ${f.data.watch_root}. New MP4, MOV and WebM files are imported once each, by content.`),
      !f.data.folders.length && h("p", { className: "muted" }, "No watched folders yet."),
      f.data.folders.map((folder) =>
        h(
          "div",
          { key: folder.id, className: "row between" },
          h(
            "span",
            null,
            h("strong", null, name(folder.campaign_id)),
            ` · ${folder.kind === "s3" ? `s3://${folder.path}/${folder.prefix || ""}` : folder.path}`,
            folder.last_error && h("span", { className: "small error" }, ` · ${folder.last_error}`),
          ),
          h("button", { className: "btn sm ghost", disabled: f.busy, onClick: () => v.removeWatchFolder(folder.id) }, "Stop watching"),
        ),
      ),
      h(
        "div",
        { className: "row wrap" },
        h(
          "select",
          { value: form.campaignId, "aria-label": "Campaign", onChange: (e) => v.editFactoryFolder({ campaignId: e.target.value }) },
          h("option", { value: "" }, "Campaign…"),
          campaigns.map((c) => h("option", { key: c.id, value: c.id }, c.name)),
        ),
        h(
          "select",
          { value: form.kind, "aria-label": "Folder type", onChange: (e) => v.editFactoryFolder({ kind: e.target.value }) },
          h("option", { value: "local" }, "Local folder"),
          h("option", { value: "s3" }, "S3 / Spaces"),
        ),
        h("input", {
          value: form.path,
          placeholder: form.kind === "s3" ? "bucket-name" : "folder name, e.g. acme",
          "aria-label": form.kind === "s3" ? "Bucket" : "Folder",
          onChange: (e) => v.editFactoryFolder({ path: e.target.value }),
        }),
        form.kind === "s3" &&
          h("input", { value: form.prefix, placeholder: "prefix/ (optional)", "aria-label": "Prefix", onChange: (e) => v.editFactoryFolder({ prefix: e.target.value }) }),
        form.kind === "s3" &&
          h("input", { value: form.endpointUrl, placeholder: "https://… endpoint (Spaces)", "aria-label": "Endpoint", onChange: (e) => v.editFactoryFolder({ endpointUrl: e.target.value }) }),
        h("button", { className: "btn sm primary", disabled: f.busy || !form.campaignId || !form.path.trim(), onClick: v.addWatchFolder }, "Watch"),
      ),
    );
  }

  function Sources({ v, name }) {
    const sources = v.factory.data.sources;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Footage"),
      !sources.length && h("p", { className: "muted" }, "Nothing imported yet."),
      sources.map((s) =>
        h(
          "div",
          { key: s.id, className: "row between" },
          h(
            "span",
            null,
            h("strong", null, s.name),
            h("span", { className: "small muted" }, ` · ${name(s.campaign_id)} · ${s.project_status || s.status}`),
            s.error && h("span", { className: "small error" }, ` · ${s.error}`),
          ),
          s.moments > 0 &&
            h("button", { className: "btn sm", onClick: () => v.openMoments(s.project_id) }, `${s.moments} moments`),
        ),
      ),
    );
  }

  function Moments({ v }) {
    const f = v.factory;
    return h(
      "section",
      { className: "panel pad stack", "aria-label": "Mined moments" },
      h("div", { className: "row between" }, h("h2", null, "Moments"), h("button", { className: "btn sm ghost", onClick: v.closeMoments }, "Close")),
      !f.moments.length && h("p", { role: "status" }, "Loading moments…"),
      f.moments.map((m) =>
        h(
          "div",
          { key: m.id, className: "panel pad stack" },
          h(
            "div",
            { className: "row between" },
            h("strong", null, `#${m.rank} · ${m.score.toFixed(1)} · ${m.hook}`),
            h("span", { className: "badge" }, `${m.status}${m.tier === "escalated" ? " · rescored" : ""}`),
          ),
          h(
            "p",
            { className: "small muted" },
            `${m.start.toFixed(1)}–${m.end.toFixed(1)} s · ` +
              Object.entries(m.scores).map(([k, val]) => `${SCORE_NAMES[k] || k} ${Number(val).toFixed(1)}`).join(" · "),
          ),
          h("p", { className: "small" }, m.reason),
          m.status === "candidate" &&
            h("button", { className: "btn sm", disabled: f.busy, onClick: () => v.approveMoment(m.id) }, "Approve for render"),
          m.variants.length > 0 &&
            h(
              "ul",
              { className: "small" },
              m.variants.map((variant) =>
                h(
                  "li",
                  { key: variant.id },
                  `v${variant.number}: "${variant.hook_text}" · ${variant.caption_preset} · ${(variant.end - variant.start).toFixed(1)} s · ${variant.status}` +
                    (variant.qa_status ? ` · QA ${variant.qa_status}` : "") +
                    (variant.cost_usd ? ` · $${variant.cost_usd.toFixed(4)}` : "") +
                    (variant.error ? ` · ${variant.error}` : "") +
                    (variant.qa_reasons && variant.qa_reasons.length ? ` · ${variant.qa_reasons.join(" ")}` : ""),
                ),
              ),
            ),
        ),
      ),
    );
  }

  root.ShortsFactoryUI = { Factory };
})(window);
