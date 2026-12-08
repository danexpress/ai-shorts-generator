/* Smart Edit screen: start an edit of a clip, adjust its cuts and shots, redraft,
   render a preview or the final Short, and restore earlier versions.
   The screen edits the EDL (edit decision list), never the video. State lives in the
   controller (smartEdit); this file only renders it. */
(function (root) {
  "use strict";
  const h = (...args) => root.React.createElement(...args);
  const secs = (n) => (n == null ? "—" : `${Number(n).toFixed(2)} s`);
  const LEVELS = [
    ["off", "Off: keep every pause"],
    ["light", "Light: long pauses and um/uh"],
    ["medium", "Medium: pauses, fillers, false starts"],
    ["high", "High: tight, fast pacing"],
  ];
  const PLATFORMS = [
    ["any", "Any platform"],
    ["shorts", "YouTube Shorts"],
    ["tiktok", "TikTok"],
    ["reels", "Instagram Reels"],
  ];
  const TARGETS = { center: "Centre", face: "Face", speaker: "Speaker", split: "Split screen", manual: "Manual" };

  function Select({ label, value, options, onChange, disabled }) {
    return h(
      "label",
      { className: "stack" },
      h("span", { className: "small" }, label),
      h(
        "select",
        { value, disabled, onChange: (e) => onChange(e.target.value) },
        options.map(([id, text]) => h("option", { key: id, value: id }, text)),
      ),
    );
  }

  function Settings({ v, form, starting }) {
    const s = v.smartEdit;
    return h(
      "div",
      { className: "stack" },
      h(
        "div",
        { className: "row wrap", style: { gap: "12px" } },
        h(Select, {
          label: "Draft",
          value: form.draft,
          options: [
            ["ai", "AI draft (uses 1 AI action)"],
            ["rules", "Jump cuts only (free)"],
          ],
          onChange: (x) => v.setSmartForm("draft", x),
          disabled: s.busy,
        }),
        h(Select, { label: "Cut aggressiveness", value: form.aggressiveness, options: LEVELS, onChange: (x) => v.setSmartForm("aggressiveness", x), disabled: s.busy }),
        h(Select, { label: "Platform pacing", value: form.platform, options: PLATFORMS, onChange: (x) => v.setSmartForm("platform", x), disabled: s.busy }),
        h(
          "label",
          { className: "stack" },
          h("span", { className: "small" }, "Average shot (s)"),
          h("input", { type: "number", min: 1, max: 10, step: 0.5, placeholder: "platform default", value: form.shotSeconds, disabled: s.busy, onChange: (e) => v.setSmartForm("shotSeconds", e.target.value) }),
        ),
        h(
          "label",
          { className: "row", style: { alignSelf: "end", gap: "6px" } },
          h("input", { type: "checkbox", checked: form.splitScreen, disabled: s.busy, onChange: (e) => v.setSmartForm("splitScreen", e.target.checked) }),
          "Split screen when both speakers talk",
        ),
      ),
      h(
        "button",
        { className: "btn primary", disabled: s.busy, onClick: starting ? v.startSmartEdit : v.redraftSmartEdit },
        starting ? "Start Smart Edit" : "Redraft with these settings",
      ),
    );
  }

  function Segments({ v, edl }) {
    const busy = v.smartEdit.busy;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Cuts"),
      h("p", { className: "small muted" }, "Each row is a stretch of the source that's kept, in playing order. Nudge its edges, or remove it."),
      h(
        "ol",
        { className: "stack", style: { paddingLeft: "1.2em" } },
        edl.segments.map((seg) =>
          h(
            "li",
            { key: seg.id },
            h(
              "div",
              { className: "row wrap between", style: { gap: "8px" } },
              h("span", null, seg.role === "hook" ? h("strong", null, "Hook · ") : null, `${secs(seg.start)} → ${secs(seg.end)} (${secs(seg.end - seg.start)})`),
              h(
                "span",
                { className: "row wrap", style: { gap: "4px" } },
                h("button", { className: "btn sm", disabled: busy, "aria-label": `Start of ${seg.id} earlier`, onClick: () => v.nudgeSegment(seg.id, "start", -0.1) }, "◀ start"),
                h("button", { className: "btn sm", disabled: busy, "aria-label": `Start of ${seg.id} later`, onClick: () => v.nudgeSegment(seg.id, "start", 0.1) }, "start ▶"),
                h("button", { className: "btn sm", disabled: busy, "aria-label": `End of ${seg.id} earlier`, onClick: () => v.nudgeSegment(seg.id, "end", -0.1) }, "◀ end"),
                h("button", { className: "btn sm", disabled: busy, "aria-label": `End of ${seg.id} later`, onClick: () => v.nudgeSegment(seg.id, "end", 0.1) }, "end ▶"),
                h("button", { className: "btn sm", disabled: busy || edl.segments.length < 2, onClick: () => v.removeSegment(seg.id) }, "Remove"),
              ),
            ),
          ),
        ),
      ),
    );
  }

  function Shots({ v, edl }) {
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Shots"),
      h("p", { className: "small muted" }, "Framing for each shot. Toggle a punch-in (115% zoom) on any shot that isn't a split screen."),
      h(
        "table",
        { className: "small" },
        h("thead", null, h("tr", null, ["Cut", "From", "Framing", "Zoom", ""].map((t) => h("th", { key: t }, t)))),
        h(
          "tbody",
          null,
          edl.shots.map((shot, i) =>
            h(
              "tr",
              { key: i },
              h("td", null, shot.segment),
              h("td", null, `+${secs(shot.at)}`),
              h("td", null, TARGETS[shot.framing.target] + (shot.framing.speaker ? ` ${shot.framing.speaker}` : "")),
              h("td", null, `${Math.round(shot.framing.zoom * 100)}%`),
              h("td", null, shot.framing.target !== "split" && h("button", { className: "btn sm", disabled: v.smartEdit.busy, onClick: () => v.toggleShotZoom(i) }, shot.framing.zoom > 1 ? "Zoom out" : "Punch in")),
            ),
          ),
        ),
      ),
    );
  }

  function Render({ v, edit }) {
    const r = edit.render;
    const running = r.status === "queued" || r.status === "rendering";
    const dirty = !!v.smartEdit.draft;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Render"),
      dirty && h("p", { className: "small" }, "Save your changes as a new version before rendering."),
      h(
        "div",
        { className: "row wrap", style: { gap: "8px" } },
        h("button", { className: "btn", disabled: running || dirty || v.smartEdit.busy, onClick: () => v.renderSmartEdit("preview") }, "Render 480p preview"),
        h("button", { className: "btn primary", disabled: running || dirty || v.smartEdit.busy, onClick: () => v.renderSmartEdit("final") }, "Render final 1080×1920"),
      ),
      running && h("p", { role: "status" }, `Rendering the ${r.quality} of version ${r.version}…`),
      r.status === "failed" && h("div", { className: "error-box", role: "alert" }, r.error || "The render failed."),
      r.status === "done" && r.quality === "final" && r.renderId && h("p", { role: "status" }, `Final render of version ${r.version} saved with your renders (${secs(r.seconds)} to render).`),
      r.previewUrl && h("video", { key: r.previewUrl, src: v.mediaUrl(r.previewUrl), controls: true, playsInline: true, style: { maxHeight: "60vh", background: "#000" }, "aria-label": `Preview of version ${r.previewVersion}` }),
    );
  }

  function Versions({ v }) {
    const s = v.smartEdit;
    if (!s.versions.length) return null;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Versions"),
      h(
        "ul",
        { className: "stack small" },
        s.versions.map((ver) =>
          h(
            "li",
            { key: ver.version, className: "row between wrap" },
            h("span", null, `v${ver.version} · ${ver.author}${ver.model ? ` (${ver.model})` : ""} · ${new Date(ver.createdAt).toLocaleString()}`),
            ver.version !== s.edit.version && h("button", { className: "btn sm", disabled: s.busy, onClick: () => v.restoreSmartVersion(ver.version) }, "Restore"),
          ),
        ),
      ),
    );
  }

  function SmartEdit({ v }) {
    const s = v.smartEdit;
    const edit = s.edit;
    const edl = s.draft || (edit && edit.edl);
    const preparing = edit && (edit.status === "queued" || edit.status === "timing");
    return h(
      "div",
      { className: "narrow stack" },
      h(
        "header",
        { className: "row between wrap" },
        h("h1", { id: "page-title", tabIndex: -1 }, "Smart Edit"),
        h("button", { className: "btn sm", onClick: v.backToClip }, "Back to clip"),
      ),
      s.error && h("div", { className: "error-box", role: "alert" }, s.error),
      s.loading && h("p", { role: "status" }, "Loading…"),
      !s.loading &&
        !edit &&
        h(
          "section",
          { className: "panel pad stack" },
          h("p", null, "Smart Edit tightens this clip automatically: jump cuts on pauses and filler words, framing that follows the speaker, punch-in zooms and subtitles timed to each word. You can adjust everything before rendering."),
          h(Settings, { v, form: s.form, starting: true }),
        ),
      preparing && h("p", { role: "status" }, "Aligning words, labelling speakers, finding faces and drafting the edit…"),
      edit &&
        edit.status === "failed" &&
        h("div", { className: "error-box", role: "alert" }, edit.error || "Smart Edit couldn't prepare this clip.", " ", h("button", { className: "btn sm", onClick: v.retrySmartEdit }, "Try again")),
      edit &&
        edit.status === "ready" &&
        edl &&
        h(
          "div",
          { className: "stack" },
          h(
            "section",
            { className: "panel pad stack" },
            h(
              "p",
              null,
              `Version ${edit.version} · ${edl.meta.author === "ai" ? "AI draft" : edl.meta.author === "user" ? "your edit" : "jump cuts"} · ${edl.segments.length} cut(s), ${edl.shots.length} shot(s)` +
                (edl.meta.montage ? " · opens with a hook from later" : "") +
                ` · ${edit.timing && edit.timing.speakers.length ? edit.timing.speakers.length + " speaker(s)" : "1 speaker"} · ${edit.people} face(s) on camera`,
            ),
            edit.timing && edit.timing.approximate && h("p", { className: "small" }, "Word timing is approximate (WhisperX alignment wasn't available), so cuts may be less precise."),
            edl.meta.notes && h("p", { className: "small muted" }, edl.meta.notes),
            edit.fixes.length > 0 && h("details", null, h("summary", { className: "small" }, `What was adjusted automatically (${edit.fixes.length})`), h("ul", { className: "small" }, edit.fixes.map((f, i) => h("li", { key: i }, f)))),
            s.problems.length > 0 && h("div", { className: "error-box", role: "alert" }, h("ul", null, s.problems.map((p, i) => h("li", { key: i }, p)))),
            s.draft &&
              h(
                "div",
                { className: "row wrap", style: { gap: "8px" } },
                h("button", { className: "btn primary", disabled: s.busy, onClick: v.saveSmartEdit }, "Save as new version"),
                h("button", { className: "btn", disabled: s.busy, onClick: v.discardSmartEdit }, "Discard changes"),
              ),
          ),
          h(Segments, { v, edl }),
          h(Shots, { v, edl }),
          h(Render, { v, edit }),
          h("details", { className: "panel pad" }, h("summary", null, "Redraft with other settings"), h(Settings, { v, form: s.form, starting: false })),
          h(Versions, { v }),
        ),
    );
  }

  root.ShortsSmartEditUI = { SmartEdit };
})(window);
