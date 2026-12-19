# Puertos sticky por perfil — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Split a proxy's host from its port, and let a sticky proxy draw a new port from a 10000-port range on every launch, incrementally or at random, per profile.

**Architecture:** `ProxyConfig` gains `host`, `port`, `sticky` and `port_mode`, keeping `server` as a derived property so the four existing call sites are untouched. The port a launch actually used is profile state, not configuration: it lives in its own `sticky_port` column written by `set_launch_pin()`, because the web form rebuilds `proxy_config` from the fields it knows and would drop anything stored inside it. `Profile.effective_proxy()` is the single place that substitutes the drawn port, and the three consumers of a profile's proxy read from it.

**Tech Stack:** Python 3.11–3.14, Pydantic v2, SQLite (WAL), FastAPI, React/TypeScript + Vite.

**Spec:** `docs/superpowers/specs/2026-12-19-proxy-sticky-ports-design.md`

## Global Constraints

- The range is exactly 10000 ports: `port` to `port + 9999`. Not configurable.
- A TCP port is 1–65535. A range whose start puts the end past 65535 is truncated at 65535; the draw never returns a port above it.
- `port_mode` is only read when `sticky` is true. A rotating proxy uses `port` verbatim, with no draw.
- Existing profiles stay rotating: `sticky` defaults to false.
- `sticky_port` survives an edit of the proxy and survives turning sticky off, so turning it back on resumes rather than restarts.
- A launch must not write the whole profile row, must not bump `row_version`, and must not change `updated_at` beyond what `set_launch_pin` already does.
- Every new UI string goes in both `en` and `es` in `web/src/lib/i18n.tsx`; `es` is typed against `en` and a missing key fails the type check.
- After any change under `web/src`: `cd web && npx tsc --noEmit -p tsconfig.json && npx eslint src`, then `python scripts/build_webui.py`, and commit `src/camoufox_pm/webui/` with the change.
- Tests run as `uv run --extra dev --extra desktop pytest`. Naming both extras is required.

## Review Focus

Input classes the spec implies but no task's tests would otherwise exercise. Each line's test is added to the task that owns the code.

1. **A stored `server` with no port at all** (`"gw.dataimpulse.com"`, or empty) — an old profile saved before this change. Must load with the host kept and port 0, not raise. → Task 1.
2. **A sticky range that runs past 65535** (start 60000). The draw must stay inside 1–65535 rather than hand Firefox port 69999. → Task 2.
3. **A stored `sticky_port` outside the current range** because the user moved the start. Must come back to the start of the new range, not keep walking the old one. → Task 2.
4. **Incremental standing on the last port of the range** (19999 of 10000–19999). Must wrap to the start, not leave the range. → Task 2.
5. **Sticky on a SOCKS proxy.** The local relay refuses SOCKS and the launch hands the proxy to Playwright directly; the drawn port must still reach the browser on that path. → Task 5.

---

### Task 1: `ProxyConfig` splits host from port

**Files:**
- Modify: `src/camoufox_pm/core/models.py`
- Test: `tests/unit/test_proxy_config.py` (create)

**Interfaces:**
- Consumes: nothing.
- Produces:
  - `class PortMode(str, Enum)` with `INCREMENTAL = "incremental"`, `RANDOM = "random"`.
  - `ProxyConfig` fields: `host: str = ""`, `port: int = 0`, `sticky: bool = False`, `port_mode: PortMode = PortMode.INCREMENTAL`. The `server` field is gone.
  - `ProxyConfig.server -> str` property: `f"{host}:{port}"`, or just `host` when `port` is 0.
  - `ProxyConfig.port_range -> tuple[int, int]`: `(port, min(port + 9999, 65535))`.

- [ ] **Step 1: Write the failing tests**

```python
def test_an_old_proxy_with_server_loads_as_host_and_port():
    proxy = ProxyConfig(type="http", server="gw.dataimpulse.com:10000")
    assert (proxy.host, proxy.port) == ("gw.dataimpulse.com", 10000)

def test_a_server_with_no_port_keeps_the_host():
    # Review Focus 1: an old row saved without a port must load, not raise.
    assert ProxyConfig(type="http", server="gw.dataimpulse.com").host == "gw.dataimpulse.com"
    assert ProxyConfig(type="http", server="gw.dataimpulse.com").port == 0

def test_host_and_port_win_over_a_server_sent_alongside_them():
    proxy = ProxyConfig(type="http", server="old:1", host="new", port=2)
    assert (proxy.host, proxy.port) == ("new", 2)

def test_server_reads_back_as_host_colon_port():
    assert ProxyConfig(type="http", host="h", port=8080).server == "h:8080"
    assert ProxyConfig(type="http", host="h").server == "h"

def test_the_stored_shape_has_no_server_key():
    # Storage keeps host and port; server is derived, so it must not be dumped.
    assert "server" not in ProxyConfig(type="http", host="h", port=1).model_dump()

def test_port_mode_is_stored_as_its_value():
    dumped = json.dumps(ProxyConfig(type="http", host="h", port=1, port_mode="random").model_dump())
    assert '"random"' in dumped

def test_the_range_is_ten_thousand_ports():
    assert ProxyConfig(type="http", host="h", port=10000).port_range == (10000, 19999)
    assert ProxyConfig(type="http", host="h", port=4000).port_range == (4000, 13999)

def test_a_range_cannot_run_past_the_last_tcp_port():
    # Review Focus 2.
    assert ProxyConfig(type="http", host="h", port=60000).port_range == (60000, 65535)
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run --extra dev --extra desktop pytest tests/unit/test_proxy_config.py -v`
Expected: FAIL — `ProxyConfig` has no `host`, and `server` is still a required field.

- [ ] **Step 3: Implement the fields, the before-validator and the two properties in `models.py`**

Add `PortMode` next to `ProxyType`. Replace `server: str` with the four fields above. Add a `@model_validator(mode="before")` that, when the incoming mapping carries `server` and does not carry `host`, splits it on its **last** colon into `host` and `port`, leaving `port` at 0 when the tail is not all digits. Taking the last colon is what `upstream_from_config` already does and is what keeps `[::1]:8080` intact. Add `server` and `port_range` as properties.

The validator is the whole backwards-compatibility story: it covers old database rows, API callers still sending `server`, and the Excel import, which builds `{"server": ...}`. Do not add a `server` field back for them.

- [ ] **Step 4: Run them to verify they pass**

Run: `uv run --extra dev --extra desktop pytest tests/unit/test_proxy_config.py -v`
Expected: PASS

- [ ] **Step 5: Run the existing tests that read `server`, which must not move**

Run: `uv run --extra dev --extra desktop pytest tests/unit/test_models.py tests/unit/test_excel_manager.py -v`
Expected: PASS, both files. `test_proxy_to_camoufox_format` still gets `{"server": "http://1.2.3.4:8080"}`, now through the property, and the Excel round-trip still asserts `imported.proxy.server == "proxy.example:8080"` — which is the existing end-to-end coverage of the import path, since the sheet keeps one `host:port` cell and the validator is what makes it work. Neither file needs editing; if either does, the property or the validator is wrong.

- [ ] **Step 6: Commit**

```bash
git add src/camoufox_pm/core/models.py tests/unit/test_proxy_config.py
git commit -m "split a proxy's host from its port"
```

---

### Task 2: Drawing the next sticky port

**Files:**
- Modify: `src/camoufox_pm/core/models.py`
- Test: `tests/unit/test_sticky_port.py` (create)

**Interfaces:**
- Consumes: `ProxyConfig`, `PortMode`, `ProxyConfig.port_range` from Task 1.
- Produces: module-level `next_sticky_port(proxy: ProxyConfig | None, last_port: int | None) -> int | None` in `models.py`. Returns `None` when there is no proxy or the proxy is not sticky — that `None` is what tells a caller to leave the configured port alone.

- [ ] **Step 1: Write the failing tests**

```python
def sticky(port=10000, mode="incremental"):
    return ProxyConfig(type="http", host="h", port=port, sticky=True, port_mode=mode)

def test_a_rotating_proxy_draws_nothing():
    assert next_sticky_port(ProxyConfig(type="http", host="h", port=823), 5) is None
    assert next_sticky_port(None, None) is None

def test_the_first_incremental_launch_starts_at_the_range_start():
    assert next_sticky_port(sticky(), None) == 10000
    assert next_sticky_port(sticky(port=4000), None) == 4000

def test_incremental_adds_one_to_the_last_port():
    assert next_sticky_port(sticky(), 13000) == 13001

def test_incremental_wraps_at_the_end_of_the_range():
    # Review Focus 4.
    assert next_sticky_port(sticky(), 19999) == 10000

def test_a_last_port_outside_the_range_comes_back_to_the_start():
    # Review Focus 3: the user moved the start, so the old port no longer applies.
    assert next_sticky_port(sticky(port=4000), 13000) == 4000
    assert next_sticky_port(sticky(port=4000), 999) == 4000

def test_random_stays_inside_the_range():
    drawn = {next_sticky_port(sticky(mode="random"), None) for _ in range(200)}
    assert all(10000 <= port <= 19999 for port in drawn)

def test_random_actually_varies():
    assert len({next_sticky_port(sticky(mode="random"), None) for _ in range(50)}) > 1

def test_a_range_at_the_top_never_leaves_tcp():
    # Review Focus 2, on the draw rather than the range.
    assert next_sticky_port(sticky(port=60000), 65535) == 60000
    assert all(
        60000 <= next_sticky_port(sticky(port=60000, mode="random"), None) <= 65535
        for _ in range(200)
    )
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run --extra dev --extra desktop pytest tests/unit/test_sticky_port.py -v`
Expected: FAIL — `next_sticky_port` is not defined.

- [ ] **Step 3: Implement `next_sticky_port` in `models.py`, below `ProxyConfig`**

Draw with `secrets.randbelow`, which `models.py` already imports, rather than adding `random`. Compare `port_mode` with `==`, never `is`: a value read back from storage is a plain string.

- [ ] **Step 4: Run them to verify they pass**

Run: `uv run --extra dev --extra desktop pytest tests/unit/test_sticky_port.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/camoufox_pm/core/models.py tests/unit/test_sticky_port.py
git commit -m "draw the next sticky port, incrementally or at random"
```

---

### Task 3: `sticky_port` as a column the launch owns

**Files:**
- Modify: `src/camoufox_pm/core/models.py`, `src/camoufox_pm/core/database.py`
- Test: `tests/unit/test_sticky_port_storage.py` (create)

**Interfaces:**
- Consumes: Task 1.
- Produces:
  - `Profile.sticky_port: int | None = None`.
  - `set_launch_pin(profile_id, fingerprint, last_used, sticky_port=None)` on both `Database` and the storage wrapper. The new parameter is keyword-with-default so the existing three-argument calls in `tests/unit/test_optimistic_writes.py` keep compiling.

- [ ] **Step 1: Write the failing tests**

```python
async def test_the_drawn_port_round_trips_through_the_database(storage):
    profile = await make_profile(storage, proxy={"type": "http", "host": "h", "port": 10000, "sticky": True})
    await storage.set_launch_pin(profile.id, None, datetime.now(), sticky_port=13001)
    assert (await storage.get_profile(profile.id)).sticky_port == 13001

async def test_editing_the_proxy_does_not_reset_the_drawn_port(storage):
    # The anti-goal the design was built around: the form rebuilds proxy_config
    # from the fields it knows, so the counter must not live inside it.
    profile = await make_profile(storage, proxy={"type": "http", "host": "h", "port": 10000, "sticky": True})
    await storage.set_launch_pin(profile.id, None, datetime.now(), sticky_port=13001)
    edited = await storage.get_profile(profile.id)
    edited.proxy = ProxyConfig(type="http", host="h", port=10000, sticky=True, username="nuevo")
    await storage.save_profile(edited)
    assert (await storage.get_profile(profile.id)).sticky_port == 13001

async def test_writing_the_drawn_port_does_not_bump_the_row_version(storage):
    profile = await make_profile(storage)
    before = (await storage.get_profile(profile.id)).row_version
    await storage.set_launch_pin(profile.id, None, datetime.now(), sticky_port=10000)
    assert (await storage.get_profile(profile.id)).row_version == before
```

Follow the fixtures already used by `tests/unit/test_optimistic_writes.py` rather than inventing new ones.

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run --extra dev --extra desktop pytest tests/unit/test_sticky_port_storage.py -v`
Expected: FAIL — `set_launch_pin` takes no `sticky_port`.

- [ ] **Step 3: Add the column and widen the write**

Add `sticky_port` to the `profiles` `CREATE TABLE`, to the `added_columns["profiles"]` migration list as `("sticky_port", "INTEGER")`, to the insert and update column lists in `save_profile`, and to `_row_to_profile`. Extend both `set_launch_pin` implementations to write it in the same `UPDATE`.

`set_launch_pin` writes `sticky_port` unconditionally, including `NULL`: the launch owns this column, and the caller passes whatever the draw decided, which is the profile's existing value when nothing was drawn.

- [ ] **Step 4: Run them to verify they pass**

Run: `uv run --extra dev --extra desktop pytest tests/unit/test_sticky_port_storage.py tests/unit/test_optimistic_writes.py -v`
Expected: PASS, both files.

- [ ] **Step 5: Commit**

```bash
git add src/camoufox_pm/core/models.py src/camoufox_pm/core/database.py tests/unit/test_sticky_port_storage.py
git commit -m "store the port a launch drew, next to what else it owns"
```

---

### Task 4: `effective_proxy()` as the one place the port is substituted

**Files:**
- Modify: `src/camoufox_pm/core/models.py`, `src/camoufox_pm/core/profile_manager.py`, `src/camoufox_pm/api/routes/profiles.py`
- Test: `tests/unit/test_effective_proxy.py` (create)

**Interfaces:**
- Consumes: Tasks 1 and 3.
- Produces: `Profile.effective_proxy() -> ProxyConfig | None` — the profile's proxy with `port` replaced by `sticky_port` when the proxy is sticky and a port has been drawn; otherwise the proxy unchanged; `None` when there is no proxy.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_sticky_profile_reports_the_port_it_drew():
    profile = Profile(name="p", proxy=ProxyConfig(type="http", host="h", port=10000, sticky=True))
    profile.sticky_port = 13001
    assert profile.effective_proxy().server == "h:13001"

def test_a_rotating_profile_reports_its_configured_port():
    profile = Profile(name="p", proxy=ProxyConfig(type="http", host="h", port=823))
    profile.sticky_port = 13001  # left over from when it was sticky
    assert profile.effective_proxy().server == "h:823"

def test_a_sticky_profile_that_has_never_launched_reports_its_start():
    profile = Profile(name="p", proxy=ProxyConfig(type="http", host="h", port=10000, sticky=True))
    assert profile.effective_proxy().server == "h:10000"

def test_substituting_the_port_does_not_mutate_the_stored_proxy():
    profile = Profile(name="p", proxy=ProxyConfig(type="http", host="h", port=10000, sticky=True))
    profile.sticky_port = 13001
    profile.effective_proxy()
    assert profile.proxy.port == 10000

def test_the_launch_options_carry_the_drawn_port():
    profile = Profile(name="p", proxy=ProxyConfig(type="http", host="h", port=10000, sticky=True))
    profile.sticky_port = 13001
    assert profile.to_camoufox_launch_options()["proxy"]["server"] == "http://h:13001"
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run --extra dev --extra desktop pytest tests/unit/test_effective_proxy.py -v`
Expected: FAIL — `Profile` has no `effective_proxy`.

- [ ] **Step 3: Implement `effective_proxy()` and point the three consumers at it**

Build the substituted copy with `model_copy(update=...)` so the stored proxy is untouched. Then replace `profile.proxy` with `profile.effective_proxy()` at exactly three call sites, leaving the `proxy_paused` logic beside them alone:

- `models.py`, in `to_camoufox_launch_options()`, where `options["proxy"]` is built.
- `profile_manager.py`, the `local_proxy.upstream_from_config(...)` call in `launch_browser`.
- `api/routes/profiles.py`, the `proxy_check.check(...)` call in `check_profile_proxy`, so a check reports on the port the profile last used.

- [ ] **Step 4: Run them to verify they pass**

Run: `uv run --extra dev --extra desktop pytest tests/unit/test_effective_proxy.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/camoufox_pm/core/models.py src/camoufox_pm/core/profile_manager.py src/camoufox_pm/api/routes/profiles.py tests/unit/test_effective_proxy.py
git commit -m "one place decides which proxy port is in effect"
```

---

### Task 5: The launch draws, uses and persists the port

**Files:**
- Modify: `src/camoufox_pm/core/profile_manager.py`
- Test: `tests/unit/test_profile_manager.py`

**Interfaces:**
- Consumes: `next_sticky_port` (Task 2), `set_launch_pin(..., sticky_port=)` (Task 3), `effective_proxy()` (Task 4).
- Produces: nothing later tasks call.

Use the `profile_manager` and `launches` fixtures that already exist in
`tests/unit/test_profile_manager.py`; `launches` records the options handed to
`browser_sessions.launch` with no browser involved. One thing decides how these
tests are written: for an **HTTP** proxy the launch replaces `options["proxy"]`
with the loopback relay address, so the drawn port shows up in the stored
`sticky_port` and not in the recorded options, while for **SOCKS** the relay
bows out and the drawn port reaches the options directly. The tests split along
that line deliberately.

- [ ] **Step 1: Write the failing tests**

```python
STICKY = {"type": "http", "host": "gw.dataimpulse.com", "port": 10000, "sticky": True}


@pytest.mark.asyncio
async def test_an_incremental_profile_walks_its_range_one_launch_at_a_time(
    profile_manager, launches
):
    profile = await profile_manager.create_profile(name="p", proxy_config=STICKY)

    await profile_manager.launch_browser(profile.id)
    assert (await profile_manager.get_profile(profile.id)).sticky_port == 10000

    # The fake session would otherwise report the profile as already running.
    profile_manager.browser_sessions.active_sessions.clear()
    await profile_manager.launch_browser(profile.id)
    assert (await profile_manager.get_profile(profile.id)).sticky_port == 10001


@pytest.mark.asyncio
async def test_a_random_profile_draws_inside_its_range(profile_manager, launches):
    profile = await profile_manager.create_profile(
        name="p", proxy_config={**STICKY, "port_mode": "random"}
    )

    await profile_manager.launch_browser(profile.id)

    assert 10000 <= (await profile_manager.get_profile(profile.id)).sticky_port <= 19999


@pytest.mark.asyncio
async def test_a_rotating_profile_never_has_a_port_drawn_for_it(profile_manager, launches):
    profile = await profile_manager.create_profile(
        name="p", proxy_config={"type": "http", "host": "h", "port": 823}
    )

    await profile_manager.launch_browser(profile.id)

    assert (await profile_manager.get_profile(profile.id)).sticky_port is None


@pytest.mark.asyncio
async def test_a_sticky_socks_profile_hands_the_drawn_port_to_the_browser(
    profile_manager, launches
):
    """Review Focus 5: SOCKS skips the local relay, so this is the other path."""
    profile = await profile_manager.create_profile(
        name="p", proxy_config={**STICKY, "type": "socks5"}
    )

    await profile_manager.launch_browser(profile.id)

    assert launches[0]["proxy"]["server"] == "socks5://gw.dataimpulse.com:10000"
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run --extra dev --extra desktop pytest tests/unit/test_profile_manager.py -k sticky_port -v`
Expected: FAIL — nothing draws a port yet, so `sticky_port` stays `None`.

- [ ] **Step 3: Draw the port in `launch_browser`, before the options are built**

After the profile is read and before `options = profile.to_camoufox_launch_options()` (line 1147), set
`profile.sticky_port = next_sticky_port(profile.proxy, profile.sticky_port) or profile.sticky_port`,
and pass `sticky_port=profile.sticky_port` to the `set_launch_pin` call that already runs further down.

Keeping the existing value when the draw returns `None` is what lets a profile
resume where it left off after sticky is turned off and on again.

The draw has to come before the options are built, because
`to_camoufox_launch_options()` reads `effective_proxy()`, and before
`upstream_from_config`, which the relay is handed.

- [ ] **Step 4: Run them to verify they pass**

Run: `uv run --extra dev --extra desktop pytest tests/unit/test_profile_manager.py -v`
Expected: PASS, the whole file — the new tests and the ones already there.

- [ ] **Step 5: Commit**

```bash
git add src/camoufox_pm/core/profile_manager.py tests/unit/test_profile_manager.py
git commit -m "draw a sticky port on every launch"
```

---

### Task 6: The API reports the port in use

**Files:**
- Modify: `src/camoufox_pm/api/models/profiles.py`
- Test: `tests/integration/test_api_profiles.py`

**Interfaces:**
- Consumes: Tasks 1, 3.
- Produces: `ProfileResponse.sticky_port: int | None`, so the interface can show the port a profile actually used rather than the start of its range.

- [ ] **Step 1: Write the failing test**

```python
async def test_a_profile_reports_its_host_port_and_sticky_settings(client):
    created = await client.post("/profiles", json={
        "name": "sticky",
        "proxy_config": {"type": "http", "host": "gw.dataimpulse.com", "port": 10000,
                         "sticky": True, "port_mode": "random"},
    })
    body = created.json()
    assert body["proxy_config"]["host"] == "gw.dataimpulse.com"
    assert body["proxy_config"]["port"] == 10000
    assert body["proxy_config"]["sticky"] is True
    assert body["proxy_config"]["port_mode"] == "random"
    assert body["sticky_port"] is None

async def test_a_proxy_sent_the_old_way_still_creates_a_profile(client):
    created = await client.post("/profiles", json={
        "name": "viejo", "proxy_config": {"type": "http", "server": "h:8080"},
    })
    assert created.json()["proxy_config"]["port"] == 8080
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run --extra dev --extra desktop pytest tests/integration/test_api_profiles.py -k "sticky or old_way" -v`
Expected: FAIL — `sticky_port` is not in the response.

- [ ] **Step 3: Add `sticky_port` to `ProfileResponse` and to `from_profile`**

Update the `proxy_config` example in the request model's `json_schema_extra` to the host/port shape while you are there, so the generated OpenAPI stops documenting a field that no longer exists.

- [ ] **Step 4: Run them to verify they pass**

Run: `uv run --extra dev --extra desktop pytest tests/integration/test_api_profiles.py -k "sticky or old_way" -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/camoufox_pm/api/models/profiles.py tests/integration/test_api_profiles.py
git commit -m "report a profile's host, port and sticky settings"
```

---

### Task 7: The interface

**Files:**
- Modify: `web/src/components/profile-form.tsx`, `web/src/lib/api.ts`, `web/src/lib/i18n.tsx`, `src/camoufox_pm/webui/` (rebuilt)

**Interfaces:**
- Consumes: the API shape from Task 6.
- Produces: nothing later tasks call.

- [ ] **Step 1: Widen the types and the label helper in `api.ts`**

`ProxyConfig` gains `host`, `port`, `sticky`, `port_mode` and drops `server`; `Profile` gains `sticky_port`. `formatProxyString(proxy, stickyPort?)` composes `scheme + host + ':' + port`, preferring `stickyPort` when the proxy is sticky and one is set — the list shows the port the profile used, not the start of its range. Update its call sites.

- [ ] **Step 2: Replace the server field in `profile-form.tsx`**

The one `proxyServer` input becomes a host input and a port input; `buildProxy()` emits `host`, `port`, `sticky` and `port_mode` instead of `server`, and the form's initial state reads `proxy.host` / `proxy.port`. Add the sticky checkbox, and — only when it is checked — the incremental/random select and the range as plain text (`10000 – 19999`), computed the same way `port_range` is: `min(port + 9999, 65535)`.

- [ ] **Step 3: Add every new string to both languages in `i18n.tsx`**

Keys: `form.proxyHost`, `form.proxyPort`, `form.proxySticky`, `form.proxyStickyHint`, `form.proxyPortMode`, `form.proxyPortModeIncremental`, `form.proxyPortModeRandom`, `form.proxyPortRange`. `form.proxyServerPlaceholder` goes. Leave the word *proxy* and *sticky* untranslated, as the existing copy does for proxy, fingerprint and canvas.

- [ ] **Step 4: Type-check, lint, rebuild**

Run: `cd web && npx tsc --noEmit -p tsconfig.json && npx eslint src && cd .. && python scripts/build_webui.py`
Expected: no errors from any of the three; the bundle is rewritten.

- [ ] **Step 5: Confirm the rebuilt bundle contains the change**

Run: `grep -rl "proxyPortMode\|port_mode" src/camoufox_pm/webui/assets/ | head`
Expected: at least one file. A bundle that does not mention the new keys is one that was not rebuilt.

- [ ] **Step 6: Commit**

```bash
git add web/src src/camoufox_pm/webui
git commit -m "host, port and sticky in the profile form"
```

---

### Task 8: The whole suite, and the notes

**Files:**
- Modify: `CLAUDE.md`

- [ ] **Step 1: Run everything**

Run: `uv run --extra dev --extra desktop pytest -q`
Expected: PASS except the one documented failure, `tests/integration/test_api_profiles.py::test_creating_from_a_preset_pins_that_device`.

- [ ] **Step 2: Lint the Python**

Run: `uv run --extra dev --extra desktop ruff check src/camoufox_pm`
Expected: clean, apart from the pre-existing `B904` in `install.py`, which is out of scope and not in this path.

- [ ] **Step 3: Confirm an existing database upgrades**

Work on a **copy**. Do not open the live database: it is SQLite in WAL mode and
opening it creates sidecar files beside the running manager's.

```bash
cp data/profiles.db "$TMPDIR/profiles-check.db"
uv run --extra dev --extra desktop python - <<'PY'
import json, os, sqlite3
from camoufox_pm.core.models import ProxyConfig
db = sqlite3.connect(os.path.join(os.environ["TMPDIR"], "profiles-check.db"))
for pid, blob in db.execute("SELECT id, proxy_config FROM profiles WHERE proxy_config IS NOT NULL"):
    proxy = ProxyConfig(**json.loads(blob))
    print(pid, proxy.host, proxy.port, proxy.sticky)
PY
```

Expected: every row prints a host and the port split out of its old `server`, with `sticky` false. A port of 0 means that row had no port in its `server`, which is Review Focus 1 and is correct, not a failure.

- [ ] **Step 4: Write the section in `CLAUDE.md`**

A section on sticky ports in the same register as *One machine, or a new one each launch*: what the two modes are, that the range is the configured port plus 9999, that the drawn port is profile state rather than configuration **and why** (the form rebuilds `proxy_config` and would drop it), and that `effective_proxy()` is the only place the substitution happens.

- [ ] **Step 5: Commit**

```bash
git add CLAUDE.md
git commit -m "docs: sticky proxy ports"
```
