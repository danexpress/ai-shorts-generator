/* Clipper Mode screens; all network/state operations remain in the page controller. */
(function (root) {
  "use strict";
  const h = (...args) => root.React.createElement(...args);
  const SITES = { content_rewards: "Content Rewards", vyro: "Vyro", clipping_net: "Clipping.net", other: "Other" };
  const PLATFORMS = { youtube: "YouTube", tiktok: "TikTok", x: "X", instagram: "Instagram" };
  const PLACEMENT = { none: "No disclosure rule", caption: "In the caption", on_screen: "On screen", both: "Caption and on screen" };
  const STATUS = { draft: "Draft", active: "Active", paused: "Paused", ended: "Ended" };
  const money = (n) => (n == null ? "—" : "$" + Number(n).toLocaleString(undefined, { maximumFractionDigits: 2 }));

  function errorBox(v) {
    const c = v.campaigns;
    return c.error && h("div", { className: "error-box", role: "alert" }, c.error);
  }

  function CampaignList({ v }) {
    const c = v.campaigns;
    return h(
      "div",
      { className: "narrow stack" },
      h(
        "header",
        { className: "row between" },
        h(
          "div",
          null,
          h("h1", { id: "page-title", tabIndex: -1 }, "Campaigns"),
          h("p", { className: "muted" }, "Paid clipping campaigns, their briefs and the footage they supply."),
        ),
        h("button", { className: "btn primary", onClick: v.newCampaign }, "New campaign"),
      ),
      errorBox(v),
      c.loading && !c.loaded && h("p", { role: "status" }, "Loading campaigns…"),
      c.loaded && !c.list.length && h("p", { className: "muted" }, "No campaigns yet. Paste a brief to start one."),
      c.list.map((item) =>
        h(
          "button",
          { key: item.id, className: "panel pad row between campaign-row", onClick: () => v.openCampaign(item.id) },
          h(
            "span",
            { className: "stack" },
            h("strong", null, item.name),
            h(
              "span",
              { className: "small muted" },
              `${SITES[item.platform]} · ${money(item.cpm)} CPM · cap ${money(item.max_payout_per_clip)} · ${item.sources.length} source${item.sources.length === 1 ? "" : "s"}`,
            ),
          ),
          h("span", { className: "badge" }, STATUS[item.status]),
        ),
      ),
    );
  }

  function input(v, key, label, type = "text", hint = null) {
    const f = v.campaigns.form;
    return h(
      "label",
      { className: "field", key },
      h("span", { className: "field-label" }, label, mark(v, key)),
      h("input", {
        type,
        value: f[key] == null ? "" : f[key],
        step: type === "number" ? "any" : undefined,
        disabled: v.campaigns.busy,
        onChange: (e) => v.editCampaignForm({ [key]: e.target.value }),
      }),
      hint && h("span", { className: "small muted" }, hint),
    );
  }
  function list(v, key, label, hint) {
    const f = v.campaigns.form;
    return h(
      "label",
      { className: "field", key },
      h("span", { className: "field-label" }, label, mark(v, key)),
      h("textarea", {
        rows: 2,
        value: (f[key] || []).join("\n"),
        disabled: v.campaigns.busy,
        onChange: (e) => v.editCampaignForm({ [key]: e.target.value.split(/\n/).map((x) => x.trim()).filter(Boolean) }),
      }),
      h("span", { className: "small muted" }, hint),
    );
  }
  function select(v, key, label, options) {
    return h(
      "label",
      { className: "field", key },
      h("span", { className: "field-label" }, label, mark(v, key)),
      h(
        "select",
        { value: v.campaigns.form[key], disabled: v.campaigns.busy, onChange: (e) => v.editCampaignForm({ [key]: e.target.value }) },
        Object.entries(options).map(([value, text]) => h("option", { key: value, value }, text)),
      ),
    );
  }
  function checkbox(v, key, label) {
    return h(
      "label",
      { className: "check-row", key },
      h("input", {
        type: "checkbox",
        checked: !!v.campaigns.form[key],
        disabled: v.campaigns.busy,
        onChange: (e) => v.editCampaignForm({ [key]: e.target.checked }),
      }),
      h("span", null, label, mark(v, key)),
    );
  }
  // After extraction each field says whether the brief stated it, so nothing is taken on trust.
  function mark(v, key) {
    const x = v.campaigns.extraction;
    if (!x) return null;
    return x.found.includes(key)
      ? h("span", { className: "badge small extracted" }, " from brief")
      : h("span", { className: "badge small missing" }, " not in brief");
  }

  function CampaignEdit({ v }) {
    const c = v.campaigns,
      f = c.form;
    if (!f) return null;
    return h(
      "div",
      { className: "narrow stack" },
      h(
        "header",
        null,
        h("h1", { id: "page-title", tabIndex: -1 }, c.currentId ? "Edit campaign" : "New campaign"),
        h("p", { className: "muted" }, "Paste the brief to draft the rules, then check every field before saving."),
      ),
      h("button", { className: "btn ghost", onClick: () => (c.currentId ? v.openCampaign(c.currentId) : v.navigate("campaigns")) }, "Back"),
      h(
        "section",
        { className: "panel pad stack" },
        h("h2", null, "Campaign brief"),
        h("textarea", {
          rows: 8,
          value: c.brief,
          placeholder: "Paste the whole brief from Content Rewards, Vyro, Clipping.net…",
          "aria-label": "Campaign brief",
          disabled: c.busy,
          onChange: (e) => v.setCampaignBrief(e.target.value),
        }),
        h(
          "div",
          { className: "row" },
          h("button", { className: "btn", disabled: c.busy || c.brief.trim().length < 20, onClick: v.extractBrief }, c.busy ? "Working…" : "Draft rules from brief"),
          h("span", { className: "small muted" }, "Uses one AI action. Nothing is saved until you click Save campaign."),
        ),
        c.extraction &&
          h(
            "div",
            { className: "notice", role: "status" },
            h("strong", null, `Draft from the brief: ${c.extraction.found.length} fields found. Check each one.`),
            c.extraction.notes.length > 0 && h("ul", null, c.extraction.notes.map((n, i) => h("li", { key: i }, n))),
          ),
      ),
      errorBox(v),
      h(
        "section",
        { className: "panel pad stack" },
        h("h2", null, "Basics"),
        input(v, "name", "Name"),
        select(v, "platform", "Clipping platform", SITES),
        input(v, "url", "Campaign link", "url"),
        select(v, "status", "Status", STATUS),
      ),
      h(
        "section",
        { className: "panel pad stack" },
        h("h2", null, "Pay"),
        input(v, "cpm", "CPM (per 1,000 views)", "number"),
        input(v, "max_payout_per_clip", "Max payout per clip", "number"),
        input(v, "min_views", "Minimum views to be paid", "number"),
      ),
      h(
        "section",
        { className: "panel pad stack" },
        h("h2", null, "Where and how long"),
        h(
          "div",
          { className: "stack" },
          h("span", { className: "field-label" }, "Allowed platforms", mark(v, "allowed_platforms")),
          Object.entries(PLATFORMS).map(([p, name]) =>
            h(
              "label",
              { className: "check-row", key: p },
              h("input", {
                type: "checkbox",
                checked: f.allowed_platforms.includes(p),
                disabled: c.busy,
                onChange: (e) =>
                  v.editCampaignForm({
                    allowed_platforms: e.target.checked ? [...f.allowed_platforms, p] : f.allowed_platforms.filter((x) => x !== p),
                  }),
              }),
              h("span", null, name),
            ),
          ),
          h("span", { className: "small muted" }, "None ticked means any platform."),
        ),
        input(v, "min_seconds", "Shortest clip (seconds)", "number"),
        input(v, "max_seconds", "Longest clip (seconds)", "number"),
        input(v, "repost_limit", "Posts of one clip per account", "number"),
        checkbox(v, "pre_approval", "Clips need pre-approval before posting"),
      ),
      h(
        "section",
        { className: "panel pad stack" },
        h("h2", null, "Smart Edit permissions"),
        h("p", { className: "small muted" }, "Untick anything the brief bans. Smart Edit won't add it, and a render that contains it is blocked."),
        checkbox(v, "allow_edits", "Edits: jump cuts, re-ordering and zooms"),
        checkbox(v, "allow_broll", "B-roll and overlays of any kind"),
        checkbox(v, "allow_stock", "Stock footage and photos"),
        checkbox(v, "allow_ai_images", "AI-generated images"),
        checkbox(v, "allow_music", "Added background music"),
        checkbox(v, "smart_edit", "Clip Factory: make this campaign's variants with Smart Edit (AI drafts use the daily AI budget)"),
      ),
      h(
        "section",
        { className: "panel pad stack" },
        h("h2", null, "Caption rules"),
        list(v, "required_text", "Required text", "One phrase per line, exactly as the caption must contain it."),
        list(v, "required_hashtags", "Required hashtags", "One per line, e.g. #brand"),
        list(v, "required_mentions", "Required @mentions", "One per line, e.g. @brand"),
        list(v, "required_links", "Required links", "One per line."),
        input(v, "disclosure_text", "Disclosure text", "text", "For example #ad or Paid partnership with Brand."),
        select(v, "disclosure_placement", "Disclosure placement", PLACEMENT),
        input(v, "disclosure_seconds", "Show the on-screen disclosure for (seconds)", "number"),
      ),
      h(
        "section",
        { className: "panel pad stack" },
        h("h2", null, "Other rules"),
        h(
          "label",
          { className: "field" },
          h("span", { className: "field-label" }, "Banned styles", mark(v, "banned_styles")),
          h("textarea", { rows: 3, value: f.banned_styles || "", disabled: c.busy, onChange: (e) => v.editCampaignForm({ banned_styles: e.target.value }) }),
          h("span", { className: "small muted" }, "Shown as a checklist before posting; these can't be checked automatically."),
        ),
        h(
          "label",
          { className: "field" },
          h("span", { className: "field-label" }, "Notes"),
          h("textarea", { rows: 3, value: f.notes || "", disabled: c.busy, onChange: (e) => v.editCampaignForm({ notes: e.target.value }) }),
        ),
      ),
      h(
        "div",
        { className: "row" },
        h("button", { className: "btn primary", disabled: c.busy || !String(f.name || "").trim(), onClick: v.saveCampaign }, "Save campaign"),
        c.extraction && h("span", { className: "small muted" }, "Saving confirms you checked the drafted rules."),
      ),
    );
  }

  function Rules({ result }) {
    if (!result) return null;
    const icon = { pass: "✓", fail: "×", manual: "!" };
    return h(
      "div",
      { className: "stack", role: "status" },
      h("strong", null, result.ok ? "Meets the brief" : "Doesn't meet the brief"),
      h(
        "ul",
        { className: "rule-list" },
        result.rules.map((r) => h("li", { key: r.rule, className: "rule-" + r.status }, `${icon[r.status]} ${r.message}`)),
      ),
    );
  }

  function CampaignDetail({ v }) {
    const c = v.campaigns;
    const campaign = c.list.find((x) => x.id === c.currentId);
    if (!campaign) return h("p", { role: "status" }, "Loading campaign…");
    const projects = v.campaignProjects || [];
    const named = (id) => projects.find((p) => p.id === id)?.name || "Deleted video";
    const used = new Set(c.list.flatMap((x) => x.sources));
    const available = projects.filter((p) => !used.has(p.id));
    const facts = [
      ["Platform", SITES[campaign.platform]],
      ["CPM", money(campaign.cpm)],
      ["Max per clip", money(campaign.max_payout_per_clip)],
      ["Minimum views", campaign.min_views == null ? "—" : campaign.min_views.toLocaleString()],
      ["Platforms", campaign.allowed_platforms.map((p) => PLATFORMS[p]).join(", ") || "Any"],
      ["Length", `${campaign.min_seconds ?? "any"}–${campaign.max_seconds ?? "any"} s`],
      ["Disclosure", campaign.disclosure_placement === "none" ? "None" : `"${campaign.disclosure_text}" · ${PLACEMENT[campaign.disclosure_placement]}`],
      ["Caption must include", [...campaign.required_text, ...campaign.required_hashtags, ...campaign.required_mentions, ...campaign.required_links].join(" · ") || "Nothing"],
      ["Pre-approval", campaign.pre_approval ? "Yes" : "No"],
      ["Posts per clip per account", campaign.repost_limit],
      [
        "Smart Edit bans",
        [
          [campaign.allow_edits, "edits"],
          [campaign.allow_broll, "B-roll"],
          [campaign.allow_stock, "stock"],
          [campaign.allow_ai_images, "AI images"],
          [campaign.allow_music, "music"],
        ]
          .filter(([allowed]) => allowed === false)
          .map(([, name]) => name)
          .join(", ") || "Nothing",
      ],
    ];
    return h(
      "div",
      { className: "narrow stack" },
      h(
        "header",
        { className: "row between" },
        h("div", null, h("h1", { id: "page-title", tabIndex: -1 }, campaign.name), h("span", { className: "badge" }, STATUS[campaign.status])),
        h(
          "div",
          { className: "row" },
          campaign.url && h("a", { className: "btn", href: campaign.url, target: "_blank", rel: "noopener noreferrer" }, "Open brief"),
          h("button", { className: "btn", onClick: () => v.editCampaign(campaign) }, "Edit"),
        ),
      ),
      h("button", { className: "btn ghost", onClick: () => v.navigate("campaigns") }, "All campaigns"),
      errorBox(v),
      root.ShortsSmartEditUI && h(root.ShortsSmartEditUI.CampaignAssets, { v, campaignId: campaign.id }),
      h(
        "section",
        { className: "panel pad" },
        h("dl", { className: "facts" }, facts.map(([k, val]) => h(root.React.Fragment, { key: k }, h("dt", null, k), h("dd", null, String(val))))),
        campaign.banned_styles && h("p", { className: "small" }, h("strong", null, "Banned: "), campaign.banned_styles),
      ),
      h(
        "section",
        { className: "panel pad stack" },
        h("h2", null, "Source footage"),
        h("p", { className: "small muted" }, "Videos you uploaded for this campaign. Each video belongs to one campaign, and its clips are checked against this brief."),
        !campaign.sources.length && h("p", { className: "muted" }, "No footage yet."),
        campaign.sources.map((id) =>
          h(
            "div",
            { key: id, className: "row between" },
            h("span", null, named(id)),
            h("button", { className: "btn sm ghost", disabled: c.busy, onClick: () => v.removeCampaignSource(id) }, "Remove"),
          ),
        ),
        available.length > 0 &&
          h(
            "label",
            { className: "field" },
            h("span", { className: "field-label" }, "Add an uploaded video"),
            h(
              "select",
              { value: "", disabled: c.busy, onChange: (e) => e.target.value && v.addCampaignSource(e.target.value) },
              h("option", { value: "" }, "Choose…"),
              available.map((p) => h("option", { key: p.id, value: p.id }, p.name)),
            ),
          ),
      ),
      h(CampaignAccounts, { v, campaign }),
      h(
        "section",
        { className: "panel pad stack" },
        h("h2", null, "Post renders"),
        h(
          "p",
          { className: "small muted" },
          "Choose the account, check the caption against the brief, then publish from Review & publish (connected accounts) or post by hand and log the live link. Every post is checked for brief rules, duplicates and the repost limit.",
        ),
        campaign.sources.every((id) => !(c.renders[id] || []).length) &&
          h("p", { className: "muted" }, "No renders yet. Open a source video, preview a clip and render it."),
        campaign.sources.flatMap((id) =>
          (c.renders[id] || []).map((r) => h(RenderPosting, { key: r.renderId, v, campaign, render: r })),
        ),
      ),
      h(CampaignPosts, { v, campaign }),
      h(
        "div",
        { className: "row" },
        h("button", { className: "btn ghost danger", disabled: c.busy, onClick: () => root.confirm?.("Delete this campaign? Its footage stays in Projects.") !== false && v.deleteCampaign(campaign.id) }, "Delete campaign"),
      ),
    );
  }


  function CampaignAccounts({ v, campaign }) {
    const c = v.campaigns,
      connected = (v.social?.accounts || []).filter(
        (a) => !campaign.accounts.some((m) => m.social_account_id === a.id),
      );
    const [handle, setHandle] = root.React.useState({ platform: "tiktok", text: "" });
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Accounts"),
      h(
        "p",
        { className: "small muted" },
        "Accounts that post for this campaign. Connected accounts can publish through the app; a handle is an account you post from by hand.",
      ),
      !campaign.accounts.length && h("p", { className: "muted" }, "No accounts yet."),
      campaign.accounts.map((a) =>
        h(
          "div",
          { key: a.id, className: "row between" },
          h("span", null, `${PLATFORMS[a.platform]} · ${a.handle}`, h("span", { className: "badge small" }, a.api ? " API" : " manual")),
          h("button", { className: "btn sm ghost", disabled: c.busy, onClick: () => v.removeCampaignAccount(a.id) }, "Remove"),
        ),
      ),
      connected.length > 0 &&
        h(
          "label",
          { className: "field" },
          h("span", { className: "field-label" }, "Add a connected account"),
          h(
            "select",
            {
              value: "",
              disabled: c.busy,
              onChange: (e) => {
                const a = connected.find((x) => x.id === e.target.value);
                if (a) v.addCampaignAccount({ platform: a.platform, socialAccountId: a.id });
              },
            },
            h("option", { value: "" }, "Choose…"),
            connected.map((a) => h("option", { key: a.id, value: a.id }, `${PLATFORMS[a.platform]} · ${a.label || a.account_name}`)),
          ),
        ),
      h(
        "div",
        { className: "row wrap" },
        h(
          "select",
          { value: handle.platform, "aria-label": "Platform", onChange: (e) => setHandle({ ...handle, platform: e.target.value }) },
          Object.entries(PLATFORMS).map(([p, name]) => h("option", { key: p, value: p }, name)),
        ),
        h("input", {
          value: handle.text,
          placeholder: "@handle you post from",
          "aria-label": "Handle",
          onChange: (e) => setHandle({ ...handle, text: e.target.value }),
        }),
        h(
          "button",
          {
            className: "btn sm",
            disabled: c.busy || !handle.text.trim(),
            onClick: () => {
              v.addCampaignAccount({ platform: handle.platform, handle: handle.text.trim() });
              setHandle({ ...handle, text: "" });
            },
          },
          "Add handle",
        ),
      ),
    );
  }

  function RenderPosting({ v, campaign, render }) {
    const c = v.campaigns,
      input = c.inputs[render.renderId] || { accountId: "", caption: "", liveUrl: "" },
      exported = c.exports?.[render.renderId],
      account = campaign.accounts.find((a) => a.id === input.accountId);
    return h(
      "div",
      { className: "panel pad stack" },
      h("strong", null, render.filename),
      h(
        "div",
        { className: "row wrap" },
        h(
          "select",
          { value: input.accountId, "aria-label": "Account", onChange: (e) => v.setCheckInput(render.renderId, { accountId: e.target.value }) },
          h("option", { value: "" }, campaign.accounts.length ? "Account…" : "Add an account first"),
          campaign.accounts.map((a) => h("option", { key: a.id, value: a.id }, `${PLATFORMS[a.platform]} · ${a.handle}`)),
        ),
        h("button", { className: "btn sm", disabled: c.busy || !account, onClick: () => v.checkRender(render.renderId) }, "Check against brief"),
        h("button", { className: "btn sm", disabled: c.busy || !account, onClick: () => v.exportForManualPost(render.renderId) }, "Prepare manual post"),
      ),
      h("textarea", {
        rows: 3,
        value: input.caption,
        placeholder: "The caption you will post",
        "aria-label": "Caption",
        onChange: (e) => v.setCheckInput(render.renderId, { caption: e.target.value }),
      }),
      h(Rules, { result: c.checks[render.renderId] }),
      exported &&
        h(
          "div",
          { className: "stack" },
          h(
            "div",
            { className: "row wrap" },
            h("a", { className: "btn sm", href: exported.downloadUrl, download: exported.filename }, "Download MP4"),
            h("button", { className: "btn sm", onClick: () => root.navigator?.clipboard?.writeText(input.caption) }, "Copy caption"),
          ),
          h(
            "div",
            { className: "row wrap" },
            h("input", {
              type: "url",
              value: input.liveUrl,
              placeholder: `Live ${account ? PLATFORMS[account.platform] : ""} link after you post`,
              "aria-label": "Live post link",
              onChange: (e) => v.setCheckInput(render.renderId, { liveUrl: e.target.value }),
            }),
            h(
              "button",
              { className: "btn sm primary", disabled: c.busy || !input.liveUrl.trim() || !input.caption.trim(), onClick: () => v.recordManualPost(render.renderId) },
              "Log post",
            ),
          ),
        ),
    );
  }

  function CampaignPosts({ v }) {
    const posts = v.campaigns.posts || [];
    return h(
      "section",
      { className: "panel pad stack" },
      h("h2", null, "Posts"),
      !posts.length && h("p", { className: "muted" }, "Nothing posted for this campaign yet."),
      posts.map((p) =>
        h(
          "div",
          { key: p.id, className: "row between" },
          h(
            "span",
            null,
            `${PLATFORMS[p.platform]} · ${p.handle || "removed account"} · ${new Date(p.created_at).toLocaleDateString()}`,
            h("span", { className: "badge small" }, ` ${p.method === "api" ? "API" : "manual"} · ${p.status}`),
          ),
          p.live_url && h("a", { href: p.live_url, target: "_blank", rel: "noopener noreferrer" }, "View post"),
        ),
      ),
    );
  }

  /* Shown in the clip editor when the project is a campaign's footage. */
  function EditorCampaignPanel({ v }) {
    const campaign = v.editorCampaign;
    if (!campaign) return null;
    const onScreen = ["on_screen", "both"].includes(campaign.disclosure_placement);
    return h(
      "div",
      { className: "panel pad stack campaign-panel" },
      h("strong", null, `Campaign: ${campaign.name}`),
      onScreen &&
        h(
          "label",
          { className: "check-row" },
          h("input", { type: "checkbox", checked: !!v.burnDisclosure, onChange: (e) => v.setBurnDisclosure(e.target.checked) }),
          h("span", null, `Burn in disclosure "${campaign.disclosure_text}" for the first ${campaign.disclosure_seconds} s`),
        ),
      h(Rules, { result: v.campaignCheck }),
      !v.campaignCheck && h("button", { className: "btn sm", onClick: v.checkClipBeforeRender }, "Check against brief"),
    );
  }

  root.ShortsCampaignUI = { CampaignList, CampaignEdit, CampaignDetail, EditorCampaignPanel, Rules };
})(window);
