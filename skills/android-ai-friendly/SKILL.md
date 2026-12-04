---
name: android-ai-friendly
description: Engineering playbook and Debug-only scaffolding skill for making Android apps AI-Friendly (AI-Native Testability). Use when initializing AI debugging infrastructure in an Android project, adding new Activities/Fragments/Compose screens or key interactive controls/settings, setting up fast single-ABI debug builds, or auditing that debug routes and state bridges stay strictly isolated from release builds.
---

# Android AI-Friendly Engineering (`android-ai-friendly`)

Make Android repositories **natively drivable, observable, and fast to verify** for AI coding agents — without polluting production `release` builds.

Pair with `android-autopilot` (`aap`) for device control: `aap` provides fast external UI control, while `android-ai-friendly` eliminates multi-step navigation, brittle text selectors, and black-box assertions inside your own codebase.

---

## Hard Security Boundary (Non-Negotiable)

- **ALL debug routes, exported debug Activities, ContentProvider state bridges, and mock/fixture injectors MUST live strictly under `src/debug/`** (never `src/main/` or `src/release/`).
- Never expose secrets, tokens, or real user credentials in `DebugBridgeProvider` state dumps.
- Before releasing or merging, run the **Audit Checklist** below to prove zero debug components leak into the merged `release` manifest.

---

## Workflow 1: `init` — Bootstrap a New or Existing Android Project

When asked to initialize AI-friendly debugging in an Android repo, create these 5 minimal artifacts (full copy-pasteable templates live in [`references/templates.md`](references/templates.md)):

1. **`app/src/debug/AndroidManifest.xml`**
   - Register `DebugRouterActivity` (`exported="true"`, `excludeFromRecents="true"`, `noHistory="true"`, translucent theme) with an intent-filter for `app-debug://<app-host>/*`.
   - Register `DebugBridgeProvider` (`authorities="${applicationId}.debug"`, `exported="true"`).
2. **`app/src/debug/java/.../debug/DebugRouterActivity.kt`**
   - Parses `intent.data` (`app-debug://<host>/<route>?param=value`), maps `<route>` to internal Activities/Fragments/Compose destinations, forwards query params as Intent extras, and calls `finish()` immediately.
3. **`app/src/debug/java/.../debug/DebugBridgeProvider.kt`**
   - Implements `ContentProvider.call(method, arg, extras)`:
     - `state`: returns a compact JSON snapshot of key business state (running flag, active account/profile, key toggles, counts) so agents assert on JSON instead of guessing from screenshots.
     - `set_pref` (optional): updates safe debug/UI preferences (`arg="key=value"`) and triggers live refresh broadcasts.
     - `seed_fixture` (optional): injects reproducible test data for edge states (empty, large numbers, error state).
     - `routes`: returns JSON array of all registered `app-debug://` routes.
4. **`debug-map.json` (repo root)**
   - Machine-readable contract listing: `package`, `debug_scheme`, `fast_build_cmd`, `routes[]` (uri, target, query params, description), `bridge_uri`, `bridge_methods[]`, and `key_test_ids[]`.
5. **`AGENTS.md` (repo root — 5-line lightweight trigger pointer)**
   - Appends or creates a short 5-line section instructing any agent working in this repo to load `android-ai-friendly`, consult/update `debug-map.json`, and use `aap` for device verification. Zero overhead for unrelated repos; 100% reliable activation in opted-in Android repos.

---

## Workflow 2: `author` — Rules While Writing Everyday Features

Whenever adding or modifying Android UI/features in an opted-in repository, apply these 4 lightweight habits in the same edit:

1. **New screen ⇒ register 1 route line**:
   - Add a route entry in `DebugRouterActivity` and record it in `debug-map.json`.
   - Include query params for sub-tabs, detail dialogs, or edge states (e.g., `?open_current=true`).
2. **Key controls ⇒ stable semantic anchors**:
   - **Android Views / XML**: set explicit `android:id` (descriptive short name, e.g., `widget_toggle_btn`) and `android:contentDescription` on icon-only buttons.
   - **Jetpack Compose**: attach `Modifier.testTag("stable_key")` and enable `Modifier.semantics { testTagsAsResourceId = true }` on the root composable so `aap click --id stable_key` works directly.
   - Never rely on localized/copy-editable button text as the only identifier.
3. **Custom Views / Cards ⇒ expose accessibility summary**:
   - Populate `contentDescription` on composite clickable containers or custom Canvas cards so `aap tree -i` can read live labels/values directly.
4. **New core state / setting ⇒ expose in `DebugBridgeProvider`**:
   - Add the new field to `method="state"` JSON (and optionally `set_pref` if toggleable) so agents can assert and switch states in <100ms.

---

## Workflow 3: `fast-build` — Sub-15s Edit-Install-Verify Loop

Avoid full multi-ABI + R8 Release builds during iterative ADB debugging:

1. Support an optional Gradle property `-PfastAbi=arm64-v8a` (no-op when omitted so CI/release builds stay untouched) that narrows `ndk.abiFilters` / `splits.abi` to the connected device's ABI and disables `isUniversalApk` for local debug runs.
2. Skip redundant asset downloads during incremental runs (e.g., `-x downloadGeoFiles`).
3. Pair with `aap`:
   ```bash
   ./gradlew :app:assembleAlphaDebug -PfastAbi=arm64-v8a -x downloadGeoFiles
   aap install app/build/outputs/apk/alpha/debug/...arm64-v8a-debug.apk
   aap open "app-debug://clash/app_settings"
   adb shell content call --uri content://<pkg>.debug --method state
   ```

---

## Workflow 4: `audit` — Pre-Commit & Release Safety Check

Before committing or cutting a release build, verify:

1. **Zero release leakage**:
   - Confirm `DebugRouterActivity` and `DebugBridgeProvider` exist ONLY under `src/debug/` (never `src/main/` or `src/release/`).
   - Inspect merged release manifest (`app/build/outputs/logs/manifest-merger-*-release-report.txt` or `aapt2 dump badging/xmltree`) and verify **0 matches** for `DebugRouterActivity`, `DebugBridgeProvider`, and `app-debug`.
2. **Contract freshness**:
   - Every newly added Activity/Screen appears in `debug-map.json` and opens cleanly via `aap open "app-debug://..."`.
3. **State bridge sanity**:
   - `adb shell content call --uri content://<pkg>.debug --method state` returns valid JSON with no secrets/tokens.
