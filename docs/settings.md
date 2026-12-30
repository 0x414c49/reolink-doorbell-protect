# Settings Synchronization Reference

Settings synchronization is deliberately **one-way (UniFi Protect → Reolink)** and **disabled by default (`CAMERA_CONTROL=false`)**.

Protect UI acknowledgments confirm protocol receipt only. Check the bridge logs for `Verified camera update` to confirm camera readback.

## Safety Model

1. **Read-only by default:** With `CAMERA_CONTROL=false`, the bridge never sends any `Set*` CGI command to the camera. Local smart-detection class filtering (`ChangeSmartDetectSettings` / `ChangeSmartMotionSettings`) still works with zero camera writes.
2. **Baseline replay guard:** The bridge logs the first valid value per field as a baseline without logging its contents. It only writes subsequent changes. If Protect omits the initial replay, the first isolated edit can become the baseline.
3. **Read-modify-write + readback verification:** Before writing, the bridge fetches the camera's current setting (`Get*`), preserves unrelated fields, writes once (`Set*`), and reads back (`Get*`) to verify the change took effect. Failed writes are not cached as applied, so retries work cleanly.
4. **Ordered FIFO execution:** Settings updates run sequentially through a dedicated queue so accepted edits stay in order. When a queue fills, the bridge replies with a busy error and logs the command name. Verify readback after a burst.
5. **Permission-denial latching:** If the camera rejects a write with a permission error (such as a non-admin account), the bridge disables settings writes for the remainder of that session rather than hammering the camera.

---

## Supported Mappings

| Protect Command & Field | Reolink CGI | Conversion & Behavior | Requires `CAMERA_CONTROL=true`? |
|---|---|---|---|
| `ChangeSmartDetectSettings` / `ChangeSmartMotionSettings` → `objectTypes` / `zones[].objectTypes` | None (local filter) | Unions enabled classes from `{"person", "vehicle", "animal"}` (motion stays enabled). No spatial zone filtering. | **No** |
| `ChangeIspSettings` → `brightness`, `contrast`, `saturation`, `hue`, `sharpness` (`0–100`) | `GetImage` / `SetImage` (`bright`, `contrast`, `saturation`, `hue`, `sharpen`) | Maps `0–100` → `0–255` (`round(v * 255 / 100)`), preserving untouched image fields. | Yes |
| `ChangeIspSettings` → `irLedMode` (`"auto"`, `"off"`) | `GetIrLights` / `SetIrLights` (`state`) | Maps `"auto"` → `"Auto"`, `"off"` → `"Off"`. Independent of camera day/night color filter (`SetIsp.dayNight`). | Yes |
| `ChangeSoundLedSettings` → `ledFaceEnabled` / `ledEnabled` (`0`/`1` or `bool`) | `GetPowerLed` / `SetPowerLed` (`eDoorbellLightState`) | Maps enabled → `"On"` (on at night), disabled → `"KeepOff"` (stay off), while preserving the generic `state` field. | Yes |
| `ChangeAnalyticsSettings` → `sensitivity` (`0–100`) | `GetMdAlarm` / `SetMdAlarm` | Inverted scale (`50 - round(v * 49 / 100)`). With `useNewSens=1`, updates only `newSens.sensDef`. In legacy mode, updates only a single full-day slot. Preserves inactive schedules. | Yes |
| `ChangeIspSettings` / `ChangeAnalyticsSettings` → `privacyZones` / `masks` | `GetMask` / `SetMask` | Converts up to four validated polygons to outward-rounded camera rectangles. Existing rectangles must report consistent screen dimensions. Only an explicit empty list can clear masks. Invalid updates leave the current masks in place. | Yes + `SYNC_MASKS=true` |
| `ChangeAnalyticsSettings` → `motionZones` / `zones` | `GetMdAlarm` / `SetMdAlarm` (`scope.table`) | Rasterizes the union of Protect inclusion polygons onto the camera's reported `cols × rows` grid (`'1'` = active, `'0'` = excluded) while preserving existing schedules/sensitivity. Cells require positive overlap. Empty zone lists and all-zero results are ignored. | Yes + `SYNC_ZONES=true` |

---

## Geometry limits

Use one scale per polygon collection. The bridge accepts 0–1000 coordinates or normalized 0–1 coordinates. A floating-point value distinguishes normalized coordinates when every point is a corner. Integer-only zero/one shapes need a normalized sibling. Redundant points along a straight edge and a closing copy of the first vertex are allowed. Mixed scales, repeated vertices, backtracking and self-intersections are rejected. The limits are 64 vertices per polygon and 32 motion polygons.

For an empty mask list with a valid enable flag, the first rectangle uses the Reolink Web UI default of 1024 × 768. This also applies after clearing all masks. Verify coverage on your camera.

## Verification Notes for `SYNC_MASKS` and `SYNC_ZONES`

- **Privacy masks (`SYNC_MASKS=true`):** After enabling and drawing a test mask in Protect, visually verify that the black rectangle appears on the main stream, sub stream, **and** snapshots before relying on it for privacy.
- **Motion zones (`SYNC_ZONES=true`):** Verify on your camera that the painted active cells in Reolink's motion zone grid match the region drawn in Protect (especially if mirror or flip is enabled on the camera).

---

## Intentional Non-Goals

- **No two-way (Reolink → Protect) sync:** Protect's camera protocol treats Protect as the source of truth and has no camera-initiated settings push; pushing changes back would require Protect admin API credentials and introduce rounding/reconnect feedback loops.
- **No remote reboot, firmware updates, or encoder changes (`SetEnc`):** Omitted to avoid disrupting active RTSP streams or camera availability.
