# Working on this fork

Notes for anyone — person or Claude Code — picking this up on a machine that
has not seen it before. Claude Code's memory and `.claude/` do not travel:
memory lives outside the repository and `.claude/` is ignored, so anything
worth knowing on the next machine has to be written down here.

The launcher this drives is **camoucat**, which is Camoufox renamed: same
author, same project, new name and new package since December 2026. The
`camoufox` package on PyPI is deprecated and says so in its own summary. Our
package, our folders and our executable are still called `camoufox_pm` and
`camoufox-pm`: renaming those would move every install's paths for no gain.

This is a fork of [polyackiy/camoufox-profile-manager](https://github.com/polyackiy/camoufox-profile-manager)
with a Spanish/English interface, a per-profile proxy pause, a clear-browser-data
action, a per-profile uBlock toggle, and `install.py`. `origin` is the fork and
`upstream` is the original.

## Setting up

```bash
git clone https://github.com/iamrocan/camoufox-profile-manager.git
cd camoufox-profile-manager
uv sync --extra dev --extra desktop     # dev brings pytest, ruff, mypy
.venv/Scripts/camoucat fetch            # the browser itself, ~1.3 GB
```

**Python 3.11 to 3.14.** The floor is camoucore's (`>=3.11`); the ceiling is
its `<3.15` and the lock's numpy, which at 2.4.6 does publish cp314 wheels. The
3.13 cap that used to be here was numpy 2.2.6's, and it is gone with the
migration. `install.py` checks this before downloading anything, and
`MAX_PYTHON` is where it lives.

Worth recognising if the check is ever bypassed: a Python with no wheel makes
uv build numpy from source, which fails without a C toolchain and leaves the
environment with nothing in it. The app then comes up with
`No module named 'uvicorn'`, which names neither Python nor numpy.

Get that Python from python.org, not from `uv python install`: the interpreters
uv downloads are not PSF-signed, and Smart App Control blocks them.

Call the venv's executables directly, not through `uv run`, unless you name the
extras — see the note under Tests for why.

Node is needed **only** to rebuild the interface, and Node 24 is what the
current bundle was built with. `install.py` deliberately does not install it,
because an install that only runs the app does not need it.

The repository has no git identity configured, so commits need one passed in:

```bash
git config user.name  "your-name"
git config user.email "your-email"
```

Do not install into a folder that OneDrive or any other client syncs. The
profile database is SQLite in WAL mode — three files that are only consistent
with each other — and a sync client uploads them whenever it likes. `install.py`
refuses such a folder and explains why.

### `uv sync` failing with os error 396

```
failed to hardlink file ... La operación de nube no se puede realizar en un
archivo con vínculos permanentes incompatibles. (os error 396)
```

That is `ERROR_CLOUD_FILE_INCOMPATIBLE_HARDLINKS`. uv hardlinks from its cache
so one wheel is not stored twice, and a cloud-sync filter driver cannot
represent a hardlink. Add `--link-mode=copy`:

```bash
uv sync --extra dev --extra desktop --link-mode=copy
```

`install.py` detects a synced target, passes the flag, and retries with it when
the first attempt fails anyway, so this only bites a manual sync.

The error comes from Windows' cloud filter driver, but **do not read it as proof
that the folder is synced.** Seen on a machine where it was not: the install
folder and uv's cache both had plain `Directory` attributes, with no
`ReparsePoint`, `Offline` or `RecallOnDataAccess` between them, and `%OneDrive%`
pointed somewhere else entirely. The flag fixed it regardless.

Worth checking anyway, because if a folder *is* synced that is the
WAL-corruption case above and `cloud_root()` can miss it -- it reads the sync
clients' environment variables and folder names rather than asking the
filesystem:

```bash
powershell -Command "(Get-Item .).Attributes; $env:OneDrive"
```

A clean answer there means the folder is fine, not that the error was spurious.

## The committed UI bundle

`src/camoufox_pm/webui/` is **build output that is committed on purpose**, which
upstream does not do. Upstream publishes release wheels that carry it; this fork
is installed by cloning, so a clone without it serves the API and no interface
at all, and rebuilding it needs Node.

So, after changing anything under `web/src`:

```bash
cd web && npx tsc --noEmit -p tsconfig.json && npx eslint src && cd ..
python scripts/build_webui.py
git add src/camoufox_pm/webui   # the bundle is part of the change
```

Forgetting the rebuild ships an interface that silently does not include the
edit. The bundle is marked `-text` in `.gitattributes` so it is checked out byte
for byte and a rebuild does not show up as a diff in line endings alone.

## Restart the server after changing Python

The interface files are read from disk on every request, so a running manager
serves the *new* page while still running the Python it started with. The page
then calls a route the old process has never heard of. Since `28077c6` that
answers 404 and says to restart; before it, the static mount answered 405 and
named the wrong problem entirely.

Changing anything under `src/camoufox_pm/` means closing and reopening the
manager. Changing only `web/src` plus a rebuild does not.

## Smart App Control blocks the console scripts

On Windows 11 with Smart App Control on, `camoufox-pm.exe` and `camoucat.exe`
are blocked: "part of this app has been blocked", or in a console *"Una
directiva de Control de aplicaciones bloqueo este archivo"*, with CodeIntegrity
3033/3077/3118 in the event log. Neither pip nor uv ships those files; they
build them on the machine from a stub, so they are unsigned binaries with no
reputation, which is exactly what SAC vetoes. `python.exe` and `pythonw.exe` in
the same venv are signed by the Python Software Foundation and are allowed.

So nothing here invokes the stubs. `launch.vbs`, `launch.bat` and the shortcut
`install.py` creates all go through the venv's interpreter with
`-m camoufox_pm.cli`, which loads the same code. The shortcut points at
`pythonw.exe` **directly** rather than at `launch.vbs`, because SAC's script
enforcement also reaches Windows Script Host.

Two things follow. SAC's verdict comes from cloud reputation, not from the file,
so it can allow a binary one day and block it the next with nothing changed on
disk -- a launch that worked yesterday and fails today is this, not a
regression. And the shortcut lives on the Desktop, not in the repository, so a
`git pull` fixes the launchers but cannot fix a `.lnk` an older `install.py`
already wrote:

```bash
python install.py --shortcut-only   # repoints the shortcut, installs nothing
```

SAC's script enforcement also puts **PowerShell** into Constrained Language
Mode, where `New-Object -ComObject` is refused. `install.py` used to write the
shortcut by running a generated `.ps1`, so on a SAC machine the thing that
creates the shortcut was blocked by the same policy the shortcut exists to
avoid -- same message, no shortcut, and nothing saying why. It writes the
`.lnk` through `IShellLinkW` with `ctypes` now: `python.exe` is signed and a COM
call from it is an ordinary call. Do not reach for PowerShell here again.

### SAC and this app cannot both run

Everything above keeps *our* code on signed binaries. It does not save the
browser. `camoucat.exe` is a third-party Firefox build and is **NotSigned**, so
on a machine with SAC on, launching a profile is blocked however the manager
got started. The manager opens, the interface works, and the browser never
appears.

There is no way around it from inside. **Smart App Control has no allowlist and
no path exclusions** -- Microsoft's own answers say so. The "add an exclusion"
people remember is Microsoft Defender Antivirus, a different mechanism that
does not affect SAC at all, and adding the folder there changes nothing here.

So on a machine with SAC on, the choice is SAC or this app. Turning SAC off is
the only way to use the browser, and **it is reversible**: the April 2026
cumulative update (KB5083769, Windows 11 25H2) removed the clean-install
requirement, and Microsoft's own FAQ now says it can be re-enabled from Windows
Security. Earlier notes here said the opposite, which was true when they were
written and is not any more -- do not repeat it.

*Seguridad de Windows -> Control de aplicaciones y explorador -> Smart App
Control*. Check the build first: on older ones the old rule still applies.

For a launch that fails for *any* reason, run the diagnostic rather than
guessing, because several unrelated causes look identical from outside:

```bash
powershell -ExecutionPolicy Bypass -File scripts/diagnose.ps1
```

Its section 10 is the one that pays: it starts the server on a spare port, which
separates a server that will not boot from a window that will not open. The
commonest cause of the second is a missing WebView2 runtime, which pywebview
renders in -- the server then works perfectly and only `--desktop` fails.

Check the state with
`(Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy').VerifiedAndReputablePolicyState`
-- 0 off, 1 blocking, 2 evaluating -- and the signatures with
`Get-AuthenticodeSignature`.

## What the shortcut actually runs

The Desktop shortcut does **not** call the CLI. It calls
`scripts/prelaunch.py` on the venv's `pythonw.exe`, and that calls the CLI:

```
pythonw.exe "<install>\scripts\prelaunch.py" --desktop
```

On **every** launch it fast-forwards the install, then matches the browser to
it, then starts the manager. Arguments it does not recognise are forwarded,
which is how `--desktop` arrives. `launch.vbs` goes the same way; `launch.bat`
deliberately does not, so it stays a launcher that starts the manager and
nothing else.

Nothing is behind an interval. There used to be a daily gate, from when the
browser check hit the GitHub API; the check is local now, and all the gate did
was make a launch that skipped silently look like one that was not checking at
all. That is a real cost: it is indistinguishable from the feature being broken,
and it was reported as such.

**The code update is deliberately timid.** `git pull --ff-only`, and only when
the tree is clean, the branch tracks an upstream, and there are no local commits
on it. A machine being worked on fails several of those and should: this is
allowed to fast-forward an install, not to touch work in progress. Every refusal
says which one it was in `data/prelaunch.log`, because "it did not update" with
no reason given is the thing being fixed here.

The manager starts *after* the pull, which is what makes it take effect -- the
running process reads its Python once, at startup. And when the pull moves
`uv.lock` or `pyproject.toml`, the dependencies are synced before launching: a
pull that adds an import without the package behind it leaves a manager that
will not boot, which is worse than the state before the pull.

The browser is checked **after** the code, on purpose. A pull that moves
camoucat moves the build it pairs with, so asking first would answer about the
version being replaced.

**The target is the paired build, not the newest one.** camoucat stamps each of
its releases with the browser build it was built and tested against --
`camoucat.browser_pin.load_pin()` reads it -- and launching any other build
makes camoucat warn that *"other builds may not be compatible"* and tell you to
run `camoucat set --release`. The fingerprint patches are built against a
particular browser, so an antidetect browser running an untested combination is
the wrong kind of unusual. The browser therefore moves when the *package* moves
(`git pull` plus `uv sync`), and prelaunch keeps the two in step rather than
running ahead of them -- **including moving the browser backwards** to get
there, which is what it did when an earlier version of this chased the newest
stable and left the install two releases ahead of its package.

So "is our browser the latest?" is the wrong question to optimise for. Being
behind the newest release is the normal, intended state.

### Updating the browser means updating camoucat

There is no separate browser update, and no version of this to pick by hand.
The pin moves when the package moves, so the whole operation is:

```bash
uv lock --upgrade-package camoucat
uv run --extra dev --extra desktop pytest -q
```

and the launcher fetches the matching build on the next launch. Run the tests
before committing the lock, because the browser is where the fingerprinting
lives and the suite is what notices.

**The canvas regression that held this at camoufox 0.5.7 is fixed.** On
camoufox 0.5.9 / browser 158, `test_the_two_local_origins_are_different_sites`
failed consistently -- canvas randomisation went from per site per session to
changing on every read, which announces that it is randomised, the opposite of
the job. On camoucat 0.5.12 / browser 159.0-beta.48 that test passes. If it
ever comes back, `stable_canvas` is the per-profile mitigation.

Note that `get_active_path()` returns the build matching the pin and `None`
when it is absent, so after a package upgrade the browser cannot launch at all
until the paired build is fetched. "No active path" means "what is installed is
unusable", not "nothing is installed".

**camoucat finds the old folders on purpose.** Its `Product` carries
`aliases=('camoufox',)`, so `INSTALL_DIR` on a machine that ever had camoufox
stays `%LOCALAPPDATA%\camoufox\camoufox\Cache` and the browser builds land
beside the old ones. That is good for an upgrade and bad for a sandbox:
redirecting `LOCALAPPDATA` does **not** isolate a second install, which was
measured. `CAMOUCAT_EXECUTABLE_PATH` (falling back to `CAMOUFOX_*`) is what
points a launch at a specific build without touching the managed directory.

Three things about it are load-bearing rather than incidental:

**It never blocks the launch.** No network, GitHub rate-limiting the
unauthenticated API, a download that dies halfway: every failure path ends with
the manager opening anyway. The check runs under a timeout because
`list_available_versions` walks three repositories at 20 seconds each, which is
far longer than anyone waits for a window.

**It does not download silently.** `pythonw.exe` has no console and the browser
is a 1.3 GB download; doing that invisibly is indistinguishable from a shortcut
that does nothing, which this project has already lost days to. So when there is
something to fetch, prelaunch re-runs itself with `--run-update` in a **new
console window** that says what is happening and shows camoucat's own progress
bar, and that window launches the manager when it is done.

**It starts the manager detached.** `DETACHED_PROCESS` plus a new process group.
A child sharing its parent's console and job dies when the parent returns --
which it does here, immediately, and the update window closes a few seconds
later. Detaching leaves the manager without a console, so its output goes to
`data/manager.log` instead of at handles that are not there; a shortcut-launched
manager previously logged nowhere at all.

### Side-loaded extension buttons need pinning

Since Firefox 109 an extension's button goes into the unified-extensions panel
-- the puzzle piece -- not the toolbar, and a side-loaded one stays there. The
addons camoucat bundles are placed on the toolbar for us; the proxy-toggle
extension and Dark Reader, which this project attaches at launch, are not. For
the proxy toggle that is the whole feature: a button two clicks deep reads as
one that did not load.

`core/toolbar.py` writes `browser.uiCustomization.state`, and
`with_pinned_addons()` is called in `profile_manager` once every addon is
attached -- it has to see all of them, so it runs last, after the proxy toggle.

Two things were measured rather than assumed. The state names only `nav-bar`
and `unified-extensions-area`; Firefox restores everything left out, so it does
not go stale when a release changes the toolbar. And the widget id is the addon
id lowercased with every character outside `[a-z0-9_-]` replaced -- **hyphens
survive**. A tidier `[^a-zA-Z0-9_]` turns `proxy-toggle@camoufox-pm` into
`proxy_toggle_camoufox_pm`, which names a widget that does not exist and
silently pins nothing. The ids in `tests/unit/test_toolbar.py` are what Firefox
actually wrote, read back out of a profile.

### Addons are inside the build now

camoucat bundles its default addons (uBlock Origin) inside each browser build
and downloads none: `addons.get_addon_path` takes an `executable_path` and
reads from the build. There is no shared addons directory and no
`download_and_extract` to borrow any more, which is why `core/dark_reader.py`
fetches and unpacks the extension itself, into `data/addons` beside the profile
database. Ours to keep working the next time upstream moves its own addons.

`camoucat set --release` and `camoucat set <repo>/<channel>` **do not download
anything.** They write `config.json` and return; only the form that names a
version reaches the install path, and `fetch` is the half that puts a build on
disk. Worse, it drops `active_version` on
the way through. So `set` alone leaves an install pointing at a build that is
not there -- the app says *"official/stable is not installed"* -- and it leaves
`list_installed()` reporting every build as not-active. `fetch` is the half that
puts a build on disk, and prelaunch runs both, then checks that something is
genuinely active and on disk before believing it worked. An exit code of 0 is
not evidence: that is what the `set`-only version returned while installing
nothing.

Which is why `prune_old_builds()` refuses to delete when no build is marked
active. "Not active" is how a build is marked stale, so that state makes all of
them look stale -- and it deleted every browser on the machine before the guard
existed. It also never removes the last one standing.

Checking it without spending the 1.3 GB:

```bash
python scripts/prelaunch.py --check-only              # report, change nothing
python scripts/prelaunch.py --force-check --dry-run   # whole flow, no download
```

`--no-update` skips the check. `scripts/diagnose.ps1` section 15 prints the tail
of `data/prelaunch.log`, which is the only account of a windowless run.

`--dry-run` proves the window, the forwarding and the launch; it cannot prove
the download, which is the step that broke. Change anything in `update_browser`
and run it for real once.

To put a machine back together after an interrupted or half-done update:

```bash
.venv/Scripts/python.exe -m camoucat fetch
```

**The consequence worth knowing:** updating the browser does not touch pinned
fingerprints, so every profile goes on reporting the Firefox it was created
with. That is what `is_outdated()` and `refresh_browser_version()` are for, and
the Máquina section of each profile offers the one-click fix. Making the update
automatic means profiles now go stale on their own, where before the user moved
browser and pins together.

## One machine, or a new one each launch

A profile's `fingerprint_mode` is `pinned`, `random_os` or `random_all`.
Pinned is the default and the original behaviour: resolve the machine once,
replay it, so the profile is the same computer every session. The random modes
draw a different device on every launch and break that on purpose, for work
where nothing should tie one run to the next.

**They draw from the captured device presets, not from generation**, and that
is the whole reason the feature works. camoucat derives a generated machine
from the host so two launches present the same GPU and core count; measured
before building this, four launches in a row returned the identical machine,
with only the screen varying and only across processes. The 284 presets
(168 Windows, 57 macOS, 59 Linux) are what actually changes the hardware, and
each is a combination that exists in the wild.

Two things the implementation has to get right, both found by getting them
wrong first:

**The constraints follow the drawn device, before it is resolved.** Left alone
they carry the profile's own OS, which wins over the preset -- drawing macOS
devices while asking for Windows returned Windows every time. `preset_os()`
reads the platform off the raw preset so `options["os"]` can be set first.

**The mode is stored as its value, not the enum.** `use_enum_values` only
applies at validation, so `profile.fingerprint_mode = FingerprintMode.X`
leaves the member on the model and serialises as `FingerprintMode.X`. That
round-trips to an unknown value and falls back to pinned: the setting appears
to save and silently does not. It was written to the database that way once.

The stored pin is kept while a random mode is on, so switching back returns
the profile to the machine it had rather than drawing it a new one.

Known limitation, and not ours: `navigator.hardwareConcurrency` still comes
out as the host's core count whatever the preset says. It is the same upstream
data gap as the known-failing
`test_creating_from_a_preset_pins_that_device`.

## A proxy that draws a new port each launch

A proxy has a `host` and a `port` of its own, and `server` is only the derived
`host:port` string, kept so the older call sites did not have to change. A
proxy is either rotating, which is what every existing profile stays, or
sticky. Rotating uses `port` verbatim. Sticky draws a port from a range that
starts at the configured one and runs 9999 ports further, capped at 65535, so a
start of 60000 gives 60000 to 65535 and never a port Firefox cannot open.
`port_mode` says how: `incremental` takes the last port and adds one, wrapping
to the start at the end of the range, and `random` draws from the range. It is
only read while `sticky` is on. A last port from outside the current range --
the user moved the start -- comes back to the start rather than walking the old
range.

**The drawn port is profile state, not configuration.** The obvious home is
`proxy_config`, and it is wrong: the web form rebuilds `proxy_config` from the
fields it knows and the API replaces the whole blob, so a counter stored inside
it is wiped by any edit of the proxy, a changed password included. It lives in
its own `sticky_port` column, written by `set_launch_pin`, which already owns
what a launch writes, and `database.py`'s own upsert names only the columns a
save owns, so neither `save_profile` nor the version-guarded `update_profile`
touches it. A launch therefore does not write the whole row, bump `row_version`
or move `updated_at` beyond what `set_launch_pin` did already.

**`Profile.effective_proxy()` is the only place the substitution happens**, and
it has four consumers, not three: the launch options, the local relay, the
proxy check, and the geoip fill. The last is the subtle one.
`fill_what_geoip_would_have` reaches the internet *through* the proxy to find
the exit address, and writes what it finds into `webrtc:ipv4` and the timezone.
Reading the stored port there would make a profile report a WebRTC address and
timezone belonging to a different exit than its own traffic, which is worse than
applying no spoof at all. Anything new that reads a profile's proxy goes through
`effective_proxy()` too.

**A paused sticky profile still consumes a port.** It looks wasteful to draw
for a launch that is not using the proxy, but the relay lets the proxy be
toggled while the browser runs, so a launch that starts paused can become a
proxied session later. Skipping the draw would put that session on the previous
session's exit IP, which is the one thing sticky exists to avoid. SOCKS skips
the relay and hands the proxy to Playwright directly; the drawn port reaches the
browser on that path as well, and a test covers it.

The stored port survives both an edit of the proxy and switching sticky off, so
switching it back on resumes the sequence rather than restarting it. A launch
that drew nothing writes null.

**The form refuses a host with no valid port, and that guard is client-side on
purpose.** `port` has no server-side constraint. Adding `ge=1` would make every
profile whose legacy address carried no port (`gw.example.com` alone) fail to
load at all, over a field the user can fix in the form in a second. Those rows
load with the host kept and port 0, and the form is where it gets refused when
they are next edited. An existing database upgrades in place: each legacy
`host:port` string splits on load and every profile defaults to rotating, which
was checked against a real database's three proxied profiles.

## Auto-wipe on close, and the relaunch button

A profile can clear its browser data every time it closes, and carries a
button in its own toolbar that closes and reopens it in one click. The two
are one feature: the relaunch goes through `close_browser` and then
`launch_browser`, so it obeys whatever the profile is configured to change --
the next sticky port, the machine for its `fingerprint_mode`, and the wipe.

**There are three close paths, not one**, and that was measured rather than
assumed. `close_browser` (the manager's button) calls `close_and_release`.
An external close -- the window's X, a crash, the watchdog -- goes through
`_handle_exit`, which is the only one that fires `session.on_exit` and so
`_on_browser_exit`. And `close_all_browsers`, which the manager's own
shutdown and `/system/restart` both use, calls `close_and_release` per
session and fires neither hook. `BrowserSessions.close()` pops the session
before terminating it, so a later `_handle_exit` returns early and never
reaches `on_exit`. A hook in one place would miss two of the three.
`_wipe_if_asked` is therefore called from all three.

**The mark goes up before the wipe and comes down after**, and that order is
the whole mechanism. `wipe_pending` is set first, cleared only once the
directory is gone, so a process killed mid-wipe leaves the mark standing
without anything having to write it on the way out. `--desktop` makes that
real: the server runs in a daemon thread with no `join`, so closing the
window can take the process down before any shutdown runs. `launch_browser`
consults the mark and finishes the job before opening -- and refuses to open
if it still cannot, because opening with the remnants is the one thing the
setting exists to prevent. There is deliberately **no startup sweep**: the
next launch is the one place that knows the browser is not running.

**`wipe_pending` is not in `_profile_columns`, `clear_data_on_close` is.**
The setting is configuration and a save owns it; the mark is close-owned
state, like `sticky_port`, written by `set_wipe_pending`, which does not
bump `row_version`. Put the mark in the save path and an edit made from a
copy read before the close clears a wipe that is genuinely still owed --
`test_an_edit_cannot_clear_a_wipe_that_is_still_owed` is that regression,
and it was mutation-proved.

The wipe **retries** a few times with a short wait, because on Windows a file
is routinely still locked for a moment after Firefox exits and
`clear_profile_data` deliberately does not ignore errors. When the retries
run out the mark stays up and the profile stays closed: privacy first, and
the failure goes to `data/manager.log`.

**The relaunch checks before it closes.** Closing in order to then discover
the browser cannot open loses the user's window for nothing, so
`relaunch_profile` verifies the profile exists, that the lease is not held by
another instance, and that a build is on disk -- and raises without closing
if any fails. Not being *able* to check (camoucat moved its modules) is not a
refusal: the launch reports its own error instead. Anything that fails after
the close only reaches the log, because by then the browser that asked is
gone.

The endpoint answers **202 immediately** and does the work in a detached
task held in a module-level set. Starlette can cancel a handler when the
client disconnects, and the client here is the browser being killed; the
event loop holds only a weak reference to a task, so without the set a
relaunch suspended between the close and the launch could be collected and
leave the profile closed for good.

The button itself is `_bundled_ext/relaunch/`, built on the proxy toggle's
pattern, and it is attached **unconditionally** -- the proxy toggle is not --
and before `with_pinned_addons()` runs, so it is pinned beside it. Its
`config.json` carries only the profile id: the manager reads the profile
itself, so no stale copy of a setting can reach the browser. The POST is
fire-and-forget, since there is no response to wait for.

**Known limitation, recorded rather than solved:** the endpoint is only as
protected as the rest of the API. `require_api_key` is a no-op unless
`CPM_API_KEY` is set, so anything that can reach `127.0.0.1:8000` can
relaunch a profile. That is the proxy toggle's exposure exactly, and setting
`CPM_API_KEY` covers both.

## Translations

`web/src/lib/i18n.tsx` holds both languages. `en` is the source of truth and
`es` is typed as `Record<MessageKey, string>` against it, so a key added to one
and not the other **fails the type check** rather than rendering a blank label.
That is the point of it; when the build complains about a missing key, add the
translation rather than loosening the type.

Left in English on purpose: proxy, fingerprint, cookies, cache, canvas, WebRTC.
They are the words the field uses, and translating them makes the interface
harder to follow for anyone who reads about this subject anywhere else. Browser
versions, GPU names, timezone identifiers and language tags are data the browser
reports, not interface copy.

## Tests

```bash
uv run --extra dev --extra desktop pytest -q
```

Name both extras. `uv run` re-resolves the environment to match what it is told,
so the bare command would uninstall pytest and pywebview on its way to running
the tests, and `--desktop` would stop working afterwards.

One test is known to fail and did so before any of this fork's changes:
`tests/integration/test_api_profiles.py::test_creating_from_a_preset_pins_that_device`.
It asserts a profile created from a device preset pins that preset's core count
and gets a different one — some presets have no WebGL data, resolution falls
back to a generated fingerprint, and the generated machine is not the preset.
An upstream data gap, not a regression. Everything else passes.

## Two traps worth naming

**Do not write source files with PowerShell `Set-Content`.** It double-converts
UTF-8 and mangles every `—`, `…` and accented character in the file. It silently
corrupted `web/src/app/page.tsx` once. Use an editor, or Python with an explicit
`encoding="utf-8"`.

Do **not** look for the damage with `grep -c "a-cedilla-euro"`, which this file
used to recommend. grep works on bytes and knows nothing of the encoding, so the
pattern matches the first two bytes of every perfectly healthy em dash: it
reported 21 hits in a file that was completely clean, and nearly sent someone
chasing a fault that was not there. Decode first, then look:

```bash
python -c "import pathlib,sys; t=pathlib.Path(sys.argv[1]).read_text(encoding='utf-8');   print([m for m in ('â€','Ã©','Ã¡','Ã³','Ã±') if m in t] or 'limpio')" FILE
```

A real double-encoding leaves those sequences in the *decoded* text. A healthy
file decodes to the dash or accent itself and reports clean.

**`uv run` re-resolves the environment on every invocation.** That costs seconds
of startup and fails outright with no network, which is why `launch.vbs` and
`launch.bat` call the venv's interpreter directly instead.

## Where the interesting parts are

| | |
|---|---|
| `core/local_proxy.py` | Loopback relay that lets a proxy be switched off while the browser runs. Playwright configures Firefox below the WebExtension layer, so no addon can override its proxy — this is the way around that. |
| `core/fingerprint_store.py` | What gets frozen into a pinned machine and what deliberately does not. Reassembles Camoufox's `CAMOU_CONFIG_*` env chunks; on Windows they are capped at 2047 bytes each and every real-device preset exceeds one chunk. |
| `core/models.py` | `to_camoufox_launch_options()` — the single place where a profile becomes browser arguments. |
| `core/database.py` | Migrations are a list of `(column, definition)` pairs added on startup; existing rows take the default. |
