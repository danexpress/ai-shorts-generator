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
        h(
          "label",
          { className: "row", style: { alignSelf: "end", gap: "6px" } },
          h("input", { type: "checkbox", checked: form.broll, disabled: s.busy || form.draft !== "ai", onChange: (e) => v.setSmartForm("broll", e.target.checked) }),
          "Add B-roll and product visuals (AI draft)",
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

  const STYLES = [
    ["cutaway", "Full-screen cutaway"],
    ["pip", "Picture-in-picture"],
    ["product_card", "Product card"],
    ["stat", "Stat callout"],
  ];
  const CHECKS = { black_frames: "Black frames", face_cover: "Faces covered", subtitle_contrast: "Subtitle contrast", clipping: "Audio clipping" };
  const SOURCES = { campaign: "Campaign asset", pexels: "Pexels", pixabay: "Pixabay", flux: "AI (FLUX)", hf: "AI (Hugging Face)", card: "Card" };

  function Overlays({ v, edl, edit }) {
    const busy = v.smartEdit.busy;
    const byId = Object.fromEntries([...edit.assets, ...v.smartEdit.library].map((a) => [a.id, a]));
    const skipped = edit.moments.filter((m) => !m.asset_id);
    const swappable = v.smartEdit.library.filter((a) => a.kind !== "graphic");
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "B-roll and visuals"),
      !edl.overlays.length && h("p", { className: "small muted" }, "No overlays in this version. An AI draft with B-roll turned on adds them; campaign assets are always tried first."),
      h(
        "ul",
        { className: "stack", style: { listStyle: "none", padding: 0 } },
        edl.overlays.map((o) => {
          const asset = byId[o.asset_id];
          return h(
            "li",
            { key: o.id, className: "row wrap", style: { gap: "12px", alignItems: "center" } },
            asset && asset.thumbUrl ? h("img", { src: v.mediaUrl(asset.thumbUrl), alt: asset.label || asset.query || "B-roll", style: { width: 64, height: 64, objectFit: "cover", borderRadius: 8 } }) : h("span", { className: "badge" }, o.style),
            h(
              "div",
              { className: "stack", style: { flex: 1, minWidth: "12em" } },
              h("span", null, `${secs(o.start)} → ${secs(o.end)}` + (o.label ? ` · “${o.label}”` : "")),
              asset && h("span", { className: "small muted" }, `${SOURCES[asset.source] || asset.source}${asset.attribution ? " · " + asset.attribution : ""}`),
            ),
            h(
              "select",
              { "aria-label": `Style of ${o.id}`, value: o.style, disabled: busy, style: { width: "auto" }, onChange: (e) => v.setOverlayStyle(o.id, e.target.value) },
              STYLES.filter(([id]) => id === o.style || id === "cutaway" || id === "pip").map(([id, text]) => h("option", { key: id, value: id }, text)),
            ),
            swappable.length > 1 &&
              h(
                "select",
                { "aria-label": `Swap the asset of ${o.id}`, value: o.asset_id, disabled: busy, style: { width: "auto", maxWidth: "16em" }, onChange: (e) => v.swapOverlayAsset(o.id, e.target.value) },
                swappable.map((a) => h("option", { key: a.id, value: a.id }, `${SOURCES[a.source] || a.source}: ${a.label || a.query || a.id}`)),
              ),
            h("button", { className: "btn sm", disabled: busy, onClick: () => v.nudgeOverlay(o.id, "start", -0.25) }, "◀"),
            h("button", { className: "btn sm", disabled: busy, onClick: () => v.nudgeOverlay(o.id, "start", 0.25) }, "▶"),
            h("button", { className: "btn sm", disabled: busy, onClick: () => v.removeOverlay(o.id) }, "Remove"),
          );
        }),
      ),
      skipped.length > 0 &&
        h(
          "details",
          null,
          h("summary", { className: "small" }, `Moments without B-roll (${skipped.length})`),
          h("ul", { className: "small" }, skipped.map((m) => h("li", { key: m.id }, `“${m.text}”: ${m.skipped || "skipped"}`))),
        ),
      h(Credits, { assets: edl.overlays.map((o) => byId[o.asset_id]).filter(Boolean) }),
    );
  }

  function Credits({ assets }) {
    const stock = assets.filter((a) => a.kind === "stock");
    if (!stock.length) return null;
    const lines = [...new Set(stock.map((a) => a.attribution).filter(Boolean))];
    const sources = new Set(stock.map((a) => a.source));
    return h(
      "div",
      { className: "stack small" },
      h("strong", null, "Credits"),
      sources.has("pexels") && h("a", { href: "https://www.pexels.com", target: "_blank", rel: "noopener noreferrer" }, "Photos and videos provided by Pexels"),
      sources.has("pixabay") && h("a", { href: "https://pixabay.com", target: "_blank", rel: "noopener noreferrer" }, "Images and videos from Pixabay"),
      h(
        "ul",
        null,
        stock.map((a) => h("li", { key: a.id }, a.pageUrl ? h("a", { href: a.pageUrl, target: "_blank", rel: "noopener noreferrer" }, a.attribution) : a.attribution, ` · ${a.licence}`)),
      ),
      h("p", { className: "muted" }, "Credit isn't required by either licence, but you can paste this in your caption: ", lines.join("; ")),
    );
  }

  function CampaignAssets({ v, campaignId }) {
    const state = (v.campaignAssets || {})[campaignId] || { items: [], busy: false, error: null, label: "" };
    root.React.useEffect(() => {
      v.loadCampaignAssets(campaignId);
    }, [campaignId]);
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Assets for Smart Edit"),
      h("p", { className: "small muted" }, "Logos, product shots and screen recordings the campaign gave you. Smart Edit uses these before stock or AI images, only in this campaign's clips."),
      state.error && h("div", { className: "error-box", role: "alert" }, state.error),
      h(
        "div",
        { className: "row wrap", style: { gap: "8px", alignItems: "end" } },
        h("label", { className: "stack" }, h("span", { className: "small" }, "Name (e.g. the product)"), h("input", { value: state.label, maxLength: 200, disabled: state.busy, onChange: (e) => v.setCampaignAssetLabel(campaignId, e.target.value) })),
        h(
          "label",
          { className: "btn" },
          state.busy ? "Uploading…" : "Upload image or video",
          h("input", { type: "file", accept: "image/jpeg,image/png,image/webp,video/mp4,video/quicktime,video/webm", hidden: true, disabled: state.busy, onChange: (e) => { v.uploadCampaignAsset(campaignId, e.target.files[0]); e.target.value = ""; } }),
        ),
      ),
      h(
        "ul",
        { className: "row wrap", style: { listStyle: "none", padding: 0, gap: "12px" } },
        state.items.map((a) =>
          h(
            "li",
            { key: a.id, className: "stack", style: { width: 120 } },
            a.thumbUrl && h("img", { src: v.mediaUrl(a.thumbUrl), alt: a.label || "Campaign asset", style: { width: 120, height: 120, objectFit: "cover", borderRadius: 8 } }),
            h("span", { className: "small" }, a.label || "(no name)"),
            h("button", { className: "btn sm", onClick: () => v.deleteCampaignAsset(campaignId, a.id) }, "Delete"),
          ),
        ),
      ),
    );
  }

  function Subtitles({ v, edl, edit }) {
    const busy = v.smartEdit.busy;
    const sub = edl.subtitles;
    const words = Object.fromEntries(edit.words.map((w) => [w.id, w.text]));
    const styles = v.smartEdit.subtitleStyles.length ? v.smartEdit.subtitleStyles : [{ id: sub.preset, label: sub.preset }];
    const chosen = styles.find((s) => s.id === sub.preset);
    const emoji = Object.entries(sub.emoji || {});
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Subtitles"),
      h(
        "div",
        { className: "row wrap", style: { gap: "12px" } },
        h(
          "label",
          { className: "row", style: { gap: "6px", alignSelf: "end" } },
          h("input", { type: "checkbox", checked: sub.enabled, disabled: busy, onChange: (e) => v.setSubtitle("enabled", e.target.checked) }),
          "Show subtitles",
        ),
        h(Select, { label: "Style", value: sub.preset, options: styles.map((s) => [s.id, s.label]), onChange: (x) => v.setSubtitle("preset", x), disabled: busy || !sub.enabled }),
        h(Select, {
          label: "Words per line",
          value: String(sub.words_per_line),
          options: [["1", "1 word"], ["2", "2 words"], ["3", "3 words"]],
          onChange: (x) => v.setSubtitle("words_per_line", Number(x)),
          disabled: busy || !sub.enabled,
        }),
        h(Select, {
          label: "Position",
          value: sub.placement,
          options: [["auto", "Auto: clear of faces and overlays"], ["low", "Low"], ["middle", "Middle"], ["high", "High"]],
          onChange: (x) => v.setSubtitle("placement", x),
          disabled: busy || !sub.enabled,
        }),
        h(
          "label",
          { className: "row", style: { gap: "6px", alignSelf: "end" } },
          h("input", { type: "checkbox", checked: sub.emoji_enabled, disabled: busy || !sub.enabled, onChange: (e) => v.setSubtitle("emoji_enabled", e.target.checked) }),
          `Emoji on key words${emoji.length ? ` (${emoji.map(([, e]) => e).join(" ")})` : ""}`,
        ),
      ),
      chosen && chosen.description && h("p", { className: "small muted" }, chosen.description),
      sub.emphasis.length > 0 &&
        h(
          "div",
          { className: "row wrap", style: { gap: "6px" } },
          h("span", { className: "small" }, "Emphasised:"),
          sub.emphasis.map((id) => h("button", { key: id, className: "btn sm", disabled: busy, "aria-label": `Stop emphasising ${words[id] || id}`, onClick: () => v.removeEmphasis(id) }, `${words[id] || id} ×`)),
        ),
      h("p", { className: "small muted" }, "Subtitles follow every cut, stay inside the platform's safe zone and, on Auto, move up when a face or an inset is where they'd go."),
    );
  }

  function Audio({ v, edl }) {
    const busy = v.smartEdit.busy;
    const music = edl.audio.music;
    const tracks = v.smartEdit.music;
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Sound"),
      h("p", { className: "small muted" }, "Every render is levelled to −14 LUFS, with a short fade at each cut so nothing pops."),
      !tracks.length && !music
        ? h("p", { className: "small muted" }, "No music yet: add royalty-free or your own tracks to the music library folder (STORY_MUSIC_DIR) to use one here.")
        : h(
            "div",
            { className: "row wrap", style: { gap: "12px" } },
            h(Select, {
              label: "Music bed",
              value: music ? music.track : "",
              options: [["", "No music"], ...tracks.map((t) => [t.id, t.label])],
              onChange: (x) => v.setMusic(x || null),
              disabled: busy,
            }),
            music &&
              h(Select, {
                label: "Under the voice",
                value: String(music.under_voice_db),
                options: [["12", "12 dB (present)"], ["18", "18 dB (background)"], ["24", "24 dB (barely there)"]],
                onChange: (x) => v.setMusic(music.track, Number(x)),
                disabled: busy,
              }),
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
      r.status === "done" &&
        h(
          "p",
          { className: "small muted" },
          r.cached ? "Nothing changed since the last render, so it was reused instantly." : `Rendered in ${secs(r.seconds)} on this machine (cost ${r.costUsd ? "$" + r.costUsd.toFixed(2) : "$0"}). Loudness: −14 LUFS.`,
        ),
      r.status === "failed" && h("div", { className: "error-box", role: "alert" }, r.error || "The render failed."),
      r.status === "done" && r.quality === "final" && r.renderId && h("p", { role: "status" }, `Final render of version ${r.version} saved with your renders (${secs(r.seconds)} to render).`),
      r.checks && r.checks.length > 0 &&
        h(
          "div",
          { className: "stack small" },
          h("strong", null, "Quality checks of the final render"),
          h(
            "ul",
            null,
            r.checks.map((c) =>
              h("li", { key: c.check }, h("span", { className: "badge" }, c.status === "pass" ? "Pass" : "Fail"), ` ${CHECKS[c.check] || c.check}: ${c.detail}`),
            ),
          ),
        ),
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
          h(Subtitles, { v, edl, edit }),
          h(Overlays, { v, edl, edit }),
          h(Audio, { v, edl }),
          h(Render, { v, edit }),
          h("details", { className: "panel pad" }, h("summary", null, "Redraft with other settings"), h(Settings, { v, form: s.form, starting: false })),
          h(Versions, { v }),
        ),
    );
  }

  root.ShortsSmartEditUI = { SmartEdit, CampaignAssets };
})(window);
