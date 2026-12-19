# Earth VR User-Submitted Panorama Fix

Restores user-submitted (contributed, type-10) Street View panoramas in **Google Earth VR** (Steam build `2483525`) using Google's documented **Map Tiles API**.

## Quick Install (GitHub Release — No Python or Tools Needed)
1. Download and extract **`EarthVR-PanoFix-v1.0.1.zip`** from Releases.
2. Close Google Earth VR if running, then double-click **`Install.bat`**.
   - Auto-detects your Steam `EarthVR` folder (including secondary Steam libraries).
   - Places the reversible `avrt.dll` proxy next to `Earth.exe` (**never modifies `Earth.exe`**).
   - Copies `EarthVR-PanoBridge.exe` to `%LOCALAPPDATA%\GoogleEarthVRRestoration` and enables auto-start/auto-exit.
3. Launch **Google Earth VR normally from Steam**.
   - On first launch, a small window asks for your **Google Map Tiles API key** and stores it securely in **Windows Credential Manager**.
   - On every launch after that, the bridge starts minimized automatically and exits cleanly when you close Earth VR.

*(Click the minimized **Earth VR Panorama Bridge** taskbar window anytime to view attribution, open the **Report a problem** link, check tile usage, or change/forget your key.)*

## Free-Tier API Key Setup (Bring Your Own Key)
Google Map Tiles API **Street View Tiles** includes **100,000 free requests/month** (~40–130 requests per panorama, so ~800–2,000+ panoramas/month are free). A Google Cloud billing account is required to enable the API.

To ensure you are **never billed by accident**:
1. Create a Google Cloud project and enable **Map Tiles API**.
2. Create an API key restricted to **Map Tiles API** only.
3. Under **APIs & Services → Map Tiles API → Quotas**, cap **Street View tile requests** at `100,000 / month` (or lower) and optionally set a $1 budget alert.

*Never share or commit your API key. Cesium ion tokens are not compatible (they target an experimental Street View Static/metadata endpoint rather than Google's Map Tiles API, and direct contributed-ID lookups returned `ZERO_RESULTS` in testing).*

## Uninstall
Double-click **`Uninstall.bat`** (or run `powershell -ExecutionPolicy Bypass -File uninstall.ps1 -RemoveState`).
This removes `avrt.dll` and all local bridge files. To also delete your saved API key from Windows Credential Manager, click **Forget Key** in the bridge window first.

## How It Works
- **`avrt.dll` proxy hook** (`avrt_proxy.c`): verifies `Earth.exe` SHA-256 and exact 5-byte `CALL` opcodes (`0x91E9D9`, `0x69FCF1`) before patching in memory only. Redirects `lh6`/`lh5` requests lock-free while the bridge mutex is active; leaves official Street View (`geo0.ggpht.com/cbk`) untouched.
- **`EarthVR-PanoBridge.exe`** (`bridge_app.py` + `pano_bridge_core.py`): local `127.0.0.1` adapter using `Cache-Control: private, no-store` (in-memory only, no saved imagery), displaying required attribution and clickable report-problem links.

## Build From Source
```powershell
# Requires Zig (winget install --id zig.zig --exact --scope user) and Python 3.12 + Pillow + PyInstaller
powershell -ExecutionPolicy Bypass -File plugin\release.ps1
```
Output: `plugin\release\EarthVR-PanoFix-v1.0.1.zip` with `SHA256SUMS.txt`.

## Troubleshooting & Logs
Click **Open Logs** in the **Earth VR Panorama Bridge** window (or open `%LOCALAPPDATA%\GoogleEarthVRRestoration`) to find:
- **`hook.log`** — hook install, `Earth.exe` SHA-256 check, auto-start, and bridge connection status.
- **`bridge.log`** — startup/shutdown summary, resolved panorama IDs, HTTP error codes (`403`/`404`/`429`), and any unexpected errors (auto-rotated at 256 KB; API keys, session tokens, and raw URLs are scrubbed/never logged).

Both logs are safe to attach when opening a GitHub Issue.

## Notes
- Only supports Steam Earth VR build `2483525` (`Earth.exe` SHA-256 `B07109D7A394BA011BD7AA5D27BF05F41B9954346E11AC8DE2073FBD326A1DA7`). Unknown builds safely abort hooking.
- Does not redistribute Google Earth VR binaries or imagery. Review Google Maps Platform and Google Earth terms before sharing builds.
