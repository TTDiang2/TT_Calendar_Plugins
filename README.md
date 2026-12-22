# 🧩 TT Calendar Subscription Plugins

Community plugins for [TT Calendar](https://github.com/TTDiang2/TT_Calendar) (v2.3+). Subscribe to any calendar you want — drop a `.py` into `plugins/` and restart.

> **Main repo** (the application) does NOT ship these plugins in its official binaries. Download them from this repo, drop them into your `plugins/` folder, restart, and you're done.
>
> 🇨🇳 [中文版 README](README.zh-CN.md)

---

## 📦 Available Plugins

| Plugin | Data Source | Description | Credentials |
|---|---|---|---|
| [`investing.py`](investing.py) | [investing.com](https://www.investing.com) Economic Calendar | 16 country layers of macro indicators: time · currency · importance · actual/forecast/previous · vs expectation badges. Organised by country. | ✅ Cloudflare cookie required (see below) |
| [`jisilu.py`](jisilu.py) | Jisilu Investment Calendar | 15 event types — IPOs, convertible bonds, dividends, REITs, stock index futures/options, etc. Organised by event type. | ❌ None needed |
| [`holidays.zip`](holidays.zip) | Global Exchange Holidays | 19 overseas markets + Mainland China closures / make-up workdays, 21 layers (v3.1+ plugin bundle) | ❌ None needed |

## ⚙️ Installation

1. **Download the plugin file**: Click the filename above, then click **Download raw file** on the right (or `git clone` this repo and copy the `.py` files)
2. **Drop into TT Calendar's plugins folder**:

   - **Source build**: `TT_Calendar/plugins/` directory
   - **Packaged build (3 exes)**: Create a `plugins/` folder next to the exe

3. **Restart the app** — that's it. The sidebar will show plugin-managed layer groups, and the subscription panel can add the new sources.

> Multiple plugins? Put all `.py` files in `plugins/`. Uninstall = delete the file.

## 📖 Usage

### Adding a Subscription

1. Open the app → open the **Subscription** panel in the sidebar (bottom or top, depending on theme)
2. Click **+ Add Subscription**, pick an installed source (e.g. "Investing.com – Economic Calendar"), save
3. Click **Update Now** on that subscription card (or restart the app to auto-refresh) → events are written to their respective layers

### Layer Switching

Layers are grouped by plugin in the sidebar. **Checked = shown and written**; unchecked layers skip the database entirely:

- `Investing · US / China / Japan / Eurozone …` (16 country layers + "Other" catch-all)
- `Jisilu · IPOs / Convertible Bonds / A-Share Dividends …` (15 type-based layers)

### Event Details

Click a date → the detail panel shows fields declared by the plugin (e.g. Investing's time · currency · stat period · importance stars + actual/forecast/previous values + vs-expectation badges). Field rendering is handled by the app automatically — no frontend component to install.

### investing plugin: Cloudflare cookie (the only one that needs it)

investing.com is behind Cloudflare protection; plain requests get blocked. On first use:

1. Open https://cn.investing.com/economic-calendar in **Edge** and pass the CAPTCHA
2. Press `F12` → Application → Cookies → select `cn.investing.com`, select all, copy as JSON
3. Save to `data/investing_cookies.json` (the app data dir; for the packaged build, put it next to the exe in a `data/` folder)

   ```json
   { "cf_clearance": "…", "__cf_bm": "…" }
   ```

4. Go back to the app and click "Update Now" — when the cookie expires (~half a day to a day), just re-export it

## 🧩 Plugin Bundles (v3.1+)

Plugins that ship data files (like `holidays`) are published as bundles: the `holidays/`
directory at repo root holds the source (`plugin.json` + entry `.py` + data files), and
`tools/gen_registry.py` packs it into a deterministic `holidays.zip` whose registry entry
has `"format": "bundle"`. Clients before v3.1 only know single `.py` files and skip bundle
entries cleanly.

## 📋 Plugin Registry

[`registry.json`](registry.json) is this repo's machine-readable index: one entry per plugin with its `source_id`, display name, download URL, **sha256**, required `PROTOCOL_VERSION`, credential/网络 requirements, refresh window and the full layer list. It's what a future in-app installer would read.

**It is generated, never hand-edited.** `tools/gen_registry.py` imports each plugin and reads the declarations straight off the `Source` subclass, so the index cannot disagree with the code:

```bash
# regenerate after changing any plugin's declarations
python tools/gen_registry.py

# verify it matches the code (what CI should run)
python tools/gen_registry.py --check
```

Output is deliberately byte-stable (fixed key order, plugins sorted by `source_id`, no timestamp) so `--check` is a plain byte comparison — no noisy diffs that train people to ignore it.

`tests/test_registry.py` turns "index matches code" into a failing assertion, and also checks sha256/size against the real files. Both the generator and the tests need the `tt_calendar` package, so run them from the TT Calendar source tree (same as the tests below).

> ⚠️ **Read `needs_credentials` carefully.** It means "needs an *account* credential", not "nothing to configure". `investing.py` sets it to `false` yet **does** require the Cloudflare cookie file described above — the cookie is a session bypass, not account auth. Always check the plugin's notes/README before installing.

## 🧪 Tests

Plugin tests run inside the **TT Calendar source tree** (they depend on the `tt_calendar` package):

```bash
# From the TT_Calendar project root
python -m pytest ../TT_Calendar_Plugins/tests -q
```

- `tests/test_investing_source.py` — investing parser unit tests (uses real network-scraped fixtures, no live HTTP)

## 🤝 Contribute a Plugin

Wrote a new subscription plugin? Share it with the community:

1. Place your `.py` in a local `plugins/` directory first (protocol docs: [docs/SUBSCRIPTION_PLUGIN_GUIDE.md](https://github.com/TTDiang2/TT_Calendar/blob/main/docs/SUBSCRIPTION_PLUGIN_GUIDE.md))
2. Open a PR to this repo: place the plugin file at the repo root, named `source_id.py`
3. Add a row to the table above, with installation notes and credential requirements

**Protocol quick reference**: a `Source` subclass must implement `source_id / display_name / layer_specs() / fetch(start, end)`. Optional hooks: `field_specs()` (event field UI spec) and `refresh_past_days / refresh_future_days` (refresh window).

Optional `LayerSpec` fields — **omit one and the feature silently does nothing**, so declare them:

| Field | What breaks if you omit it |
|---|---|
| `sub_filter=SubFilterSpec(group_key=..., title_pattern=...)` | Per-event sub-action filtering (e.g. 【申购日】) is skipped. The core reads `pattern` off the layer declaration, matches one capture group against the event title, and intersects it with what the user ticks in Settings — the core knows nothing about your title format. |
| `manual_pickable=False` | The layer shows up in the day-entry dot/color pickers, so manual entries can be added and then get overwritten by the next sync. |

Both are stored on the layer row (`layer_config.config_json`), so the rules survive a source being uninstalled. `ensure_layers` only ever writes these keys plus your own `config` — it never touches user data such as ticked sub-actions.

### Declare `PROTOCOL_VERSION` if you use any of the above

```python
class MySource(Source):
    PROTOCOL_VERSION = 2   # I need an app that speaks protocol v2
```

The loader compares your value against the app's and **skips your plugin with a readable reason** when the app is older — instead of letting it load and then fail halfway with an opaque `TypeError`. Older plugins that declare nothing stay on protocol v1 and keep working on newer apps; only "plugin needs more than the app has" is ever rejected.

Needs an app build that has `SubFilterSpec`. On older builds the loader logs `plugin load failed` and skips the plugin; existing layers keep working.

---

TT Calendar main repo: [TTDiang2/TT_Calendar](https://github.com/TTDiang2/TT_Calendar) · License: MIT
