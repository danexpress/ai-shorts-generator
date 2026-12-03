/* Social publishing UI; all network/state operations remain in the page controller. */
(function (root) {
  "use strict";
  const h = (...args) => root.React.createElement(...args);
  const names = { youtube: "YouTube", tiktok: "TikTok", x: "X", instagram: "Instagram" };
  function SocialAccounts({ v }) {
    const s = v.social || {};
    return h(
      "div",
      { className: "narrow stack" },
      h(
        "header",
        null,
        h("h1", { id: "page-title", tabIndex: -1 }, "Social Accounts"),
        h(
          "p",
          { className: "muted" },
          "Connect the accounts where you want to share your Shorts. You can connect several accounts per platform.",
        ),
      ),
      h(
        "button",
        { className: "btn ghost", onClick: () => v.navigate("settings") },
        "Back to Settings",
      ),
      h(
        "button",
        { className: "btn", disabled: s.loading || s.busy, onClick: v.loadSocialAccounts },
        "Refresh connections",
      ),
      s.error &&
        h(
          "div",
          { className: "error-box", role: "alert" },
          s.error,
          h("button", { className: "btn", onClick: v.loadSocialAccounts }, "Try again"),
        ),
      s.loading && h("p", { role: "status" }, "Loading connections…"),
      (s.platforms || []).map((p) => {
        const accounts = (s.accounts || []).filter((a) => a.platform === p.platform);
        return h(
          "section",
          { className: "panel pad stack", key: p.platform },
          h("h2", null, names[p.platform]),
          accounts.map((a) =>
            h(
              "div",
              { key: a.id, className: "stack social-account" },
              h(
                "div",
                { className: "row between" },
                h(
                  "div",
                  { className: "row" },
                  a.avatar_url &&
                    h("img", { src: a.avatar_url, alt: "", className: "avatar", referrerPolicy: "no-referrer" }),
                  h(
                    "div",
                    null,
                    h("strong", null, a.label || a.account_name),
                    h("p", { className: "small muted" }, [a.label ? a.account_name : null, a.username].filter(Boolean).join(" · ")),
                  ),
                ),
                h("span", { className: "badge" }, a.status === "connected" ? "Connected" : "Reconnect required"),
              ),
              h(
                "div",
                { className: "row wrap" },
                h("input", {
                  defaultValue: a.label || "",
                  placeholder: "Label, e.g. Clips account",
                  "aria-label": `Label for ${a.account_name}`,
                  maxLength: 80,
                  onBlur: (e) => e.target.value !== (a.label || "") && v.labelSocial(p.platform, a.id, e.target.value),
                }),
                a.status !== "connected" &&
                  h("button", { className: "btn sm primary", disabled: !p.enabled || s.busy, onClick: () => v.connectSocial(p.platform) }, "Reconnect"),
                h("button", { className: "btn sm", disabled: s.busy, onClick: () => v.disconnectSocial(p.platform, a.id) }, "Disconnect"),
              ),
            ),
          ),
          p.notice && h("p", { className: "small muted" }, p.notice),
          h(
            "button",
            { className: accounts.length ? "btn" : "btn primary", disabled: !p.enabled || s.busy, onClick: () => v.connectSocial(p.platform) },
            accounts.length ? `Connect another ${names[p.platform]} account` : `Connect ${names[p.platform]}`,
          ),
          accounts.length > 0 &&
            h("p", { className: "small muted" }, "To add another account, sign out of this one on the platform first, or the same account reconnects."),
        );
      }),
    );
  }
  function ScheduledControls({ v, batch, busy }) {
    const [value, setValue] = root.React.useState(v.msToLocalInput(batch.scheduled_at));
    return h(
      "div",
      { className: "notice column scheduled-batch" },
      h("strong", null, "Scheduled for " + new Date(batch.scheduled_at).toLocaleString()),
      h(
        "div",
        { className: "row wrap" },
        h("input", {
          type: "datetime-local",
          value,
          min: v.msToLocalInput(Date.now() + 120e3),
          max: v.msToLocalInput(Date.now() + 30 * 864e5),
          disabled: busy,
          onChange: (e) => setValue(e.target.value),
          "aria-label": "New scheduled date and time",
        }),
        h(
          "button",
          { className: "btn sm", disabled: busy || !value, onClick: () => v.reschedulePublish(batch, value) },
          "Reschedule",
        ),
        h(
          "button",
          { className: "btn sm ghost", disabled: busy, onClick: () => v.cancelScheduled(batch) },
          "Cancel scheduled posts",
        ),
      ),
    );
  }
  function PublishingHistory({ v }) {
    const state = v.publishing || {};
    if (!state.history?.length) return null;
    const status = {
      scheduled: "Scheduled",
      queued: "Waiting",
      uploading: "Uploading video…",
      processing: "Processing…",
      publishing: "Creating post…",
      published: "Published",
      failed: "Publishing failed",
    };
    return h(
      "section",
      { className: "panel pad stack", "aria-label": "Publishing History" },
      h("h2", null, "Publishing History"),
      state.history.map((batch) =>
        h(
          "div",
          { key: batch.id, className: "stack" },
          h(
            "p",
            { className: "small muted" },
            new Date(batch.created_at).toLocaleString(),
          ),
          batch.jobs.some((j) => j.status === "scheduled") &&
            h(ScheduledControls, { v, batch, busy: state.busy }),
          batch.jobs.map((job) =>
            h(
              "div",
              { key: job.id, className: "social-job" },
              h(
                "div",
                null,
                h("strong", null, names[job.platform]),
                job.account_name &&
                  h("p", { className: "small muted" }, job.account_name),
              ),
              h(
                "div",
                { className: "stack" },
                h(
                  "span",
                  {
                    className: "badge",
                    role:
                      job.status === "published" || job.status === "failed"
                        ? undefined
                        : "status",
                  },
                  (job.status === "published"
                    ? "✓ "
                    : job.status === "failed"
                      ? "× "
                      : "") + status[job.status],
                ),
                job.error_message_safe &&
                  h("p", { className: "small muted" }, job.error_message_safe),
                h(
                  "div",
                  { className: "row" },
                  job.platform_post_url &&
                    h(
                      "a",
                      {
                        className: "btn sm",
                        href: job.platform_post_url,
                        target: "_blank",
                        rel: "noopener noreferrer",
                      },
                      "View Post",
                    ),
                  job.status === "failed" &&
                    job.retryable &&
                    h(
                      "button",
                      {
                        className: "btn sm",
                        disabled: state.busy,
                        onClick: () => v.retrySocialJob(job),
                      },
                      "Retry " + names[job.platform],
                    ),
                  job.status === "failed" &&
                    [
                      "RECONNECT_REQUIRED",
                      "PERMISSION_REQUIRED",
                      "ACCOUNT_DISCONNECTED",
                    ].includes(job.error_code) &&
                    h(
                      "button",
                      {
                        className: "btn sm",
                        onClick: () => v.connectSocial(job.platform),
                      },
                      "Reconnect " + names[job.platform],
                    ),
                ),
              ),
            ),
          ),
        ),
      ),
    );
  }
  function instagramFields(v) {
    const settings = v.publishing.settings?.instagram || {};
    return h(
      root.React.Fragment,
      null,
      field(v, "instagram", "caption", "Instagram caption", true, 2200),
      field(v, "instagram", "hashtags", "Instagram hashtags"),
      h(
        "label",
        { className: "check" },
        h("input", {
          type: "checkbox",
          checked: settings.share_to_feed !== false,
          disabled: v.publishing.busy,
          onChange: (e) => v.editPublishSetting("instagram", "share_to_feed", e.target.checked),
        }),
        "Also show this Reel in your profile feed",
      ),
      h(
        "p",
        { className: "small muted" },
        "Business or Creator accounts only. Up to 30 hashtags and 20 @mentions.",
      ),
    );
  }
  function field(v, p, key, label, multiline = false, limit = null) {
    const c = v.publishing.copy[p] || {};
    const value = key === "hashtags" ? (c[key] || []).join(" ") : c[key] || "";
    const labelId = `social-${p}-${key}-label`,
      helpId = `social-${p}-${key}-help`;
    return h(
      "label",
      { className: "field", key: p + key },
      h("span", { className: "field-label", id: labelId }, label),
      h(multiline ? "textarea" : "input", {
        "aria-labelledby": labelId,
        "aria-describedby": limit || key === "hashtags" ? helpId : undefined,
        value,
        rows: multiline ? 4 : undefined,
        maxLength: limit || undefined,
        disabled: v.publishing.busy,
        onChange: (e) =>
          v.editSocialCopy(
            p,
            key,
            key === "hashtags"
              ? e.target.value.split(/[\s,]+/).filter(Boolean)
              : e.target.value,
          ),
        onBlur: () => v.saveSocialDraft(p),
      }),
      limit &&
        h(
          "span",
          { className: "small muted", id: helpId },
          `${value.length} / ${limit}`,
        ),
      key === "hashtags" &&
        h(
          "span",
          { className: "small muted", id: helpId },
          "Up to 5 relevant hashtags, each starting with #.",
        ),
    );
  }
  function toggle(v, p, key, label, disabled = false) {
    return h(
      "label",
      { className: "check-row", key: p + key },
      h("input", {
        type: "checkbox",
        checked: !!v.publishing.settings[p]?.[key],
        disabled: disabled || v.publishing.busy,
        onChange: (e) => v.editPublishSetting(p, key, e.target.checked),
      }),
      h("span", null, label),
    );
  }
  function Publish({ v }) {
    const state = v.publishing || {},
      social = v.social || {},
      busy = state.busy || state.loading;
    const selected = Object.keys(state.selected || {}).filter(
      (p) => state.selected[p],
    );
    const existing = (state.history || []).flatMap((b) => b.jobs);
    const remaining = (social.platforms || []).filter(
      (p) => !existing.some((j) => j.platform === p.platform),
    );
    // Scheduled posts are waiting, not in flight: other platforms can still be posted.
    const active = existing.some(
      (j) => !["published", "failed", "scheduled"].includes(j.status),
    );
    const when = state.when || { mode: "now", at: "" };
    const scheduling = when.mode === "schedule";
    const allDone =
      existing.length && existing.every((j) => j.status === "published");
    const tiktok = state.settings?.tiktok || {},
      creator = state.creator;
    const valid =
      selected.length &&
      selected.every((p) => {
        const c = state.copy?.[p] || {};
        if (p === "youtube") return c.title?.trim() && c.description?.trim();
        if (p === "tiktok")
          return (
            c.caption?.trim() &&
            creator &&
            tiktok.privacy &&
            tiktok.consent &&
            !(tiktok.brand_content && tiktok.privacy === "SELF_ONLY")
          );
        if (p === "instagram") return c.caption?.trim();
        return c.text?.trim();
      });
    return h(
      root.React.Fragment,
      null,
      h(
        "button",
        { className: "btn ghost mb-5", onClick: v.publishBack },
        v.result?.fromAutopost ? "Back to posting queue" : v.result?.storyId ? "Back to your story" : "Back to your Short",
      ),
      h(root.ShortsUI.PageHeader, {
        title: active
          ? "Publishing your Short"
          : allDone
            ? "Published Successfully"
            : existing.length
              ? "Publishing Results"
              : "Ready to Publish",
        description: active
          ? "Each platform is progressing independently. You can leave this screen; the jobs are saved."
          : allDone
            ? "Your Short is published to your selected accounts."
            : existing.length
              ? "Your results are saved. Retry only the accounts that need attention."
              : "Review the video and copy, then choose where to share it.",
      }),
      h(
        "div",
        { className: "editor" },
        h(
          "div",
          { className: "preview-stage" },
          h(root.ShortsUI.VideoPreview, {
            url: v.result?.url,
            label: "Short to publish",
          }),
        ),
        h(
          "div",
          { className: "stack" },
          state.error &&
            h(root.ShortsUI.ErrorState, {
              title: "Publishing needs your attention",
              message: state.error,
              retry: v.refreshPublish,
            }),
          h(PublishingHistory, { v }),
          remaining.length > 0 &&
            social.copy_available &&
            state.sourceTranscript &&
            h(
              "section",
              { className: "panel pad stack" },
              h("h2", null, "Review the transcript"),
              h(
                "p",
                { className: "small muted" },
                "Transcription currently uses demo data. Confirm that the saved transcript matches your video before generating copy. You can also write your own copy below.",
              ),
              h(
                "details",
                null,
                h("summary", null, "Saved clip transcript"),
                h("p", { className: "small" }, state.sourceTranscript),
              ),
              h(
                "label",
                { className: "check-row" },
                h("input", {
                  type: "checkbox",
                  checked: !!state.transcriptConfirmed,
                  disabled: busy,
                  onChange: (e) => v.confirmSocialTranscript(e.target.checked),
                }),
                "I reviewed the transcript and it matches this Short.",
              ),
            ),
          state.loading
            ? h(
                "div",
                {
                  className: "panel pad skeleton",
                  "aria-label": "Loading publishing settings",
                },
                h("p", null, "Loading publishing settings…"),
              )
            : remaining.length > 0 &&
                h(
                  root.React.Fragment,
                  null,
                  h(
                    "section",
                    { className: "panel pad stack" },
                    h(
                      "div",
                      { className: "row between" },
                      h("h2", null, "Publish to"),
                      h(
                        "button",
                        {
                          className: "btn sm",
                          onClick: () => v.navigate("socialAccounts"),
                        },
                        "Manage accounts",
                      ),
                    ),
                    remaining.map((p) => {
                      const choices = (social.accounts || []).filter(
                          (a) => a.platform === p.platform,
                        ),
                        account =
                          choices.find((a) => a.id === v.publishAccountId(p.platform)) ||
                          choices[0],
                        already = existing.some(
                          (j) => j.platform === p.platform,
                        ),
                        disabled =
                          busy ||
                          !p.enabled ||
                          account?.status !== "connected" ||
                          already;
                      return h(
                        "div",
                        { className: "social-target", key: p.platform },
                        h(
                          "label",
                          { className: "check-row" },
                          h("input", {
                            type: "checkbox",
                            disabled,
                            checked: !!state.selected[p.platform] && !already,
                            onChange: (e) =>
                              v.selectPublishPlatform(
                                p.platform,
                                e.target.checked,
                              ),
                          }),
                          h(
                            "span",
                            null,
                            h("strong", null, names[p.platform]),
                            h(
                              "span",
                              { className: "small muted block" },
                              already
                                ? "See publishing status below"
                                : account
                                  ? account.label || account.account_name
                                  : "No account connected",
                            ),
                          ),
                        ),
                        choices.length > 1 &&
                          !already &&
                          h(
                            "select",
                            {
                              value: account.id,
                              disabled: busy,
                              "aria-label": `${names[p.platform]} account`,
                              onChange: (e) => v.selectPublishAccount(p.platform, e.target.value),
                            },
                            choices.map((a) =>
                              h("option", { key: a.id, value: a.id }, a.label || a.account_name),
                            ),
                          ),
                        (!account || account.status !== "connected") &&
                          h(
                            "button",
                            {
                              className: "btn sm",
                              disabled: !p.enabled || busy || social.busy,
                              onClick: () => v.connectSocial(p.platform),
                            },
                            (account ? "Reconnect " : "Connect ") +
                              names[p.platform],
                          ),
                        p.notice &&
                          h(
                            "p",
                            { className: "small muted social-target-note" },
                            p.notice,
                          ),
                      );
                    }),
                  ),
                  !social.copy_available &&
                    h(
                      "p",
                      { className: "small muted" },
                      "AI copy generation is not enabled yet. You can write platform-specific copy below.",
                    ),
                  Object.keys(names)
                    .filter(
                      (p) =>
                        state.selected[p] &&
                        !existing.some((j) => j.platform === p),
                    )
                    .map((p) =>
                      h(
                        "section",
                        { className: "panel pad stack", key: p },
                        h(
                          "div",
                          { className: "row between" },
                          h("h2", null, names[p]),
                          h(
                            "button",
                            {
                              className: "btn sm",
                              disabled:
                                busy ||
                                !social.copy_available ||
                                !state.transcriptConfirmed,
                              onClick: () => v.generateSocialCopy(p),
                            },
                            "Regenerate " + names[p],
                          ),
                        ),
                        p === "youtube"
                          ? h(
                              root.React.Fragment,
                              null,
                              field(v, p, "title", "YouTube title", false, 100),
                              field(
                                v,
                                p,
                                "description",
                                "YouTube description",
                                true,
                                4800,
                              ),
                              field(v, p, "hashtags", "YouTube hashtags"),
                              h(
                                "label",
                                { className: "field" },
                                h(
                                  "span",
                                  { className: "field-label" },
                                  "YouTube visibility",
                                ),
                                h(
                                  "select",
                                  {
                                    value: state.settings.youtube.visibility,
                                    "aria-label": "YouTube visibility",
                                    disabled: busy,
                                    onChange: (e) =>
                                      v.editPublishSetting(
                                        p,
                                        "visibility",
                                        e.target.value,
                                      ),
                                  },
                                  ["private", "unlisted", "public"].map((o) =>
                                    h(
                                      "option",
                                      {
                                        key: o,
                                        value: o,
                                        disabled:
                                          o !== "private" &&
                                          social.platforms.find(
                                            (p) => p.platform === "youtube",
                                          )?.private_only,
                                      },
                                      o[0].toUpperCase() + o.slice(1),
                                    ),
                                  ),
                                ),
                              ),
                              toggle(
                                v,
                                p,
                                "made_for_kids",
                                "This video is made for kids",
                              ),
                              toggle(
                                v,
                                p,
                                "contains_synthetic_media",
                                "Contains realistic altered or synthetic content",
                              ),
                              toggle(
                                v,
                                p,
                                "use_thumbnail",
                                "Use the first video frame as a YouTube cover",
                              ),
                            )
                          : p === "tiktok"
                            ? h(
                                root.React.Fragment,
                                null,
                                field(
                                  v,
                                  p,
                                  "caption",
                                  "TikTok caption",
                                  true,
                                  2200,
                                ),
                                field(v, p, "hashtags", "TikTok hashtags"),
                                creator &&
                                  h(
                                    "p",
                                    { className: "small muted" },
                                    "Posting as " +
                                      creator.account_name +
                                      (creator.username
                                        ? " · @" + creator.username
                                        : ""),
                                  ),
                                state.creatorError &&
                                  h(
                                    "p",
                                    { role: "alert", className: "small" },
                                    state.creatorError,
                                  ),
                                h(
                                  "label",
                                  { className: "field" },
                                  h(
                                    "span",
                                    { className: "field-label" },
                                    "TikTok privacy",
                                  ),
                                  h(
                                    "select",
                                    {
                                      value: tiktok.privacy,
                                      "aria-label": "TikTok privacy",
                                      disabled: busy,
                                      disabled: !creator,
                                      onChange: (e) =>
                                        v.editPublishSetting(
                                          p,
                                          "privacy",
                                          e.target.value,
                                        ),
                                    },
                                    h(
                                      "option",
                                      { value: "" },
                                      "Choose privacy",
                                    ),
                                    (creator?.privacy_options || []).map((o) =>
                                      h(
                                        "option",
                                        { key: o, value: o },
                                        {
                                          PUBLIC_TO_EVERYONE: "Everyone",
                                          MUTUAL_FOLLOW_FRIENDS: "Friends",
                                          FOLLOWER_OF_CREATOR: "Followers",
                                          SELF_ONLY: "Only me",
                                        }[o] || o,
                                      ),
                                    ),
                                  ),
                                ),
                                toggle(
                                  v,
                                  p,
                                  "allow_comment",
                                  "Allow comments",
                                  !creator || creator.comment_disabled,
                                ),
                                toggle(
                                  v,
                                  p,
                                  "allow_duet",
                                  "Allow Duet",
                                  !creator || creator.duet_disabled,
                                ),
                                toggle(
                                  v,
                                  p,
                                  "allow_stitch",
                                  "Allow Stitch",
                                  !creator || creator.stitch_disabled,
                                ),
                                h(
                                  "details",
                                  null,
                                  h("summary", null, "Content disclosures"),
                                  h(
                                    "div",
                                    { className: "stack mt-3" },
                                    toggle(
                                      v,
                                      p,
                                      "brand_organic",
                                      "Promotes my own brand",
                                    ),
                                    toggle(
                                      v,
                                      p,
                                      "brand_content",
                                      "Paid partnership / third-party brand",
                                      tiktok.privacy === "SELF_ONLY",
                                    ),
                                    toggle(
                                      v,
                                      p,
                                      "is_aigc",
                                      "AI-generated or significantly AI-altered content",
                                    ),
                                    tiktok.brand_organic &&
                                      h(
                                        "p",
                                        { className: "small muted" },
                                        "TikTok will label this as Promotional content.",
                                      ),
                                    tiktok.brand_content &&
                                      h(
                                        "p",
                                        { className: "small muted" },
                                        "TikTok will label this as Paid partnership. This cannot be private.",
                                      ),
                                  ),
                                ),
                                h(
                                  "label",
                                  { className: "check-row" },
                                  h("input", {
                                    type: "checkbox",
                                    checked: !!tiktok.consent,
                                    onChange: (e) =>
                                      v.editPublishSetting(
                                        p,
                                        "consent",
                                        e.target.checked,
                                      ),
                                  }),
                                  h(
                                    "span",
                                    null,
                                    "By posting, I agree to TikTok’s ",
                                    h(
                                      "a",
                                      {
                                        href: "https://www.tiktok.com/legal/page/global/music-usage-confirmation/en",
                                        target: "_blank",
                                        rel: "noopener noreferrer",
                                      },
                                      "Music Usage Confirmation",
                                    ),
                                    tiktok.brand_content &&
                                      h(
                                        root.React.Fragment,
                                        null,
                                        " and ",
                                        h(
                                          "a",
                                          {
                                            href: "https://www.tiktok.com/legal/page/global/bc-policy/en",
                                            target: "_blank",
                                            rel: "noopener noreferrer",
                                          },
                                          "Branded Content Policy",
                                        ),
                                      ),
                                  ),
                                ),
                              )
                            : p === "instagram"
                              ? instagramFields(v)
                              : field(v, p, "text", "X post", true, 280),
                      ),
                    ),
                  h(
                    "fieldset",
                    { className: "field publish-when" },
                    h("legend", { className: "field-label" }, "When to post"),
                    h(
                      "div",
                      { className: "segmented", role: "group", "aria-label": "When to post" },
                      [["now", "Post now"], ["schedule", "Schedule"]].map(([mode, label]) =>
                        h(
                          "button",
                          {
                            key: mode,
                            type: "button",
                            className: "segment",
                            "aria-pressed": String(when.mode === mode),
                            disabled: busy,
                            onClick: () => v.setPublishWhen({ mode }),
                          },
                          label,
                        ),
                      ),
                    ),
                    scheduling &&
                      h(
                        "label",
                        { className: "stack compact-stack" },
                        h("span", { className: "small muted" }, "Date and time (your timezone)"),
                        h("input", {
                          type: "datetime-local",
                          value: when.at,
                          min: v.msToLocalInput(Date.now() + 120e3),
                          max: v.msToLocalInput(Date.now() + 30 * 864e5),
                          disabled: busy,
                          onChange: (e) => v.setPublishWhen({ at: e.target.value }),
                          "aria-label": "Scheduled date and time",
                        }),
                      ),
                  ),
                  h(
                    "div",
                    { className: "publish-actions" },
                    h(
                      "button",
                      {
                        className: "btn",
                        disabled:
                          busy ||
                          !social.copy_available ||
                          !state.transcriptConfirmed ||
                          active,
                        onClick: () => v.generateSocialCopy(),
                      },
                      state.busy ? "Working…" : "Regenerate All Copy",
                    ),
                    h(
                      "button",
                      {
                        className: "btn primary",
                        disabled:
                          busy ||
                          !valid ||
                          active ||
                          (scheduling && !when.at) ||
                          selected.some((p) =>
                            existing.some((j) => j.platform === p),
                          ),
                        onClick: v.publishEverywhere,
                      },
                      state.busy
                        ? "Working…"
                        : scheduling
                          ? "Schedule Posts"
                          : "Publish Everywhere",
                    ),
                  ),
                  h(
                    "p",
                    { className: "small muted" },
                    scheduling
                      ? "Posts go out automatically at the chosen time. You can reschedule or cancel them until then. Review all selected copy first."
                      : "Publishing starts only when you click Publish Everywhere. Review all selected copy before posting.",
                  ),
                ),
        ),
      ),
    );
  }

  /* ---------- Auto-posting queue ---------- */
  const TIKTOK_PRIVACY = {
    PUBLIC_TO_EVERYONE: "Everyone",
    MUTUAL_FOLLOW_FRIENDS: "Friends",
    FOLLOWER_OF_CREATOR: "Followers",
    SELF_ONLY: "Only me",
  };
  function autopostStatus(item) {
    if (item.status === "failed") return ["Failed", "failed"];
    if (item.status === "queued")
      return item.copy_ready ? ["Ready", "ready"] : ["Writing captions…", "busy"];
    const jobs = item.batch?.jobs || [];
    if (!jobs.length) return ["Canceled", "done"];
    if (jobs.every((j) => j.status === "published")) return ["Posted", "done"];
    if (jobs.some((j) => j.status === "failed")) return ["Needs attention", "failed"];
    if (jobs.every((j) => j.status === "scheduled")) return ["Scheduled", "ready"];
    return ["Posting…", "busy"];
  }
  function check(label, checked, onChange, disabled, key) {
    return h(
      "label",
      { className: "check-row", key },
      h("input", {
        type: "checkbox",
        checked: !!checked,
        disabled,
        onChange: (e) => onChange(e.target.checked),
      }),
      h("span", null, label),
    );
  }
  function AutopostSettings({ v }) {
    const a = v.autopost,
      f = a.form,
      social = v.social || {},
      busy = a.busy;
    const order = Object.keys(names);
    const connected = (p) =>
      (social.accounts || []).some((x) => x.platform === p && x.status === "connected");
    const privateOnly = (social.platforms || []).find((p) => p.platform === "youtube")?.private_only;
    const privacyOptions = a.creator?.privacy_options?.length
      ? a.creator.privacy_options
      : Object.keys(TIKTOK_PRIVACY);
    const setPlatform = (p, on) =>
      v.editAutopost({
        platforms: on
          ? [...f.platforms, p].sort((x, y) => order.indexOf(x) - order.indexOf(y))
          : f.platforms.filter((x) => x !== p),
      });
    const yt = (patch) => v.editAutopost({ youtube: { ...f.youtube, ...patch } });
    const tt = (patch) => v.editAutopost({ tiktok: { ...f.tiktok, ...patch } });
    const tiktokMissing = f.platforms.includes("tiktok") && (!f.tiktok.privacy || !f.tiktok.consent);
    return h(
      "section",
      { className: "panel pad stack", "aria-labelledby": "autopost-settings" },
      h("h2", { id: "autopost-settings" }, "Posting times"),
      h(
        "p",
        { className: "small muted" },
        "Each queued Short takes the next free time. Changes apply to Shorts not yet handed to the platforms; queued times stay as they are.",
      ),
      h(
        "div",
        { className: "row wrap" },
        f.slots.map((slot, i) =>
          h(
            "div",
            { className: "row", key: i },
            h("input", {
              type: "time",
              value: slot,
              disabled: busy,
              "aria-label": `Posting time ${i + 1}`,
              onChange: (e) =>
                v.editAutopost({ slots: f.slots.map((x, j) => (j === i ? e.target.value : x)) }),
            }),
            f.slots.length > 1 &&
              h(
                "button",
                {
                  className: "btn sm ghost",
                  disabled: busy,
                  "aria-label": `Remove ${slot}`,
                  onClick: () => v.editAutopost({ slots: f.slots.filter((_, j) => j !== i) }),
                },
                "×",
              ),
          ),
        ),
        f.slots.length < 12 &&
          h(
            "button",
            {
              className: "btn sm",
              disabled: busy,
              onClick: () => v.editAutopost({ slots: [...f.slots, "12:00"] }),
            },
            "Add a time",
          ),
      ),
      h(
        "label",
        { className: "field" },
        h("span", { className: "field-label" }, "Time zone"),
        h("input", {
          value: f.timezone,
          disabled: busy,
          onChange: (e) => v.editAutopost({ timezone: e.target.value.trim() }),
        }),
        h("span", { className: "small muted" }, "An IANA name, for example America/New_York."),
      ),
      h("h3", null, "Post to"),
      order
        .filter((p) => (social.platforms || []).some((x) => x.platform === p && x.enabled))
        .map((p) =>
          check(
            names[p] + (connected(p) ? "" : " (not connected)"),
            f.platforms.includes(p),
            (on) => setPlatform(p, on),
            busy || (!connected(p) && !f.platforms.includes(p)),
            p,
          ),
        ),
      !(social.accounts || []).length &&
        h(
          "button",
          { className: "btn sm", onClick: () => v.navigate("socialAccounts") },
          "Connect accounts",
        ),
      f.platforms.includes("youtube") &&
        h(
          "div",
          { className: "panel pad stack" },
          h("h3", null, "YouTube"),
          h(
            "label",
            { className: "field" },
            h("span", { className: "field-label" }, "Visibility"),
            h(
              "select",
              { value: f.youtube.visibility, disabled: busy, onChange: (e) => yt({ visibility: e.target.value }) },
              ["public", "unlisted", "private"].map((o) =>
                h(
                  "option",
                  { key: o, value: o, disabled: o !== "private" && privateOnly },
                  o[0].toUpperCase() + o.slice(1),
                ),
              ),
            ),
            privateOnly &&
              h(
                "span",
                { className: "small muted" },
                "Until Google audits this app, YouTube keeps its uploads private.",
              ),
          ),
          check("These videos are made for kids", f.youtube.made_for_kids, (on) => yt({ made_for_kids: on }), busy),
          check(
            "They contain realistic altered or synthetic content",
            f.youtube.contains_synthetic_media,
            (on) => yt({ contains_synthetic_media: on }),
            busy,
          ),
        ),
      f.platforms.includes("tiktok") &&
        h(
          "div",
          { className: "panel pad stack" },
          h("h3", null, "TikTok"),
          h(
            "label",
            { className: "field" },
            h("span", { className: "field-label" }, "Who can see these posts"),
            h(
              "select",
              { value: f.tiktok.privacy, disabled: busy, onChange: (e) => tt({ privacy: e.target.value }) },
              h("option", { value: "", disabled: true }, "Choose…"),
              privacyOptions.map((o) => h("option", { key: o, value: o }, TIKTOK_PRIVACY[o] || o)),
            ),
          ),
          check("Allow comments", f.tiktok.allow_comment, (on) => tt({ allow_comment: on }), busy || a.creator?.comment_disabled),
          check("Allow Duet", f.tiktok.allow_duet, (on) => tt({ allow_duet: on }), busy || a.creator?.duet_disabled),
          check("Allow Stitch", f.tiktok.allow_stitch, (on) => tt({ allow_stitch: on }), busy || a.creator?.stitch_disabled),
          check("Label as AI-generated content", f.tiktok.is_aigc, (on) => tt({ is_aigc: on }), busy),
          check(
            "I agree to TikTok's Music Usage Confirmation for every auto-posted Short",
            f.tiktok.consent,
            (on) => tt({ consent: on }),
            busy,
          ),
        ),
      f.platforms.includes("x") &&
        h("p", { className: "small muted" }, "X posts use the AI-written post text. Each X post is a paid API call."),
      h(
        "div",
        { className: "row" },
        h(
          "button",
          {
            className: "btn primary",
            disabled: busy || !a.dirty || !f.slots.length || !f.platforms.length || tiktokMissing,
            onClick: v.saveAutopostSettings,
          },
          busy ? "Saving…" : "Save posting settings",
        ),
        tiktokMissing &&
          h("span", { className: "small muted" }, "Choose TikTok visibility and agree to its terms."),
      ),
    );
  }
  function AutopostQueue({ v }) {
    const a = v.autopost,
      items = a.data?.items || [];
    const button = (label, onClick, ghost) =>
      h("button", { className: "btn sm" + (ghost ? " ghost" : ""), disabled: a.busy, onClick }, label);
    return h(
      "section",
      { className: "panel pad stack", "aria-labelledby": "autopost-queue" },
      h("h2", { id: "autopost-queue" }, "Queue"),
      !items.length &&
        h("p", { className: "muted" }, "Nothing queued. Pick Shorts below to fill your posting times."),
      items.map((item) => {
        const [label, tone] = autopostStatus(item);
        const jobs = item.batch?.jobs || [];
        const removable =
          item.status !== "scheduled" ||
          jobs.every((j) => ["scheduled", "published", "failed"].includes(j.status));
        const finished = jobs.length > 0 && jobs.every((j) => j.status !== "scheduled");
        return h(
          "div",
          { key: item.id, className: "social-job" },
          h(
            "div",
            { className: "stack" },
            h("strong", null, item.title),
            h(
              "p",
              { className: "small muted" },
              new Date(item.batch?.scheduled_at || item.slot_at).toLocaleString([], {
                weekday: "short",
                month: "short",
                day: "numeric",
                hour: "numeric",
                minute: "2-digit",
              }),
            ),
          ),
          h(
            "div",
            { className: "stack" },
            h("span", { className: "badge", role: tone === "busy" ? "status" : undefined }, label),
            item.error_message_safe &&
              h("p", { className: "small muted" }, item.error_message_safe),
            jobs.map((j) =>
              h(
                "p",
                { key: j.id, className: "small" },
                names[j.platform] + ": ",
                j.platform_post_url
                  ? h("a", { href: j.platform_post_url, target: "_blank", rel: "noopener noreferrer" }, "View post")
                  : j.status === "failed"
                    ? j.error_message_safe || "Failed"
                    : j.status,
              ),
            ),
            h(
              "div",
              { className: "row wrap" },
              item.status !== "scheduled" && item.url && button("Edit captions", () => v.editAutopostCopy(item)),
              item.status === "scheduled" &&
                item.url &&
                jobs.some((j) => j.status === "failed") &&
                button("Open publishing", () => v.editAutopostCopy(item)),
              item.status === "failed" && button("Retry", () => v.retryAutopost(item)),
              removable && button(finished ? "Clear" : "Remove", () => v.removeAutopost(item), true),
            ),
          ),
        );
      }),
    );
  }
  function AutopostPicker({ v }) {
    const a = v.autopost,
      candidates = a.data?.candidates || [];
    const count = Object.values(a.selected).filter(Boolean).length;
    const ready = !!a.data?.settings && !a.dirty;
    return h(
      "section",
      { className: "panel pad stack", "aria-labelledby": "autopost-pick" },
      h("h2", { id: "autopost-pick" }, "Add Shorts"),
      !candidates.length &&
        h(
          "p",
          { className: "muted" },
          "No rendered Shorts are waiting. Render a Short and it appears here (renders are kept for 7 days).",
        ),
      candidates.length > 1 &&
        check("Select all", count === candidates.length, (on) => v.selectAllAutopost(on), a.busy),
      candidates.map((c) =>
        h(
          "label",
          { key: c.render_id, className: "check-row" },
          h("input", {
            type: "checkbox",
            checked: !!a.selected[c.render_id],
            disabled: a.busy,
            onChange: (e) => v.selectAutopost(c.render_id, e.target.checked),
          }),
          h(
            "span",
            null,
            h("strong", null, c.title),
            h(
              "span",
              { className: "small muted" },
              ` · ${c.project_name} · ${Math.round(c.duration_sec)} s · ${c.resolution}p`,
            ),
          ),
        ),
      ),
      candidates.length > 0 &&
        h(
          root.React.Fragment,
          null,
          check(
            "Post these Shorts automatically at my posting times, with AI-written captions. I own these videos or have the rights to post them.",
            a.approved,
            (on) => v.approveAutopost(on),
            a.busy,
          ),
          h(
            "div",
            { className: "row" },
            h(
              "button",
              {
                className: "btn primary",
                disabled: a.busy || !count || !a.approved || !ready,
                onClick: v.queueAutopost,
              },
              count > 1 ? `Queue ${count} Shorts` : "Queue Short",
            ),
            !ready && h("span", { className: "small muted" }, "Save your posting settings first."),
          ),
          h(
            "p",
            { className: "small muted" },
            "Captions are written right away. You can edit them until about 15 minutes before each post.",
          ),
        ),
    );
  }
  function Autopost({ v }) {
    const a = v.autopost || {};
    return h(
      "div",
      { className: "narrow stack" },
      h(
        "header",
        null,
        h("h1", { id: "page-title", tabIndex: -1 }, "Posting queue"),
        h("p", { className: "muted" }, "Pick Shorts once and they post on their own at your posting times."),
      ),
      a.error &&
        h(
          "div",
          { className: "error-box", role: "alert" },
          a.error,
          h("button", { className: "btn", onClick: v.loadAutopost }, "Try again"),
        ),
      a.loading && !a.data && h("p", { role: "status" }, "Loading your queue…"),
      a.form && h(AutopostSettings, { v }),
      a.data && h(AutopostQueue, { v }),
      a.data && h(AutopostPicker, { v }),
    );
  }
  root.ShortsSocialUI = { SocialAccounts, Publish, PublishingHistory, Autopost };
})(window);
