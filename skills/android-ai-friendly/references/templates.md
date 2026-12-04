# Android AI-Friendly Scaffolding Templates

All code templates below belong strictly under `app/src/debug/` (never `src/main/` or `src/release/`).

---

## 1. `app/src/debug/AndroidManifest.xml`

```xml
<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android">
    <application>
        <activity
            android:name=".debug.DebugRouterActivity"
            android:excludeFromRecents="true"
            android:exported="true"
            android:noHistory="true"
            android:theme="@android:style/Theme.Translucent.NoTitleBar">
            <intent-filter>
                <action android:name="android.intent.action.VIEW" />
                <category android:name="android.intent.category.DEFAULT" />
                <category android:name="android.intent.category.BROWSABLE" />
                <data
                    android:host="app"
                    android:scheme="app-debug" />
            </intent-filter>
        </activity>

        <provider
            android:name=".debug.DebugBridgeProvider"
            android:authorities="${applicationId}.debug"
            android:exported="true" />
    </application>
</manifest>
```

---

## 2. `app/src/debug/java/.../debug/DebugRouterActivity.kt`

```kotlin
package com.example.app.debug

import android.app.Activity
import android.content.Intent
import android.os.Bundle
import android.util.Log

class DebugRouterActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val uri = intent?.data
        val route = uri?.path?.trim('/') ?: ""
        val target: Intent? = when (route) {
            "main", "" -> Intent(this, MainActivity::class.java)
            "settings" -> Intent(this, SettingsActivity::class.java)
            // Add 1 line per new screen:
            // "profile" -> Intent(this, ProfileActivity::class.java)
            //     .putExtra("tab", uri?.getQueryParameter("tab"))
            else -> null
        }

        if (target == null) {
            Log.w(TAG, "Unknown debug route: $uri")
            finish()
            return
        }

        target.addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        startActivity(target)
        finish()
    }

    companion object {
        private const val TAG = "DebugRouterActivity"
    }
}
```

---

## 3. `app/src/debug/java/.../debug/DebugBridgeProvider.kt`

```kotlin
package com.example.app.debug

import android.content.ContentProvider
import android.content.ContentValues
import android.database.Cursor
import android.net.Uri
import android.os.Bundle
import org.json.JSONObject

class DebugBridgeProvider : ContentProvider() {
    override fun onCreate(): Boolean = true

    override fun call(method: String, arg: String?, extras: Bundle?): Bundle {
        val result = Bundle()
        when (method) {
            "state" -> {
                val payload = JSONObject().apply {
                    put("ok", true)
                    // Populate safe, non-secret runtime state fields here
                }
                result.putString("json", payload.toString())
            }
            "set_pref" -> {
                // Parse arg as "key=value" and apply safe debug preference
                result.putString("json", JSONObject().put("ok", true).put("applied", arg ?: "").toString())
            }
            else -> {
                result.putString("json", JSONObject().put("ok", false).put("error", "Unknown method: $method").toString())
            }
        }
        return result
    }

    override fun query(u: Uri, p: Array<out String>?, s: String?, a: Array<out String>?, o: String?): Cursor? = null
    override fun getType(u: Uri): String? = null
    override fun insert(u: Uri, v: ContentValues?): Uri? = null
    override fun delete(u: Uri, s: String?, a: Array<out String>?): Int = 0
    override fun update(u: Uri, v: ContentValues?, s: String?, a: Array<out String>?): Int = 0
}
```

---

## 4. `debug-map.json` (Repo Root)

```json
{
  "schema_version": 1,
  "package": "com.example.app.debug",
  "debug_scheme": "app-debug://app",
  "fast_build_cmd": "./gradlew :app:assembleDebug -PfastAbi=arm64-v8a",
  "bridge_uri": "content://com.example.app.debug.debug",
  "routes": [
    {
      "uri": "app-debug://app/settings",
      "target": "SettingsActivity",
      "params": [],
      "description": "Open Settings screen directly"
    }
  ],
  "bridge_methods": [
    {
      "method": "state",
      "command": "adb shell content call --uri content://com.example.app.debug.debug --method state",
      "description": "Dump current app business state as JSON"
    }
  ]
}
```

---

## 5. `AGENTS.md` (Repo Root — 5-Line Pointer)

```markdown
## Android AI-Friendly Engineering

- This repository uses the `android-ai-friendly` engineering contract and `android-autopilot` (`aap`) for device verification.
- Before adding screens, key UI controls, or settings — or before running on-device tests — read the `android-ai-friendly` skill and [`debug-map.json`](./debug-map.json).
- Keep all debug routers and state bridges strictly under `src/debug/` (never in `src/main/` or `src/release/`), and keep `debug-map.json` updated when routes or state keys change.
```
