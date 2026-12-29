# Settings Synchronization Reference

Settings synchronization is deliberately **one-way (UniFi Protect → Reolink)** and **disabled by default (`CAMERA_CONTROL=false`)**.

## Safety Model

1. **Read-only by default:** With `CAMERA_CONTROL=false`, the bridge never sends any `Set*` CGI command to the camera. Local smart-detection class filtering (`ChangeSmartDetectSettings` / `ChangeSmartMotionSettings`) still works with zero camera writes.
2. **Baseline replay guard:** When Protect connects or reconnects, it replays its full settings state. The bridge records the first observed value per field as a baseline and only writes subsequent changes.
3. **Read-modify-write + readback verification:** Before writing, the bridge fetches the camera's current setting (`Get*`), preserves unrelated fields, writes once (`Set*`), and reads back (`Get*`) to verify the change took effect. Failed writes are not cached as applied, so retries work cleanly.
4. **Ordered FIFO execution:** Settings updates run sequentially through a dedicated queue so rapid slider edits cannot reorder.
5. **Permission-denial latching:** If the camera rejects a write with a permission error (such as a non-admin account), the bridge disables settings writes for the remainder of that session rather than hammering the camera.

---

## Supported Mappings

| Protect Command & Field | Reolink CGI | Conversion & Behavior | Requires `CAMERA_CONTROL=true`? |
|---|---|---|---|
| `ChangeSmartDetectSettings` / `ChangeSmartMotionSettings` → `objectTypes` / `zones[].objectTypes` | None (local filter) | Unions enabled classes from `{"person", "vehicle", "animal"}` (motion stays enabled). No spatial zone filtering. | **No** |
| `ChangeIspSettings` → `brightness`, `contrast`, `saturation`, `hue`, `sharpness` (`0–100`) | `GetImage` / `SetImage` (`bright`, `contrast`, `saturation`, `hue`, `sharpen`) | Maps `0–100` → `0–255` (`round(v * 255 / 100)`), preserving untouched image fields. | Yes |
| `ChangeIspSettings` → `irLedMode` (`"auto"`, `"off"`) | `GetIrLights` / `SetIrLights` (`state`) | Maps `"auto"` → `"Auto"`, `"off"` → `"Off"`. Independent of camera day/night color filter (`SetIsp.dayNight`). | Yes |
| `ChangeSoundLedSettings` → `ledFaceEnabled` / `ledEnabled` (`0`/`1` or `bool`) | `GetPowerLed` / `SetPowerLed` (`eDoorbellLightState`) | Maps enabled → `"On"` (on at night), disabled → `"KeepOff"` (stay off), while preserving the generic `state` field. | Yes |
| `ChangeAnalyticsSettings` → `sensitivity` (`0–100`) | `GetMdAlarm` / `SetMdAlarm` | Inverted scale (`50 - round(v * 49 / 100)`). Applied only when the camera uses a single full-day (`00:00–23:59`) schedule slot. | Yes |
| `ChangeIspSettings` / `ChangeAnalyticsSettings` → `privacyZones` / `masks` | `GetMask` / `SetMask` | Converts each polygon (`0..1000` or `0..1`) to its conservative axis-aligned bounding box scaled to the camera's `screen.{width,height}` (never under-masks). **Refuses writes if > 4 zones** rather than silently dropping a mask. `0` zones disables masking. | Yes + `SYNC_MASKS=true` |
| `ChangeAnalyticsSettings` → `motionZones` / `zones` | `GetMdAlarm` / `SetMdAlarm` (`scope.table`) | Rasterizes the union of Protect inclusion polygons onto the camera's reported `cols × rows` grid (`'1'` = active, `'0'` = excluded) while preserving existing schedules/sensitivity. Empty zone lists are ignored. | Yes + `SYNC_ZONES=true` |

---

## Verification Notes for `SYNC_MASKS` and `SYNC_ZONES`

- **Privacy masks (`SYNC_MASKS=true`):** After enabling and drawing a test mask in Protect, visually verify that the black rectangle appears on the main stream, sub stream, **and** snapshots before relying on it for privacy.
- **Motion zones (`SYNC_ZONES=true`):** Verify on your camera that the painted active cells in Reolink's motion zone grid match the region drawn in Protect (especially if mirror or flip is enabled on the camera).

---

## Intentional Non-Goals

- **No two-way (Reolink → Protect) sync:** Protect's camera protocol treats Protect as the source of truth and has no camera-initiated settings push; pushing changes back would require Protect admin API credentials and introduce rounding/reconnect feedback loops.
- **No remote reboot, firmware updates, or encoder changes (`SetEnc`):** Omitted to avoid disrupting active RTSP streams or camera availability.
