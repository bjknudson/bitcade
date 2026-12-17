# Next Development Step for Bitcade

Based on the current implementation and the project roadmap, the next development step is to start **Phase 5: High scores and leaderboards**.

Why this is next:

1. Phase 4 input support is implemented: admin display settings, controller detection, saved player mappings, a system exit/menu combo, browser gamepad-to-key translation, and install profile exports are present.
2. Phase 5 is the next roadmap milestone after better input support.
3. The existing SQLite-backed game/session model gives the high-score work a local place to attach score submissions, moderation, and leaderboard views.

Current Phase 5 status:

- The roadmap, database schema notes, package standard, and upload guides already
  describe the high-score direction.
- The app currently records `play_sessions`, `play_count`, and `last_played`,
  which gives Phase 5 a launch/session anchor.
- The app now includes score metadata columns, a `high_scores` table, browser
  and Python/Pygame score capture, local tag prompts, leaderboard views, and
  admin moderation.

Phase 5 to-do list:

- [x] Add score metadata fields to the app database schema:
  `scores_enabled`, `score_label`, `score_order`, `score_unit`,
  `score_precision`, and `score_ties`.
- [x] Add a `high_scores` table using the existing database schema guide as the
  starting point, including moderation fields such as `hidden_at` and
  `hidden_reason`.
- [x] Add migration/backfill handling for existing local SQLite databases so
  current installs gain the new columns and table without losing games.
- [x] Extend `bitcade.json` validation for optional `scores` metadata:
  `enabled`, `label`, `order`, `unit`, `precision`, and `ties`.
- [x] Store score metadata when new games are uploaded or existing metadata is
  edited in admin.
- [x] Add ranking helpers that scope leaderboards by `game_id` and
  `game_version`, respect `asc` versus `desc`, and apply the configured tie
  behavior.
- [x] Add browser score capture for iframe games through a small launcher bridge
  that accepts `bitcade:score` `postMessage` events from the current game
  origin.
- [x] Add a first-party browser helper script or documented `window.Bitcade`
  helper so student games can submit scores without hand-writing raw
  `postMessage` calls.
- [x] Add Python/Pygame score event capture by parsing `BITCADE_SCORE` JSON
  lines from native process stdout and associating them with the current play
  session when possible.
- [x] Decide whether a submitted score qualifies before prompting for a player
  tag, based on max leaderboard size and current rank.
- [x] Add a local tag prompt flow for browser games that did not provide a tag
  in-game.
- [x] Add an after-exit tag prompt or holding state for native games that report
  a qualifying score without a tag.
- [x] Normalize and validate player tags to a short classroom-safe format, then
  store only the public tag, not student identity.
- [x] Show top scores on each approved game detail page.
- [ ] Add a Leaderboards index page with filters for game, version, time
  period, and scoring mode.
- [ ] Add a post-game result view that shows the player's rank and nearby
  scores after a stored score.
- [x] Add admin moderation actions to hide, restore, or annotate score entries
  with a reason.
- [x] Add focused tests for metadata validation, database migration, leaderboard
  ranking, browser score submission, tag validation, and moderation.

## Phase 6 to-do list: make student upload actually work

Field status: the Pi install runs 8 games and admin upload works well. Student
upload has not been effective in practice. The friction is structural, not
cosmetic, so treat this as a flow redesign rather than a wording pass.

Why the current flow stalls:

- `current_screen_code` (`bitcade/app.py:2032`) rotates every 120 seconds and
  `require_screen_code` accepts only the current and previous window, so a code
  lives 2-4 minutes. A student has to read the code off the cabinet, walk back
  to their own device, and finish the upload inside that window.
- The code is rendered only by `render_local_student_code` at `/student/code`,
  which `is_local_request` restricts to `127.0.0.1`. The play menu never shows
  it, so somebody has to drive the kiosk to a separate page first. `README.md`
  describes the code as "shown on the Bitcade play screen", which does not match
  the code.
- A failed validation means the code has usually expired, so every retry costs
  another trip to the cabinet.
- Validation errors surface as single-line `ValueError` strings, so a student
  cannot tell which of several package problems to fix first.

To-do:

- [x] Decide the intended classroom model for student upload. Decided: the
  rotating cabinet code stays as proof the student is in the room, and entering
  it once at `/student/unlock` gives that device a signed 60-minute upload pass
  (`bitcade_student_pass` cookie, scoped to `/student`).
- [x] Let a student finish a package on their own device without a round trip.
  The device pass replaces a longer code lifetime; the code itself still rotates
  every 120 seconds.
- [x] Show the current upload code on the cabinet without driving the kiosk to a
  hidden page. Decided: the code appears only on the cabinet's Student Upload
  page (one menu choice from `/play`), never on the play screen. It renders only
  for requests from the cabinet itself (`is_local_request`) and refreshes from the
  cabinet-only `/student/code.json`.
- [x] Keep upload access across a failed validation attempt. The pass covers
  retries, and the background uploader keeps the form filled in on failure.
- [x] Show the student upload address on the cabinet's Student Upload page and
  the admin page, from `BITCADE_PUBLIC_URL`, a verified `.local`
  name, and detected IPv4 addresses.
- [x] Split `/student` by where it is opened. On the cabinet it shows only the
  address and code, with no form fields and gamepad navigation left on, so the
  code is one menu choice away. On a lab computer it shows only the code step
  until unlocked, then the upload form, checklist, and install profile.
  `/student/code` now redirects the cabinet to `/student`.
- [x] Upload in the background with a progress bar, show errors inline, and
  warn before leaving the page mid-upload.
- [ ] Replace single-line upload errors with a per-check validation report that
  lists every problem found, each with the file involved and the fix.
- [ ] Add a pre-upload self-check students can run on their own zip before they
  touch the cabinet, either as a local script or a page that validates without
  storing anything.
- [ ] Add the project checklist and preview-before-submission items from
  roadmap Phase 6, so a student sees their game running before a teacher does.
- [ ] Confirm which editor exports students actually use, then verify the
  p5.js, Scratch, and MakeCode guides match what those tools emit today.
- [ ] Instrument failed student uploads with a rejection-reason log so the next
  round of fixes targets the real failure modes rather than guesses.

## Network security hardening

Bitcade binds `0.0.0.0:8080` over plain HTTP (`bitcade/app.py:5486`) and sits on
a school network, so every item below is reachable by anything else on that
network. What is already sound: session cookies are HMAC-SHA256 signed, scoped
to `/admin`, `HttpOnly`, `SameSite=Lax`, and time-limited; `scripts/install-pi.sh`
generates a random `BITCADE_SECRET_KEY` and writes it `640`; zip extraction uses
an extension allowlist plus `safe_package_path`, so path traversal and stray
file types are handled.

To-do, roughly highest risk first:

- [ ] Verify the deployed Pi is not running the `.env.example` value
  `BITCADE_SECRET_KEY=change-me-before-students-use-this`. That key signs admin
  session cookies and seeds `current_screen_code`, so a known key lets anyone on
  the network forge an admin session and compute the upload code. The installer
  generates a random key, but a hand-rolled install that copied
  `.env.example` would not have one.
- [ ] Add rate limiting and temporary lockout to `/admin/login`. There is no
  attempt throttle today, so the admin password can be guessed at line speed.
- [x] Add attempt throttling to the student upload code check. A device is
  locked out after 8 wrong codes in 10 minutes (`check_screen_code`). Counts are
  kept in memory per remote address and reset on restart.
- [ ] Decide whether `/scores/submit` (`bitcade/app.py:2104`) needs
  authentication or throttling. It accepts unauthenticated score values for any
  approved game, so leaderboards can be poisoned from any device on the network.
- [ ] Cap decompressed package size during extraction, not just the 250 MB
  compressed upload limit. A small zip can currently expand until the SD card
  fills.
- [ ] Decide the exposure model: whether Bitcade should bind only the classroom
  interface, sit behind a host firewall allowlist, or stay open. Document the
  choice in the install strategy either way.
- [ ] Consider TLS or an SSH-tunnel-only admin path. Today the admin password
  and session cookie cross the classroom wifi in cleartext. Add `Secure` to the
  session cookie if TLS lands.
- [ ] Invalidate existing admin sessions when the admin password changes.
  Sessions are signed with the long-lived secret key, so a password change does
  not currently end an active session.
- [ ] Review the Replit import path, which runs `pnpm install` and `pnpm build`
  on uploaded code as the service user. This is arbitrary code execution by
  design and admin-gated, but it deserves either a sandbox, a network-disabled
  build, or an explicit warning in the admin UI.
- [ ] Review how Python/Pygame games are launched as host subprocesses and
  decide whether they need a sandbox or resource limits.
- [ ] Add CSRF tokens to admin POST forms if the admin cookie ever loosens from
  `SameSite=Lax`, which is what currently blocks cross-site form posts.
- [x] Replace the single-threaded `wsgiref` server. `make_bitcade_server` now
  serves each connection on a thread and drops connections idle for 60 seconds.
  Before this, one idle browser preconnect or stalled upload froze every
  request, including the kiosk menu.
- [x] Fix uploads hanging until the browser gave up. `parse_upload_multipart`
  read `wsgi.input` in 64 KB chunks, and wsgiref's input is the raw socket, so
  the last partial chunk blocked until the client disconnected; the game only
  installed after that. `RequestBody` now stops every read at Content-Length.
  Introduced in 5c459d7.
- [ ] Add a teacher action that ends all student upload passes early, for
  example by mixing a stored epoch into `student_pass_signature`.
