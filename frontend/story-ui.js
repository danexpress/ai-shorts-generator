/* Story Mode UI: start form, stories list and the scene editor.
   Presentation only; every network/state operation stays in the page controller (v.story). */
(function (root) {
  "use strict";
  const h = (...args) => root.React.createElement(...args);
  const UI = () => root.ShortsUI;
  const seconds = (s) => `${Math.round(s)} s`;
  const pct = (p) => `${Math.round((p || 0) * 100)}%`;

  function Notice({ kind = "", children, action }) {
    return h(
      "div",
      { className: `notice ${kind}`, role: kind === "error" ? "alert" : "status" },
      h("div", { className: "stack tight" }, children, action),
    );
  }

  // A queued job with no up-to-date worker running (e.g. one started before an update).
  function Stalled() {
    return h(
      Notice,
      { kind: "error" },
      h("strong", null, "Nothing is picking this up."),
      h(
        "span",
        null,
        "The background worker isn’t running, or is an old copy from before an update. Restart the app: press Ctrl-C in the terminal running make run, then run make run again. Your request is kept and starts by itself.",
      ),
    );
  }

  function Progress({ value, label }) {
    return h(
      "div",
      { className: "stack tight", role: "status" },
      h("p", { className: "small muted" }, label),
      h(
        "div",
        {
          className: "meter",
          role: "progressbar",
          "aria-label": label,
          "aria-valuemin": 0,
          "aria-valuemax": 100,
          "aria-valuenow": value == null ? undefined : Math.round(value * 100),
        },
        h("div", {
          className: `meter-fill ${value == null ? "indeterminate" : ""}`,
          style: { width: value == null ? "40%" : pct(Math.max(0.04, value)) },
        }),
      ),
    );
  }

  /* ---------- New Project → Story tab ---------- */

  function StoryStart({ v }) {
    const { Button, Field, Segments } = UI();
    const s = v.story;
    const f = s.form;
    const genre = s.genres.find((g) => g.id === f.genre);
    const text = f.mode === "topic" ? f.topic : f.story;
    const limit = f.mode === "topic" ? 300 : 6000;
    return h(
      "div",
      { className: "stack" },
      h(Segments, {
        label: "Story source",
        items: [
          { id: "topic", label: "Write from a topic", pressed: String(f.mode === "topic"), pick: () => s.setForm({ mode: "topic" }) },
          { id: "story", label: "Paste a story", pressed: String(f.mode === "story"), pick: () => s.setForm({ mode: "story" }) },
        ],
      }),
      h(
        Field,
        {
          id: "story-text",
          label: f.mode === "topic" ? "What is the story about?" : "Your story",
          hint:
            f.mode === "topic"
              ? `Claude writes an original narrated story. ${text.length}/${limit}`
              : `Claude tightens it to fit the length without adding events. ${text.length}/${limit}`,
        },
        h("textarea", {
          id: "story-text",
          value: text,
          maxLength: limit,
          rows: f.mode === "topic" ? 3 : 10,
          "aria-describedby": "story-text-hint",
          placeholder:
            f.mode === "topic"
              ? "A lighthouse keeper who finds a message in a bottle"
              : "Paste the story you want narrated…",
          onChange: (e) => s.setForm({ [f.mode]: e.target.value }),
        }),
      ),
      h(
        "div",
        { className: "field" },
        h("span", { className: "field-label" }, "Genre"),
        s.genres.length
          ? h(Segments, {
              label: "Genre",
              items: s.genres.map((g) => ({
                id: g.id,
                label: g.label,
                pressed: String(f.genre === g.id),
                pick: () => s.setForm({ genre: g.id }),
              })),
            })
          : h("p", { className: "small muted" }, s.optionsError || "Loading genres…"),
      ),
      h(
        "div",
        { className: "field" },
        h("span", { className: "field-label" }, "Length"),
        h(Segments, {
          label: "Target length",
          items: (s.lengths.length ? s.lengths : [30, 45, 60]).map((n) => ({
            id: String(n),
            label: `${n} seconds`,
            pressed: String(f.seconds === n),
            pick: () => s.setForm({ seconds: n }),
          })),
        }),
      ),
      h(
        Field,
        { id: "story-tone", label: "Tone", optional: true },
        h("input", {
          id: "story-tone",
          value: f.tone,
          maxLength: 80,
          placeholder: genre ? genre.defaultTone : "e.g. suspenseful and quiet",
          onChange: (e) => s.setForm({ tone: e.target.value }),
        }),
      ),
      s.createError && h(Notice, { kind: "error" }, s.createError),
      h(
        "div",
        { className: "form-footer" },
        h(
          "p",
          null,
          "You can edit the script before any voice is generated.",
        ),
        h(
          Button,
          { primary: true, icon: "spark", onClick: s.create, disabled: !s.canCreate },
          s.creating ? "Writing script…" : "Write script",
        ),
      ),
      s.creating &&
        h(Progress, { value: null, label: "Claude is writing your script. This takes about 20 seconds." }),
    );
  }

  /* ---------- Stories list ---------- */

  const STATUS = {
    draft: ["Script ready", ""],
    voicing: ["Generating voice", "processing"],
    voiced: ["Voice ready", "accent"],
    voice_failed: ["Voice failed", "failed"],
    rendering: ["Rendering", "processing"],
    rendered: ["Short ready", "ready"],
    render_failed: ["Render failed", "failed"],
    previewing: ["Making previews", "processing"],
  };

  function Badge({ status }) {
    const [label, kind] = STATUS[status] || [status, ""];
    return h("span", { className: `badge ${kind}` }, label);
  }

  function StoryList({ v }) {
    const { Button, PageHeader, ErrorState, EmptyState } = UI();
    const s = v.story;
    return h(
      "div",
      { className: "narrow stack" },
      h(
        PageHeader,
        { title: "Stories", description: "Narrated Shorts written from a topic or your own story." },
        h(Button, { primary: true, icon: "plus", onClick: s.newStory }, "New story"),
      ),
      s.listError && h(ErrorState, { title: "We couldn’t load your stories.", message: s.listError, retry: s.reloadList }),
      s.listLoading && !s.list.length && h("p", { role: "status", className: "muted" }, "Loading stories…"),
      !s.listLoading && !s.listError && !s.list.length &&
        h(EmptyState, {
          title: "No stories yet",
          description: "Give Claude a topic or paste a story, and get a narrated Short with captions.",
          action: s.newStory,
          label: "Write your first story",
          icon: "spark",
        }),
      s.list.map((item) =>
        h(
          "button",
          { key: item.id, className: "panel pad row between story-row", onClick: () => s.open(item.id) },
          h(
            "div",
            { className: "stack tight grow" },
            h("strong", { className: "truncate" }, item.title),
            h("span", { className: "small muted" }, `${item.genreLabel} · ${item.targetSeconds} s target · ${item.updatedLabel}`),
          ),
          h(Badge, { status: item.status }),
        ),
      ),
    );
  }

  /* ---------- Story editor: scene list on the left, the selected scene on the right ---------- */

  const LICENCES = [
    ["own", "I made it or own it"],
    ["licensed", "Licensed (stock or permission)"],
    ["cc0", "Public domain (CC0)"],
    ["cc-by", "Creative Commons with credit (CC BY)"],
  ];
  const LICENCE_LABEL = Object.fromEntries([...LICENCES, ["ai-generated", "AI-generated for this story"]]);

  function ScriptPanel({ s }) {
    const { Button, Field } = UI();
    return h(
      "section",
      { className: "panel pad stack", "aria-labelledby": "script-heading" },
      h(
        "div",
        { className: "row between wrap" },
        h("h2", { id: "script-heading" }, "Video"),
        h("span", { className: "small muted", role: "status" }, `${s.totalLabel} · ${s.wordLine} · ${s.saveLabel}`),
      ),
      s.saveError &&
        h(Notice, { kind: "error", action: h(Button, { small: true, onClick: s.retrySave }, "Try again") }, `Your last change wasn’t saved: ${s.saveError}`),
      s.warnings.length > 0 &&
        h(
          Notice,
          {
            kind: "error",
            action: s.canShorten && h(Button, { small: true, onClick: s.shorten, disabled: !!s.busy || s.jobRunning }, s.busy === "shorten" ? "Shortening…" : "Shorten script"),
          },
          s.warnings.map((w) => h("span", { key: w }, w)),
        ),
      h(
        "div",
        { className: "row wrap story-fields" },
        h(Field, { id: "story-title", label: "Title" }, h("input", { id: "story-title", value: s.video.title, maxLength: 100, disabled: s.jobRunning, onChange: (e) => s.editVideo("title", e.target.value, 700) })),
        h(Field, { id: "story-hook", label: "Hook (the first sentence, at most 7 words)" }, h("input", { id: "story-hook", value: s.video.hook, maxLength: 200, disabled: s.jobRunning, onChange: (e) => s.editVideo("hook", e.target.value, 700) })),
      ),
      h(
        "div",
        { className: "row wrap story-fields" },
        h(
          "div",
          { className: "field" },
          h("label", { htmlFor: "video-voice" }, "Voice"),
          h(
            "div",
            { className: "row" },
            h(
              "select",
              { id: "video-voice", value: s.video.voicePreset || "", disabled: s.jobRunning, onChange: (e) => s.editVideo("voicePreset", e.target.value || null) },
              h("option", { value: "" }, s.current.voice ? `As generated (${s.current.voice.voice})` : "Choose a voice…"),
              s.voices.map((p) => h("option", { key: p.id, value: p.id, disabled: !p.available }, p.available ? `${p.label} — ${p.description}` : `${p.label} (unavailable)`)),
            ),
            h(SampleButton, { s, preset: s.video.voicePreset, sceneId: null }),
          ),
        ),
        h(
          "div",
          { className: "field" },
          h("label", { htmlFor: "video-style" }, "Visual style"),
          h(
            "select",
            { id: "video-style", value: s.video.stylePreset || "", disabled: s.jobRunning, onChange: (e) => s.editVideo("stylePreset", e.target.value || null) },
            h("option", { value: "" }, "Classic (caption style below, varied motion)"),
            s.styles.map((p) => h("option", { key: p.id, value: p.id }, `${p.label} — ${p.description}`)),
          ),
        ),
      ),
      h(SampleResult, { s }),
      h(
        "div",
        { className: "row wrap end" },
        h(Button, { onClick: s.regenerate, disabled: !!s.busy || s.jobRunning, icon: "spark" }, s.busy === "regenerate" ? "Writing…" : "Write a new script"),
      ),
      (s.busy === "regenerate" || s.busy === "shorten") && h(Progress, { value: null, label: "Claude is rewriting the script…" }),
    );
  }

  function SampleButton({ s, preset, sceneId }) {
    const { Button } = UI();
    const loading = s.sampleClip?.loading && s.sampleClip.preset === preset;
    return h(Button, { small: true, ghost: true, icon: "play", disabled: !preset || loading, onClick: () => s.sample(preset, sceneId), "aria-label": "Play a sample of this voice" }, loading ? "Speaking…" : "Sample");
  }

  function SampleResult({ s }) {
    const clip = s.sampleClip;
    if (!clip) return null;
    if (clip.error) return h(Notice, { kind: "error" }, clip.error);
    if (!clip.url) return null;
    return h("audio", { key: clip.url, controls: true, autoPlay: true, src: clip.url, className: "story-audio", "aria-label": "Voice sample" });
  }

  function SceneList({ s }) {
    return h(
      "ol",
      { className: "scene-list", "aria-label": "Scenes. Drag to reorder, or use the arrow buttons." },
      s.scenes.map((scene, i) =>
        h(
          "li",
          {
            key: scene.id,
            className: `scene-item ${scene.id === s.selected.id ? "selected" : ""} ${scene.enabled === false ? "off" : ""}`,
            draggable: !s.jobRunning,
            onDragStart: (e) => { e.dataTransfer.setData("text/plain", String(scene.id)); e.dataTransfer.effectAllowed = "move"; },
            onDragOver: (e) => e.preventDefault(),
            onDrop: (e) => { e.preventDefault(); const from = Number(e.dataTransfer.getData("text/plain")); if (from) s.drop(from, scene.id); },
          },
          h(
            "button",
            {
              type: "button",
              className: "scene-pick",
              "aria-current": scene.id === s.selected.id ? "true" : undefined,
              onClick: () => s.select(scene.id),
              onKeyDown: (e) => {
                if (e.altKey && (e.key === "ArrowUp" || e.key === "ArrowDown")) { e.preventDefault(); s.move(scene.id, e.key === "ArrowUp" ? -1 : 1); }
              },
            },
            scene.thumbnailUrl ? h("img", { src: scene.thumbnailUrl, alt: "", loading: "lazy" }) : h("span", { className: "scene-thumb-empty", "aria-hidden": "true" }, String(scene.number)),
            h(
              "span",
              { className: "stack tight grow" },
              h("strong", null, `Scene ${scene.number}${scene.enabled === false ? " (off)" : ""}`),
              h("span", { className: "small muted truncate" }, scene.narration),
              h("span", { className: "small muted" }, scene.wordsLabel),
              h(SceneBadges, { scene }),
            ),
          ),
          h(
            "span",
            { className: "scene-move" },
            h("button", { type: "button", className: "icon-btn", "aria-label": `Move scene ${scene.number} up`, disabled: i === 0 || s.jobRunning || !!s.busy, onClick: () => s.move(scene.id, -1) }, "↑"),
            h("button", { type: "button", className: "icon-btn", "aria-label": `Move scene ${scene.number} down`, disabled: i === s.scenes.length - 1 || s.jobRunning || !!s.busy, onClick: () => s.move(scene.id, 1) }, "↓"),
          ),
        ),
      ),
    );
  }

  function SceneBadges({ scene }) {
    const items = [];
    if (scene.info.voice && scene.info.voice !== "ready") items.push(["warn", scene.voiceLabel]);
    if (scene.info.preview?.state === "queued") items.push(["", "Preview queued"]);
    if (scene.info.error) items.push(["failed", "Preview failed"]);
    if (scene.dirty) items.push(["", "Saving…"]);
    return items.length ? h("span", { className: "row wrap tight" }, items.map(([kind, label]) => h("span", { key: label, className: `badge ${kind}` }, label))) : null;
  }

  function SceneDetail({ s }) {
    const { Button, Field } = UI();
    const scene = s.selected;
    const info = scene.info;
    const locked = s.jobRunning;
    const edit = (field, delay = 0) => (e) => s.editScene(scene.id, field, e.target.type === "checkbox" ? e.target.checked : e.target.value, delay);
    return h(
      "section",
      { className: "panel pad stack scene-detail", "aria-labelledby": "scene-heading" },
      h(
        "div",
        { className: "row between wrap" },
        h("h2", { id: "scene-heading" }, `Scene ${scene.number} of ${s.scenes.length}`),
        h(
          "div",
          { className: "row wrap" },
          h("label", { className: "check" }, h("input", { type: "checkbox", checked: scene.enabled !== false, disabled: locked, onChange: edit("enabled") }), "Include in video"),
          h(Button, { small: true, ghost: true, onClick: () => s.undo(scene.id), disabled: !info.undo || locked || !!s.busy, "aria-label": "Undo the last change to this scene" }, info.undo ? `Undo (${info.undo})` : "Undo"),
          h(Button, { small: true, ghost: true, onClick: () => s.duplicate(scene.id), disabled: locked || !!s.busy }, "Duplicate"),
          h(Button, { small: true, ghost: true, icon: "trash", onClick: () => s.removeScene(scene.id), disabled: locked || !!s.busy || s.scenes.length < 2 }, "Delete"),
        ),
      ),
      h(
        "div",
        { className: "field" },
        h("div", { className: "row between" }, h("label", { htmlFor: "scene-narration" }, "Narration (also the captions)"), h("span", { className: "small muted" }, scene.wordsLabel)),
        h("textarea", { id: "scene-narration", value: scene.narration, rows: 4, maxLength: 1200, disabled: locked, onChange: edit("narration", 800) }),
        h("p", { className: `small ${info.voice === "ready" ? "muted" : ""}`, role: "status" }, scene.voiceLabel + (info.voice !== "ready" && info.voice !== "none" ? " — it is spoken again when you preview or render." : "")),
      ),
      h(
        "div",
        { className: "row wrap story-fields" },
        h(Field, { id: "scene-visual", label: "What we see (for AI pictures)" }, h("input", { id: "scene-visual", value: scene.visual_description, maxLength: 500, disabled: locked, onChange: edit("visual_description", 800) })),
        h(Field, { id: "scene-mood", label: "Mood" }, h("input", { id: "scene-mood", value: scene.mood, maxLength: 40, disabled: locked, onChange: edit("mood", 800) })),
      ),
      h(PicturePanel, { s, scene, locked }),
      h(TrimPanel, { s, scene, locked }),
      h(
        "div",
        { className: "row wrap story-fields" },
        h(
          "div",
          { className: "field" },
          h("label", { htmlFor: "scene-voice" }, "Voice for this scene"),
          h(
            "div",
            { className: "row" },
            h(
              "select",
              { id: "scene-voice", value: scene.voicePreset || "", disabled: locked, onChange: (e) => s.editScene(scene.id, "voicePreset", e.target.value || null, 0) },
              h("option", { value: "" }, s.voiceDefaultLabel),
              s.voices.map((p) => h("option", { key: p.id, value: p.id, disabled: !p.available }, p.available ? p.label : `${p.label} (unavailable)`)),
            ),
            h(SampleButton, { s, preset: scene.voicePreset || s.video.voicePreset, sceneId: scene.id }),
          ),
        ),
        h(
          "div",
          { className: "field" },
          h("label", { htmlFor: "scene-style" }, "Visual style for this scene"),
          h(
            "select",
            { id: "scene-style", value: scene.stylePreset || "", disabled: locked, onChange: (e) => s.editScene(scene.id, "stylePreset", e.target.value || null, 0) },
            h("option", { value: "" }, s.styleDefaultLabel),
            s.styles.map((p) => h("option", { key: p.id, value: p.id }, p.label)),
          ),
        ),
      ),
      info.error && h(Notice, { kind: "error" }, info.error.message),
      h(
        "div",
        { className: "row wrap end" },
        h(Button, { onClick: () => s.regenerateScene(scene.id), disabled: locked || !!s.busy, icon: "spark" }, s.busy === "regenerate-scene" ? "Regenerating…" : "Regenerate scene"),
        h(Button, { primary: true, onClick: () => s.preview(scene.id), disabled: locked || !!s.busy || info.preview?.state === "queued", icon: "play" }, info.preview?.state === "queued" ? "Preview queued…" : "Preview scene"),
      ),
      info.preview?.state === "queued" && h(Progress, { value: null, label: "Making a quick preview of this scene… a few seconds, longer if a new picture is drawn." }),
      info.preview?.state === "stale" && h("p", { className: "small muted" }, "This scene changed since its last preview."),
      scene.previewUrl && h("video", { key: scene.previewUrl, className: "scene-preview", controls: true, playsInline: true, src: scene.previewUrl, "aria-label": `Preview of scene ${scene.number}` }),
    );
  }

  function PicturePanel({ s, scene, locked }) {
    const { Button } = UI();
    const image = scene.info.image;
    const upload = s.upload;
    return h(
      "div",
      { className: "field" },
      h("span", { className: "field-label" }, "Picture"),
      h(
        "div",
        { className: "row wrap picture-row" },
        scene.thumbnailUrl ? h("img", { className: "picture-thumb", src: scene.thumbnailUrl, alt: `Scene ${scene.number} picture` }) : h("span", { className: "picture-thumb empty" }, "No picture yet"),
        h(
          "div",
          { className: "stack tight grow" },
          h(
            "p",
            { className: "small" },
            image
              ? `${image.source === "upload" ? "Your image" : "AI picture"}${image.name ? ` · ${image.name}` : ""} · ${LICENCE_LABEL[image.licence] || image.licence}${image.credit ? ` · ${image.credit}` : ""}`
              : s.video.background?.kind === "ai" ? "An AI picture drawn from “What we see” (shown after a preview)." : "The video background (change it below).",
          ),
          image?.sourceUrl && h("a", { className: "small", href: image.sourceUrl, target: "_blank", rel: "noopener noreferrer" }, "Image source"),
          h(
            "div",
            { className: "row wrap" },
            h(Button, { small: true, onClick: s.startUpload, disabled: locked }, "Upload image"),
            h(Button, { small: true, onClick: s.openLibrary, disabled: locked }, "Choose from library"),
            image && h(Button, { small: true, ghost: true, onClick: s.clearImage, disabled: locked }, "Remove image"),
          ),
        ),
      ),
      upload && h(UploadForm, { s, upload }),
      s.libraryOpen && h(Library, { s }),
    );
  }

  function UploadForm({ s, upload }) {
    const { Button, Field } = UI();
    const needsCredit = upload.licence === "licensed" || upload.licence === "cc-by";
    return h(
      "form",
      { className: "upload-form stack tight", onSubmit: (e) => { e.preventDefault(); s.submitUpload(); } },
      h("p", { className: "small muted" }, "Only use images you made, own, or have a licence for. Nothing is fetched from the web."),
      h(Field, { id: "upload-file", label: "Image (PNG, JPEG or WebP, up to 15 MB)" }, h("input", { id: "upload-file", type: "file", accept: "image/png,image/jpeg,image/webp", onChange: (e) => s.setUpload({ file: e.target.files[0] || null }) })),
      h(
        "div",
        { className: "row wrap story-fields" },
        h(Field, { id: "upload-licence", label: "Licence" }, h("select", { id: "upload-licence", value: upload.licence, onChange: (e) => s.setUpload({ licence: e.target.value }) }, LICENCES.map(([id, label]) => h("option", { key: id, value: id }, label)))),
        h(Field, { id: "upload-credit", label: needsCredit ? "Credit or licence details (required)" : "Credit (optional)" }, h("input", { id: "upload-credit", value: upload.credit, maxLength: 300, required: needsCredit, onChange: (e) => s.setUpload({ credit: e.target.value }) })),
        h(Field, { id: "upload-source", label: "Where it came from (optional link)" }, h("input", { id: "upload-source", type: "url", value: upload.sourceUrl, maxLength: 500, placeholder: "https://", onChange: (e) => s.setUpload({ sourceUrl: e.target.value }) })),
      ),
      h("label", { className: "check" }, h("input", { type: "checkbox", checked: upload.rights, onChange: (e) => s.setUpload({ rights: e.target.checked }) }), "I own this image or have a licence to use it in my videos."),
      upload.error && h(Notice, { kind: "error" }, upload.error),
      h(
        "div",
        { className: "row end" },
        h(Button, { ghost: true, onClick: s.cancelUpload, type: "button" }, "Cancel"),
        h(Button, { primary: true, type: "submit", disabled: !upload.file || !upload.rights || (needsCredit && !upload.credit.trim()) || upload.busy }, upload.busy ? "Uploading…" : "Upload and use"),
      ),
    );
  }

  function Library({ s }) {
    const { Button } = UI();
    return h(
      "div",
      { className: "stack tight library" },
      h("div", { className: "row between" }, h("strong", null, "This story’s images"), h(Button, { small: true, ghost: true, onClick: s.closeLibrary }, "Close")),
      !s.library && h("p", { className: "small muted", role: "status" }, "Loading…"),
      s.library && !s.library.length && h("p", { className: "small muted" }, "No images yet. Upload one, or preview scenes with AI pictures to add theirs."),
      s.library &&
        h(
          "div",
          { className: "library-grid", role: "list" },
          s.library.map((image) =>
            h(
              "button",
              { key: image.id, type: "button", role: "listitem", className: "library-item", onClick: () => s.chooseImage(image), title: `${LICENCE_LABEL[image.licence] || image.licence}${image.credit ? ` · ${image.credit}` : ""}` },
              h("img", { src: image.url, alt: image.name || "Image", loading: "lazy" }),
              h("span", { className: "small" }, image.source === "upload" ? image.name || "Upload" : "AI picture"),
            ),
          ),
        ),
    );
  }

  function TrimPanel({ s, scene, locked }) {
    const { Button } = UI();
    const info = scene.info;
    if (info.voice !== "ready" || !info.speechSeconds)
      return h("div", { className: "field" }, h("span", { className: "field-label" }, "Trim"), h("p", { className: "small muted" }, "Trim is available once this scene has a current voice. Preview it first."));
    const kept = info.wordTimes.filter((w) => w.kept).length;
    const number = (field, value) =>
      h("input", {
        id: `scene-${field}`,
        type: "number",
        min: 0,
        max: info.speechSeconds,
        step: 0.1,
        value: value ?? "",
        placeholder: field === "trimEnd" ? info.speechSeconds.toFixed(1) : "0",
        disabled: locked,
        onChange: (e) => s.editScene(scene.id, field, e.target.value === "" ? null : Number(e.target.value), 800),
      });
    return h(
      "div",
      { className: "field" },
      h("span", { className: "field-label" }, `Trim — keeps ${kept} of ${info.wordTimes.length} words · ${(info.spokenSeconds ?? info.speechSeconds).toFixed(1)} s of ${info.speechSeconds.toFixed(1)} s`),
      h(
        "p",
        { className: "trim-words", "aria-label": "Words kept by the trim" },
        info.wordTimes.map((w, i) => h("span", { key: i, className: w.kept ? "kept" : "cut", title: `${w.start.toFixed(2)}–${w.end.toFixed(2)} s` }, w.text, " ")),
      ),
      info.trimError && h(Notice, { kind: "error" }, info.trimError),
      h(
        "div",
        { className: "row wrap" },
        h("label", { htmlFor: "scene-trimStart", className: "small" }, "Start (s) "),
        number("trimStart", scene.trimStart || null),
        h("label", { htmlFor: "scene-trimEnd", className: "small" }, "End (s) "),
        number("trimEnd", scene.trimEnd),
        h(Button, { small: true, ghost: true, disabled: locked || (!scene.trimStart && scene.trimEnd == null), onClick: () => { s.editScene(scene.id, "trimStart", 0, 0); s.editScene(scene.id, "trimEnd", null, 0); } }, "Reset"),
      ),
      h("p", { className: "small muted" }, "Trim points snap to whole words: a word partly outside is left out."),
    );
  }

  function RenderPanel({ s }) {
    const { Button, Segments, VideoPreview } = UI();
    const c = s.video;
    const rendering = s.current.status === "rendering";
    const latest = s.renders[0];
    const bgId = (b) => b && (b.id || b.name || b.projectId);
    return h(
      "section",
      { className: "panel pad stack", "aria-labelledby": "render-heading" },
      h("h2", { id: "render-heading" }, "Background, music & render"),
      h(
        "div",
        { className: "field" },
        h("span", { className: "field-label" }, "Background (for scenes without their own image)"),
        h(
          "div",
          { className: "choice-grid", role: "group", "aria-label": "Background" },
          s.backgrounds.map((b) =>
            h(
              "button",
              {
                key: `${b.kind}:${b.id}`,
                type: "button",
                className: `choice bg-${b.kind === "bundled" ? b.id : b.kind}`,
                "aria-pressed": String(!!c.background && c.background.kind === b.kind && bgId(c.background) === b.id),
                disabled: s.jobRunning,
                onClick: () => s.editVideo("background", { kind: b.kind, id: b.id }),
              },
              h("strong", null, b.label),
              h("span", { className: "small" }, b.description),
            ),
          ),
        ),
      ),
      h(
        "div",
        { className: "row wrap story-fields" },
        h(
          "div",
          { className: "field" },
          h("label", { htmlFor: "story-music" }, "Music"),
          h(
            "select",
            { id: "story-music", value: c.music || "", disabled: s.jobRunning, onChange: (e) => s.editVideo("music", e.target.value || null) },
            h("option", { value: "" }, "No music"),
            s.music.map((m) => h("option", { key: m.id, value: m.id }, m.label)),
          ),
          !s.music.length && h("p", { className: "small muted" }, "Add royalty-free tracks to the server's music folder (STORY_MUSIC_DIR)."),
        ),
        h(
          "div",
          { className: "field" },
          h("label", { htmlFor: "story-captions" }, "Caption style (Classic visual style)"),
          h(
            "select",
            { id: "story-captions", value: c.captionPreset, disabled: s.jobRunning || !c.captions || !!c.stylePreset, onChange: (e) => s.editVideo("captionPreset", e.target.value) },
            s.captionPresets.map((p) => h("option", { key: p.id, value: p.id }, p.label)),
          ),
          h("label", { className: "check" }, h("input", { type: "checkbox", checked: c.captions, disabled: s.jobRunning, onChange: (e) => s.editVideo("captions", e.target.checked) }), "Burn in captions"),
        ),
      ),
      h(
        "div",
        { className: "field" },
        h("span", { className: "field-label" }, "Opening title card (first 2 seconds)"),
        h(Segments, {
          label: "Title card",
          items: [["title", "Title"], ["hook", "Hook"], ["none", "None"]].map(([id, label]) => ({ id, label, pressed: String(c.titleCard === id), disabled: s.jobRunning || !c.captions, pick: () => s.editVideo("titleCard", id) })),
        }),
      ),
      !s.canRender && s.noVoice && h(Notice, null, "Choose a voice in the Video panel above to preview and render."),
      s.current.preview?.error && h(Notice, { kind: "error" }, s.current.preview.error.message),
      s.current.previewStalled && h(Stalled),
      rendering && h(Progress, { value: s.current.renderJob.progress, label: s.current.renderJob.progress == null || s.current.renderJob.progress < 0.8 ? `Preparing scenes (voice and pictures)… ${pct(s.current.renderJob.progress)}` : "Joining scenes into your Short…" }),
      rendering && s.current.renderJob.stalled && h(Stalled),
      s.current.renderJob.error && h(Notice, { kind: "error" }, s.current.renderJob.error.message),
      s.actionError && h(Notice, { kind: "error" }, s.actionError),
      h(
        "div",
        { className: "row wrap end" },
        h(Button, { onClick: s.previewAll, icon: "play", disabled: s.jobRunning || !!s.busy || s.current.preview?.state === "queued" }, s.current.preview?.state === "queued" ? "Preview queued…" : "Preview all"),
        h(Button, { primary: true, icon: "video", onClick: s.render, disabled: !s.canRender }, s.renderLabel),
      ),
      s.current.preview?.state === "queued" && h(Progress, { value: null, label: "Making a quick preview of every scene…" }),
      s.previewAllUrl && h("video", { key: s.previewAllUrl, className: "scene-preview", controls: true, playsInline: true, src: s.previewAllUrl, "aria-label": "Preview of the whole video" }),
      latest &&
        h(
          "div",
          { className: "story-result stack" },
          h("h3", null, "Final Short"),
          h(VideoPreview, { url: latest.playUrl, label: "Rendered story Short" }),
          h(
            "div",
            { className: "row wrap" },
            h("a", { className: "btn", href: latest.downloadHref, download: latest.filename }, "Download MP4"),
            h(Button, { primary: true, icon: "upload", onClick: () => s.publish(latest) }, "Review & publish"),
            h("span", { className: "small muted" }, `${seconds(latest.durationSec)} · 1080×1920 · kept until ${latest.expiresLabel}`),
          ),
          s.renders.length > 1 &&
            h(
              "details",
              null,
              h("summary", { className: "small" }, `Earlier renders (${s.renders.length - 1})`),
              s.renders.slice(1).map((r) => h("p", { key: r.id, className: "small" }, h("a", { href: r.downloadHref, download: r.filename }, `${r.createdLabel} · ${seconds(r.durationSec)}`))),
            ),
        ),
    );
  }

  function StoryEditor({ v }) {
    const { Button, ErrorState } = UI();
    const s = v.story;
    if (s.loadError)
      return h("div", { className: "narrow" }, h(ErrorState, { title: "We couldn’t open this story.", message: s.loadError, retry: s.reload }));
    if (!s.current || !s.selected) return h("div", { className: "narrow" }, h("p", { role: "status", className: "muted" }, "Opening story…"));
    return h(
      "div",
      { className: "wide stack story-editor" },
      h(
        "div",
        { className: "row between wrap" },
        h(Button, { ghost: true, icon: "back", onClick: () => v.navigate("stories") }, "All stories"),
        h(Button, { ghost: true, icon: "trash", onClick: s.remove, disabled: s.jobRunning || !!s.busy }, "Delete story"),
      ),
      h("header", { className: "row between wrap" }, h("h1", { id: "page-title", tabIndex: -1 }, s.video.title || s.current.title), h(Badge, { status: s.current.status })),
      s.costLine && h("p", { className: "small muted" }, s.costLine),
      h(ScriptPanel, { s }),
      h("div", { className: "scene-editor" }, h(SceneList, { s }), h(SceneDetail, { s })),
      h(RenderPanel, { s }),
    );
  }

  root.ShortsStoryUI = { StoryStart, StoryList, StoryEditor };
})(window);
