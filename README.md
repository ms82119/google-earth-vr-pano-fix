# Google Earth VR — User-Submitted Panorama Fix

Restores user-submitted (contributed, type-10) Street View panoramas in **Google Earth VR** (Steam build `2483525`) using a reversible in-memory hook and Google's documented **Map Tiles API**.

- **Zero modification to `Earth.exe`** — delete `avrt.dll` (or run `Uninstall.bat`) to return to stock.
- **No WinDbg, Python, or compilers required** for end users — just download the release zip.
- **Automatic start & exit** — launches minimized with Earth VR from Steam and exits when you close Earth VR.
- **Bring Your Own Key (BYOK)** — stored securely in **Windows Credential Manager**, never in plaintext files.
- **Official Street View untouched** (`geo0.ggpht.com/cbk`).

---

## Quick Install
1. Download **`EarthVR-PanoFix-v1.0.1.zip`** from the [Releases](https://github.com/ms82119/google-earth-vr-pano-fix/releases) page and extract it.
2. Close Google Earth VR if it is running, then double-click **`Install.bat`**.
   - Auto-detects your Steam `EarthVR` folder (including secondary Steam libraries).
   - Places the reversible `avrt.dll` hook next to `Earth.exe`.
   - Copies `EarthVR-PanoBridge.exe` to `%LOCALAPPDATA%\GoogleEarthVRRestoration` and enables auto-start/auto-exit.
3. Launch **Google Earth VR normally from Steam**.
   - On first launch, paste your **Google Map Tiles API key** when prompted (saved in Windows Credential Manager).
   - On every launch after that, the bridge starts minimized automatically and closes when Earth VR exits.

Click the minimized **Earth VR Panorama Bridge** window in your taskbar anytime to view required panorama attribution, open the **Report a problem** link, check tile usage, or change/forget your API key.

> **Note:** Because `EarthVR-PanoBridge.exe` is an unsigned PyInstaller binary, Windows SmartScreen may show a warning on first run. You can verify checksums against `SHA256SUMS.txt` or build directly from source below.

---

## Free-Tier Google Map Tiles API Key Setup
Google Map Tiles API **Street View Tiles** includes **100,000 free requests/month** (typically ~40–130 requests per panorama, so ~800–2,000+ panoramas/month stay free). A Google Cloud billing account is required to enable the API.

To ensure you are **never billed by accident**:
1. Create a Google Cloud project and enable **Map Tiles API**.
2. Create an API key restricted to **Map Tiles API** only.
3. Under **APIs & Services → Map Tiles API → Quotas**, cap **Street View tile requests** at `100,000 / month` (or lower) and optionally set a $1 budget alert.

*Never share or commit your API key. Cesium ion tokens are not compatible (they target an experimental Street View Static/metadata endpoint rather than Google's Map Tiles API, and direct contributed-ID lookups returned `ZERO_RESULTS` in testing).*

---

## Uninstall
Double-click **`Uninstall.bat`** (or run `powershell -ExecutionPolicy Bypass -File plugin\uninstall.ps1 -RemoveState`).
To also remove your saved API key from Windows Credential Manager, click **Forget Key** in the bridge window first (or run `python -B plugin\bridge_app.py --forget-key`).

---

## Repository Layout
```
plugin/
  avrt_proxy.c         # Reversible avrt.dll proxy hook (in-memory only, 2 x64 CALL patches)
  avrt.def             # Exact 20 System32\avrt.dll export definitions
  bridge_app.py        # Companion GUI/CLI bridge (Windows Credential Manager, auto-exit)
  pano_bridge_core.py  # Local 127.0.0.1 HTTP server, LRU cache, session & tile logic
  build.ps1            # Builds avrt.dll via Zig
  install.ps1          # Auto-detecting Steam installer (also writes bridge_launch.cfg)
  uninstall.ps1        # Clean uninstaller
  Install.bat          # Double-click wrapper for install.ps1
  Uninstall.bat        # Double-click wrapper for uninstall.ps1
  release.ps1          # Builds avrt.dll + EarthVR-PanoBridge.exe + release zip
scripts/
  streetview_tile_adapter.py  # Documented Google Map Tiles API client
```

## Build From Source
Requires Windows 10/11 (x64), [Zig](https://ziglang.org/) (`winget install --id zig.zig --exact --scope user`), and Python 3.12+ with `pillow` and `pyinstaller`:

```powershell
python -m pip install --user pillow pyinstaller
powershell -NoProfile -ExecutionPolicy Bypass -File plugin\release.ps1
```

Output: `plugin\release\EarthVR-PanoFix-v1.0.1.zip` with `SHA256SUMS.txt`.

## Troubleshooting & Logs
Click **Open Logs** in the **Earth VR Panorama Bridge** window (or open `%LOCALAPPDATA%\GoogleEarthVRRestoration`) to grab:
- **`hook.log`** — hook install, `Earth.exe` SHA-256 check, auto-start, and bridge connection status.
- **`bridge.log`** — startup/shutdown summary, resolved panorama IDs, HTTP error codes (`403`/`404`/`429`), and any unexpected errors (auto-rotated at 256 KB; API keys, session tokens, and raw URLs are scrubbed/never logged).

Both logs are safe to attach when opening a GitHub Issue.

## Compatibility & Notes
- Supports Steam Google Earth VR build **`2483525`** (`Earth.exe` SHA-256 `B07109D7A394BA011BD7AA5D27BF05F41B9954346E11AC8DE2073FBD326A1DA7`). Unknown builds safely abort hooking.
- Uses `avrt.dll` rather than `version.dll` because Windows' `AcGenral.dll` compatibility shim pre-loads `System32\version.dll` before `Earth.exe`'s imports resolve.
- Does not redistribute Google Earth VR binaries or Google Maps imagery; serves tiles strictly in memory with `Cache-Control: private, no-store`. Users are responsible for complying with Google Maps Platform and Google Earth terms.
- Licensed under the [MIT License](LICENSE).
