# YouTube Shorts Automation Factory: AI Tools & Software Workflows

A GitHub Actions pipeline that researches a trending AI tool, writes a loop-ready script, records real UI
captures and workflow cards, voices it, scores it, and **schedules tomorrow's Short** with native captions,
auto-dubbing language signals and localized metadata. A second job replies to your comments every 2 hours.

```
10:00 UTC daily ─► research ─► script ─► voice + .srt ─► visuals ─► render ─► quality gate (>= 8.0/10)
                                                                                   │ pass
                          tomorrow 17:00 UTC (publishAt) ◄── upload + captions + localizations ◄┘
every 2 hours  ─► read new comments ─► reply once to each ─► save IDs to data/replied_comments.json
```

## Read this first (honest caveats)

1. **Unverified API projects lock uploads to private.** Videos uploaded through the API by a Google Cloud project
   that has not passed YouTube's *API Services audit* are locked private, and a locked video will **not** go public at
   its `publishAt` time. Until you pass the audit (YouTube API Services "Audit and Quota Extension" form), publish the
   scheduled videos manually in Studio. Everything else in this repo works either way.
2. **Monetization policy.** YouTube's "inauthentic content" rules target mass-produced, repetitive videos. This pipeline
   builds unique visuals and original commentary per video, but a fully automated, templated channel can still be
   demonetized. Watch your Studio notifications, and spot-check videos before they go live.
3. **Auto-dubbing is a channel-level YouTube feature**, not an API flag. We set `defaultLanguage` and `defaultAudioLanguage`
   to `en` and upload localized titles/descriptions; YouTube decides when dubbed audio appears (it may not be available to
   every channel yet).
4. **The API cannot pin comments.** The pipeline posts the first comment (or queues it until the video is public);
   pin it yourself in Studio if you want it pinned.
5. **vidIQ's API is access-limited.** The vidIQ endpoint is configurable in `config/niche_config.yaml`
   (`research.vidiq`). If the key is missing, the endpoint rejects the call, or credits run out, research silently falls
   back to the YouTube outlier score. It never crashes the run.
6. **Cost/limits.** Everything uses free tiers (Gemini, Groq, YouTube API quota, GitHub Actions minutes). A run takes
   roughly 10-20 minutes; private repos get 2,000 free Actions minutes per month.

## What's in the repo

```
.github/workflows/  daily_next_day_factory.yml, comment_responder_agent.yml
config/             niche_config.yaml (all settings), prompts.yaml (system prompts for the 8 agents)
agents/             1 demand_research  2 hook_script  3 visual_demo  4 voice_audio  5 video_assembler
                    6 viral_quality_gate  7 youtube_scheduler  8 comment_engagement
utils/              llm_client (Gemini 2.5 Flash -> Groq fallback), state_manager, sfx_generator, youtube_auth
scripts/            get_refresh_token.py (one-time helper)
data/               topic_ledger.json, production_logs.json, replied_comments.json  (auto-committed state)
assets/fonts/       optional: drop a bold .ttf/.woff2 here to brand the on-screen cards
orchestrator.py     state machine for agents 1-7
```

## Setup, step by step

### 1. Put the code in a GitHub repository
Create a new repository, unzip this project, and upload everything (**Add file -> Upload files**). The `.github` folder
is hidden on some systems; if it does not upload, use **Add file -> Create new file**, type the path
`.github/workflows/daily_next_day_factory.yml`, and paste the file contents. Repeat for the second workflow.
Then open **Settings -> Actions -> General -> Workflow permissions** and choose **Read and write permissions**.

### 2. Get your API keys
| Secret | Where to get it |
|---|---|
| `GEMINI_API_KEY` | aistudio.google.com -> *Get API key* (free tier) |
| `GROQ_API_KEY` *(optional fallback)* | console.groq.com -> API Keys (free tier) |
| `YOUTUBE_API_KEY` | Google Cloud Console -> *APIs & Services -> Credentials -> Create credentials -> API key* |
| `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET` | Credentials -> *Create credentials -> OAuth client ID -> Desktop app* |
| `YOUTUBE_REFRESH_TOKEN` | Step 3 below |
| `VIDIQ_API_KEY` *(optional)* | your vidIQ account, if your plan includes API access |
| `MY_CHANNEL_ID` *(optional)* | Studio -> Settings -> Channel -> Advanced -> Channel ID (auto-detected if omitted) |

In the same Google Cloud project, enable **YouTube Data API v3** (*APIs & Services -> Library*).
If you already have an OAuth client and token from another project, you can reuse them: the code also reads
`YOUTUBE_WEB_CLIENT_ID` / `YOUTUBE_WEB_CLIENT_SECRET`. The refresh token must have been issued with the
`youtube.force-ssl` scope (see step 3), otherwise caption and comment calls will fail with a 403.

### 3. Create a non-expiring refresh token (`youtube.force-ssl` scope)
1. **Switch the OAuth consent screen from "Testing" to "In production"** (*Google Auth Platform -> Audience -> Publish app*).
   Tokens issued while an app is in *Testing* expire after 7 days. Production works for your own account even if Google
   shows an "unverified app" notice.
2. Download your OAuth client JSON as `client_secret.json`, then on a computer with a browser run:
   ```bash
   pip install google-auth-oauthlib
   python scripts/get_refresh_token.py client_secret.json
   ```
   Sign in with the channel's Google account and approve. Copy the printed `REFRESH_TOKEN`.
   (The scope used is `https://www.googleapis.com/auth/youtube.force-ssl`, required by `captions().insert()` and `comments().insert()`.)

### 4. Add the GitHub Secrets
*Repo -> Settings -> Secrets and variables -> Actions -> New repository secret*, one per row of the table above.

### 5. One-time YouTube Studio check (auto-dubbing)
*Studio -> Settings -> Channel -> Advanced settings -> Allow automatic dubbing* (enable it if it is available to you).

### 6. Test safely, then go live
1. *Actions -> Daily Next-Day Short Factory -> Run workflow*, tick **dry_run**. This researches, renders and scores a
   Short without uploading. Download the `next-day-short` artifact (video, `.srt` files, `script.json`, `quality_report.json`) and watch it.
2. Run it again with dry_run unticked. After it finishes, open Studio -> Content and confirm on the new video:
   *Visibility = Scheduled* for tomorrow, **Subtitles** shows English plus up to 4 more tracks, and **Title & description ->
   Add translation** shows the localized versions.
3. From now on the 10:00 UTC schedule does this daily. The comment agent runs every 2 hours with no further setup.

Locally (optional): `pip install -r requirements.txt && python -m playwright install chromium`, install `ffmpeg`, export the
secrets as environment variables, then `python orchestrator.py --dry-run`.

## Configuration cheat sheet (`config/niche_config.yaml`)
| Setting | Effect |
|---|---|
| `publishing.primary_slot_utc` / `alt_slot_utc` / `rotate_slots` | tomorrow's publish time (default 17:00Z = 12:00 PM EST) |
| `languages.caption_languages`, `max_caption_tracks` | priority-ordered; first (max - 1) are uploaded with English |
| `quality.pass_threshold`, `max_regeneration_attempts`, `max_topics_tried` | the 8.0 gate, 3 regenerations per topic, up to 3 topics |
| `audio.voices`, `rate` | edge-tts voice (`en-US-AndrewMultilingualNeural` / `en-US-BrianNeural`), speed `+2%` |
| `research.*` | sources, outlier threshold (3.0x), vidIQ credit limits, de-duplication thresholds |
| `comments.max_replies_per_run`, `max_replies_per_day` | reply volume and quota protection |

## YouTube API quota (10,000 units/day by default)
Upload 1,600 + 5 caption tracks x 400 = 2,000 + first comment 50 + research searches (4 x 100) is about 4,050 units a day.
Each comment reply costs 50, so `max_replies_per_day: 80` (4,000 units) keeps the upload safe. Quota resets at midnight Pacific.

## Troubleshooting
| Symptom | Fix |
|---|---|
| `403 insufficientPermissions` on captions/comments | refresh token lacks `youtube.force-ssl`; redo step 3 |
| `invalid_grant` | token expired (app still in *Testing*) or revoked; publish the app, redo step 3 |
| Video stays private after `publishAt` | API project not audited (caveat 1); publish manually or request the audit |
| `quotaExceeded` | lower `max_replies_per_day`, or request a quota extension |
| Web scenes show cards instead of the tool's site | the site blocked the headless browser; this is automatic and expected sometimes |
| Run rejected every topic | open `quality_report.json` in the artifact; tune `config/prompts.yaml` |
| Scheduled workflows stop | GitHub pauses schedules after 60 days without repo activity; the daily state commits prevent this |

## How the agents work (short version)
1. **Demand research**: YouTube outlier scan (views / max(subs, 1000) >= 3x), Hacker News Show HN, GitHub Trending, Google Trends,
   optional vidIQ validation; Gemini turns the signals into briefs; duplicates are removed by embeddings against `topic_ledger.json`;
   each tool's official page is fetched so scripts stay grounded in real facts.
2. **Hook & script**: 12 scenes of 6-9 words, 3-step micro-workflow, comment prompt, and a last line that flows into the hook.
3. **Visuals**: Playwright captures the tool's real site (with spotlight boxes) or renders dark-mode cards (terminal, split, nodes, compare, stat); FFmpeg `zoompan` adds motion at 60fps. The lower caption zone (y 1150-1550) stays empty.
4. **Voice & captions**: per-scene edge-tts so cuts land on sentence boundaries, loudness at -14 LUFS, subtle procedural SFX at -22 dB, faster-whisper word timestamps -> English `.srt`, LLM translation with the original timecodes preserved.
5. **Assembly**: 1080x1920, 60fps, H.264 CRF 18, AAC 192k, no burned-in captions, 4px progress bar.
6. **Quality gate**: Gemini scores 5 pillars x 2.0 using 11 sampled frames, the script and the `.srt`; hard measurements (duration, loudness, caption validity, clean-zone check) deduct points the LLM cannot override.
7. **Scheduler**: private upload + `publishAt`, `defaultLanguage/defaultAudioLanguage = en`, `localizations`, `captions().insert()` tracks, first comment.
8. **Comments**: skips spam/own comments/already-replied threads, answers in the commenter's language using the video's tool context, persists IDs after every reply.
