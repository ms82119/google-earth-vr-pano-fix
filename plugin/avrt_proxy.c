/*
 * Google Earth VR - User-Submitted Panorama Restoration Hook (avrt.dll proxy)
 *
 * Reversible, in-memory-only redirector for Earth VR build 2483525.
 *   - Uses avrt.dll (unlike version.dll, not pre-loaded by Windows AcGenral shim).
 *   - Never modifies Earth.exe on disk; delete avrt.dll to uninstall.
 *   - Verifies Earth.exe SHA-256 and exact 5-byte CALL opcodes before patching.
 *   - Forwards all 20 avrt.dll exports cleanly to System32\avrt.dll.
 *   - Redirects only user-submitted lh6/lh5 requests to the local 127.0.0.1 bridge
 *     while the bridge mutex is active; otherwise passes through 100% stock.
 *   - Official Street View (geo0.ggpht.com/cbk) is never touched.
 */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <bcrypt.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* Verified SHA-256 of Steam app 348250, build 2483525 Earth.exe */
static const uint8_t EXPECTED_SHA256[32] = {
    0xb0, 0x71, 0x09, 0xd7, 0xa3, 0x94, 0xba, 0x01,
    0x1b, 0xd7, 0xaa, 0x5d, 0x27, 0xbf, 0x05, 0xf4,
    0x1b, 0x99, 0x54, 0x34, 0x6e, 0x11, 0xac, 0x8d,
    0xe2, 0x07, 0x3f, 0xbd, 0x32, 0x6a, 0x1d, 0xa7
};

/* Verified 5-byte E8 <rel32> CALL sites to GURL::InitCanonical (RVA 0x2CB6C0) */
#define RVA_PREVIEW_CALL  0x91E9D9u
#define RVA_TILE_CALL     0x69FCF1u
#define RVA_INIT_CANON    0x2CB6C0u

static const uint8_t EXPECTED_PREVIEW_BYTES[5] = { 0xE8, 0xE2, 0xCC, 0x9A, 0xFF };
static const uint8_t EXPECTED_TILE_BYTES[5]    = { 0xE8, 0xCA, 0xB9, 0xC2, 0xFF };

#define PREVIEW_HOST      "https://lh6.googleusercontent.com"
#define PREVIEW_HOST_LEN  33u
#define TILE_HOST         "https://lh5.ggpht.com/"
#define TILE_HOST_LEN     22u
#define MAX_TILE_URL_LEN  220u

#define BRIDGE_MUTEX_NAME L"Local\\EarthVRPanoFixBridge"
#define LOCAL_CFG_REL     L"\\GoogleEarthVRRestoration\\bridge.cfg"
#define LOCAL_LAUNCH_REL  L"\\GoogleEarthVRRestoration\\bridge_launch.cfg"
#define LOCAL_LOG_REL     L"\\GoogleEarthVRRestoration\\hook.log"

/* MSVC x64 std::string ABI (32 bytes) */
typedef struct MsvcString {
    union {
        char buf[16];
        const char* ptr;
    } data;
    uint64_t size;
    uint64_t cap;
} MsvcString;

typedef void* (__fastcall *InitCanonicalFn)(void* out_gurl, const MsvcString* spec);

typedef struct BridgeConfig {
    LONG active;
    uint16_t port;
    char nonce[36];
    char preview_base[48];   /* "http://127.0.0.1:<port>" */
    char tile_prefix[96];    /* "http://127.0.0.1:<port>/earthvr-local/<nonce>/" */
    size_t preview_len;
    size_t tile_prefix_len;
} BridgeConfig;

/* Global state */
static HMODULE g_real_avrt = NULL;
static INIT_ONCE g_avrt_once = INIT_ONCE_STATIC_INIT;
static const char* const AVRT_NAMES[20] = {
    "AvCreateTaskIndex",
    "AvQuerySystemResponsiveness",
    "AvQueryTaskIndexValue",
    "AvRevertMmThreadCharacteristics",
    "AvRtCreateThreadOrderingGroup",
    "AvRtCreateThreadOrderingGroupExA",
    "AvRtCreateThreadOrderingGroupExW",
    "AvRtDeleteThreadOrderingGroup",
    "AvRtJoinThreadOrderingGroup",
    "AvRtLeaveThreadOrderingGroup",
    "AvRtWaitOnThreadOrderingGroup",
    "AvSetMmMaxThreadCharacteristicsA",
    "AvSetMmMaxThreadCharacteristicsW",
    "AvSetMmThreadCharacteristicsA",
    "AvSetMmThreadCharacteristicsW",
    "AvSetMmThreadPriority",
    "AvSetMultimediaMode",
    "AvTaskIndexYield",
    "AvTaskIndexYieldCancel",
    "AvThreadOpenTaskIndex",
};
FARPROC g_avrt_fns[20] = { 0 };

static InitCanonicalFn g_orig_init_canonical = NULL;
static uint8_t* g_stub_page = NULL;
static SRWLOCK g_cfg_lock = SRWLOCK_INIT;
static volatile ULONGLONG g_last_check_ms = 0;
static BridgeConfig g_cfg = { 0 };
static volatile LONG g_hook_installed = 0;

/* Safe minimal logger (never logs keys, tokens, or URLs) */
static void hook_log(const char* msg) {
    wchar_t base[MAX_PATH];
    DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", base, MAX_PATH);
    if (n == 0 || n >= MAX_PATH - 48) return;
    wchar_t dir[MAX_PATH];
    _snwprintf_s(dir, MAX_PATH, _TRUNCATE, L"%s\\GoogleEarthVRRestoration", base);
    CreateDirectoryW(dir, NULL);
    wchar_t path[MAX_PATH];
    _snwprintf_s(path, MAX_PATH, _TRUNCATE, L"%s%s", base, LOCAL_LOG_REL);
    HANDLE h = CreateFileW(path, FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE,
                           NULL, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE) return;
    SYSTEMTIME st;
    GetSystemTime(&st);
    char line[256];
    int len = _snprintf_s(line, sizeof(line), _TRUNCATE,
                          "%04u-%02u-%02uT%02u:%02u:%02uZ %s\r\n",
                          st.wYear, st.wMonth, st.wDay, st.wHour, st.wMinute, st.wSecond, msg);
    if (len > 0) {
        DWORD written = 0;
        WriteFile(h, line, (DWORD)len, &written, NULL);
    }
    CloseHandle(h);
}

/* Lazy-load real System32\avrt.dll and populate all 20 export pointers */
static BOOL CALLBACK load_real_avrt_cb(PINIT_ONCE once, PVOID param, PVOID* ctx) {
    (void)once; (void)param; (void)ctx;
    wchar_t sysdir[MAX_PATH];
    UINT n = GetSystemDirectoryW(sysdir, MAX_PATH);
    if (n == 0 || n >= MAX_PATH - 16) return FALSE;
    wchar_t full[MAX_PATH];
    _snwprintf_s(full, MAX_PATH, _TRUNCATE, L"%s\\avrt.dll", sysdir);
    g_real_avrt = LoadLibraryW(full);
    if (!g_real_avrt) return FALSE;
    for (int i = 0; i < 20; i++) {
        g_avrt_fns[i] = GetProcAddress(g_real_avrt, AVRT_NAMES[i]);
    }
    return TRUE;
}

FARPROC avrt_ensure_fn(int idx) {
    InitOnceExecuteOnce(&g_avrt_once, load_real_avrt_cb, NULL, NULL);
    return (idx >= 0 && idx < 20) ? g_avrt_fns[idx] : NULL;
}

/*
 * Architecture-exact x64 tail-call thunks for all 20 avrt.dll exports.
 * Preserves all integer/XMM/stack arguments and LastError untouched.
 */
#define AVRT_THUNK(name, idx) \
    __asm__( \
        ".globl " #name "\n" \
        ".def " #name "; .scl 2; .type 32; .endef\n" \
        #name ":\n" \
        "  movq g_avrt_fns+" #idx "*8(%rip), %rax\n" \
        "  testq %rax, %rax\n" \
        "  jnz 1f\n" \
        "  subq $0x68, %rsp\n" \
        "  movq %rcx, 0x20(%rsp)\n" \
        "  movq %rdx, 0x28(%rsp)\n" \
        "  movq %r8,  0x30(%rsp)\n" \
        "  movq %r9,  0x38(%rsp)\n" \
        "  movq %r10, 0x40(%rsp)\n" \
        "  movq %r11, 0x48(%rsp)\n" \
        "  movl $" #idx ", %ecx\n" \
        "  call avrt_ensure_fn\n" \
        "  movq 0x20(%rsp), %rcx\n" \
        "  movq 0x28(%rsp), %rdx\n" \
        "  movq 0x30(%rsp), %r8\n" \
        "  movq 0x38(%rsp), %r9\n" \
        "  movq 0x40(%rsp), %r10\n" \
        "  movq 0x48(%rsp), %r11\n" \
        "  addq $0x68, %rsp\n" \
        "  testq %rax, %rax\n" \
        "  jz 2f\n" \
        "1:\n" \
        "  jmp *%rax\n" \
        "2:\n" \
        "  ret\n" \
    );

AVRT_THUNK(AvCreateTaskIndex, 0)
AVRT_THUNK(AvQuerySystemResponsiveness, 1)
AVRT_THUNK(AvQueryTaskIndexValue, 2)
AVRT_THUNK(AvRevertMmThreadCharacteristics, 3)
AVRT_THUNK(AvRtCreateThreadOrderingGroup, 4)
AVRT_THUNK(AvRtCreateThreadOrderingGroupExA, 5)
AVRT_THUNK(AvRtCreateThreadOrderingGroupExW, 6)
AVRT_THUNK(AvRtDeleteThreadOrderingGroup, 7)
AVRT_THUNK(AvRtJoinThreadOrderingGroup, 8)
AVRT_THUNK(AvRtLeaveThreadOrderingGroup, 9)
AVRT_THUNK(AvRtWaitOnThreadOrderingGroup, 10)
AVRT_THUNK(AvSetMmMaxThreadCharacteristicsA, 11)
AVRT_THUNK(AvSetMmMaxThreadCharacteristicsW, 12)
AVRT_THUNK(AvSetMmThreadCharacteristicsA, 13)
AVRT_THUNK(AvSetMmThreadCharacteristicsW, 14)
AVRT_THUNK(AvSetMmThreadPriority, 15)
AVRT_THUNK(AvSetMultimediaMode, 16)
AVRT_THUNK(AvTaskIndexYield, 17)
AVRT_THUNK(AvTaskIndexYieldCancel, 18)
AVRT_THUNK(AvThreadOpenTaskIndex, 19)

/* Helpers for MSVC std::string read */
static const char* msvc_str_data(const MsvcString* s) {
    return (s->cap >= 16u) ? s->data.ptr : s->data.buf;
}

static int is_hex_lower(char c) {
    return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
}

/* Refresh bridge config at most once per second; returns 1 and fills `out` if active. */
static int get_active_bridge(BridgeConfig* out) {
    ULONGLONG now = GetTickCount64();
    if (now - g_last_check_ms < 1000u) {
        AcquireSRWLockShared(&g_cfg_lock);
        int ok = g_cfg.active != 0;
        if (ok) *out = g_cfg;
        ReleaseSRWLockShared(&g_cfg_lock);
        return ok;
    }

    AcquireSRWLockExclusive(&g_cfg_lock);
    if (now - g_last_check_ms >= 1000u) {
        g_last_check_ms = now;
        BridgeConfig next;
        memset(&next, 0, sizeof(next));

        HANDLE mtx = OpenMutexW(SYNCHRONIZE, FALSE, BRIDGE_MUTEX_NAME);
        if (mtx != NULL) {
            CloseHandle(mtx);
            wchar_t base[MAX_PATH];
            DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", base, MAX_PATH);
            if (n > 0 && n < MAX_PATH - 48) {
                wchar_t path[MAX_PATH];
                _snwprintf_s(path, MAX_PATH, _TRUNCATE, L"%s%s", base, LOCAL_CFG_REL);
                HANDLE h = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                                       NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
                if (h != INVALID_HANDLE_VALUE) {
                    char buf[160];
                    DWORD rd = 0;
                    if (ReadFile(h, buf, sizeof(buf) - 1, &rd, NULL) && rd > 0) {
                        buf[rd] = '\0';
                        unsigned long port = 0;
                        char nonce[40] = { 0 };
                        const char* p = strstr(buf, "port=");
                        const char* q = strstr(buf, "nonce=");
                        if (p && q) {
                            port = strtoul(p + 5, NULL, 10);
                            size_t nl = 0;
                            const char* ns = q + 6;
                            while (nl < 32 && is_hex_lower(ns[nl])) {
                                nonce[nl] = ns[nl];
                                nl++;
                            }
                            nonce[nl] = '\0';
                            if (port >= 1 && port <= 65535 && nl >= 8 && nl <= 32) {
                                int pl = _snprintf_s(next.preview_base, sizeof(next.preview_base),
                                                     _TRUNCATE, "http://127.0.0.1:%lu", port);
                                int tl = _snprintf_s(next.tile_prefix, sizeof(next.tile_prefix),
                                                     _TRUNCATE, "http://127.0.0.1:%lu/earthvr-local/%s/",
                                                     port, nonce);
                                if (pl > 0 && tl > 0) {
                                    next.port = (uint16_t)port;
                                    next.preview_len = (size_t)pl;
                                    next.tile_prefix_len = (size_t)tl;
                                    memcpy(next.nonce, nonce, nl + 1);
                                    next.active = 1;
                                }
                            }
                        }
                    }
                    CloseHandle(h);
                }
            }
        }
        if (next.active != g_cfg.active || next.port != g_cfg.port) {
            hook_log(next.active ? "BRIDGE_CONNECTED" : "BRIDGE_DISCONNECTED");
        }
        g_cfg = next;
    }
    int ok = g_cfg.active != 0;
    if (ok) *out = g_cfg;
    ReleaseSRWLockExclusive(&g_cfg_lock);
    return ok;
}

/* Hook for RVA 0x91E9D9 (preview base GURL::InitCanonical call) */
static void* __fastcall Hook_Preview(void* out_gurl, const MsvcString* spec) {
    if (spec && spec->size == PREVIEW_HOST_LEN) {
        const char* data = msvc_str_data(spec);
        if (data && memcmp(data, PREVIEW_HOST, PREVIEW_HOST_LEN) == 0) {
            BridgeConfig cfg;
            if (get_active_bridge(&cfg)) {
                MsvcString fake;
                fake.data.ptr = cfg.preview_base;
                fake.size = cfg.preview_len;
                fake.cap = sizeof(cfg.preview_base) - 1u; /* >= 16 => pointer mode */
                return g_orig_init_canonical(out_gurl, &fake);
            }
        }
    }
    return g_orig_init_canonical(out_gurl, spec);
}

/* Hook for RVA 0x69FCF1 (PhotoTile::GetURL GURL::InitCanonical call) */
static void* __fastcall Hook_Tile(void* out_gurl, const MsvcString* spec) {
    if (spec && spec->size > TILE_HOST_LEN && spec->size <= MAX_TILE_URL_LEN) {
        const char* data = msvc_str_data(spec);
        if (data && memcmp(data, TILE_HOST, TILE_HOST_LEN) == 0) {
            BridgeConfig cfg;
            if (get_active_bridge(&cfg)) {
                size_t tail_len = (size_t)spec->size - TILE_HOST_LEN;
                char url_buf[512];
                if (cfg.tile_prefix_len + tail_len < sizeof(url_buf)) {
                    memcpy(url_buf, cfg.tile_prefix, cfg.tile_prefix_len);
                    memcpy(url_buf + cfg.tile_prefix_len, data + TILE_HOST_LEN, tail_len);
                    url_buf[cfg.tile_prefix_len + tail_len] = '\0';
                    MsvcString fake;
                    fake.data.ptr = url_buf;
                    fake.size = cfg.tile_prefix_len + tail_len;
                    fake.cap = sizeof(url_buf) - 1u; /* >= 16 => pointer mode */
                    return g_orig_init_canonical(out_gurl, &fake);
                }
            }
        }
    }
    return g_orig_init_canonical(out_gurl, spec);
}

/* Compute SHA-256 of the running executable file on disk using Windows BCrypt. */
static int verify_earth_sha256(const wchar_t* exe_path) {
    HANDLE f = CreateFileW(exe_path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                           NULL, OPEN_EXISTING, FILE_FLAG_SEQUENTIAL_SCAN, NULL);
    if (f == INVALID_HANDLE_VALUE) return 0;

    BCRYPT_ALG_HANDLE alg = NULL;
    BCRYPT_HASH_HANDLE hash = NULL;
    int match = 0;

    if (BCryptOpenAlgorithmProvider(&alg, BCRYPT_SHA256_ALGORITHM, NULL, 0) == 0) {
        if (BCryptCreateHash(alg, &hash, NULL, 0, NULL, 0, 0) == 0) {
            uint8_t buf[65536];
            DWORD rd = 0;
            int io_ok = 1;
            while (ReadFile(f, buf, sizeof(buf), &rd, NULL) && rd > 0) {
                if (BCryptHashData(hash, buf, rd, 0) != 0) {
                    io_ok = 0;
                    break;
                }
            }
            if (io_ok) {
                uint8_t digest[32];
                if (BCryptFinishHash(hash, digest, sizeof(digest), 0) == 0) {
                    match = (memcmp(digest, EXPECTED_SHA256, 32) == 0);
                }
            }
            BCryptDestroyHash(hash);
        }
        BCryptCloseAlgorithmProvider(alg, 0);
    }
    CloseHandle(f);
    return match;
}

/* Allocate a 4 KiB page within +/-1.75 GiB of target so a 5-byte E8 rel32 call reaches it. */
static uint8_t* alloc_near_module(uint8_t* target) {
    SYSTEM_INFO si;
    GetSystemInfo(&si);
    uint64_t gran = si.dwAllocationGranularity ? si.dwAllocationGranularity : 0x10000u;
    uint64_t base = (uint64_t)(uintptr_t)target;
    uint64_t lo = (base > 0x70000000u) ? ((base - 0x70000000u) & ~(gran - 1u)) : gran;
    uint64_t hi = base + 0x70000000u;

    for (uint64_t addr = (base & ~(gran - 1u)) + gran; addr < hi; ) {
        MEMORY_BASIC_INFORMATION mbi;
        if (VirtualQuery((LPCVOID)(uintptr_t)addr, &mbi, sizeof(mbi)) == 0) break;
        if (mbi.State == MEM_FREE && mbi.RegionSize >= 4096) {
            uint64_t aligned = ((uint64_t)(uintptr_t)mbi.BaseAddress + gran - 1u) & ~(gran - 1u);
            if (aligned + 4096 <= (uint64_t)(uintptr_t)mbi.BaseAddress + mbi.RegionSize) {
                void* p = VirtualAlloc((LPVOID)(uintptr_t)aligned, 4096, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
                if (p) return (uint8_t*)p;
            }
        }
        addr = (uint64_t)(uintptr_t)mbi.BaseAddress + mbi.RegionSize;
    }
    for (uint64_t addr = (base & ~(gran - 1u)) - gran; addr >= lo; addr -= gran) {
        MEMORY_BASIC_INFORMATION mbi;
        if (VirtualQuery((LPCVOID)(uintptr_t)addr, &mbi, sizeof(mbi)) == 0) break;
        if (mbi.State == MEM_FREE) {
            void* p = VirtualAlloc((LPVOID)(uintptr_t)addr, 4096, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
            if (p) return (uint8_t*)p;
        }
        if (addr < gran) break;
    }
    return NULL;
}

/* Write mov rax, imm64; jmp rax (12 bytes) */
static void write_abs_jump(uint8_t* dst, void* fn) {
    dst[0] = 0x48;
    dst[1] = 0xB8;
    uint64_t a = (uint64_t)(uintptr_t)fn;
    memcpy(dst + 2, &a, 8);
    dst[10] = 0xFF;
    dst[11] = 0xE0;
}

/* Patch a single 5-byte E8 rel32 CALL site */
static int patch_call_site(uint8_t* site, const uint8_t expected[5], uint8_t* stub) {
    if (memcmp(site, expected, 5) != 0) return 0;
    int64_t rel = (int64_t)(uintptr_t)stub - (int64_t)(uintptr_t)(site + 5);
    if (rel < INT32_MIN || rel > INT32_MAX) return 0;
    DWORD old_prot = 0;
    if (!VirtualProtect(site, 5, PAGE_EXECUTE_READWRITE, &old_prot)) return 0;
    uint8_t patch[5];
    patch[0] = 0xE8;
    int32_t r32 = (int32_t)rel;
    memcpy(patch + 1, &r32, 4);
    memcpy(site, patch, 5);
    FlushInstructionCache(GetCurrentProcess(), site, 5);
    DWORD dummy = 0;
    VirtualProtect(site, 5, old_prot, &dummy);
    return 1;
}

/* Auto-start the companion bridge if bridge_launch.cfg is present and mutex is not active. */
static void maybe_autostart_bridge(void) {
    HANDLE mtx = OpenMutexW(SYNCHRONIZE, FALSE, BRIDGE_MUTEX_NAME);
    if (mtx != NULL) {
        CloseHandle(mtx);
        return;
    }

    wchar_t base[MAX_PATH];
    DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", base, MAX_PATH);
    if (n == 0 || n >= MAX_PATH - 64) return;

    wchar_t path[MAX_PATH];
    _snwprintf_s(path, MAX_PATH, _TRUNCATE, L"%s%s", base, LOCAL_LAUNCH_REL);
    HANDLE h = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                           NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE) return;

    char raw[1024];
    DWORD rd = 0;
    BOOL ok_read = ReadFile(h, raw, sizeof(raw) - 1, &rd, NULL);
    CloseHandle(h);
    if (!ok_read || rd == 0) return;
    raw[rd] = '\0';

    /* Trim CR/LF and require the cmd= prefix. */
    const char* line = (strncmp(raw, "cmd=", 4) == 0) ? (raw + 4) : raw;
    while (*line == ' ' || *line == '\t') line++;
    size_t len = strlen(line);
    while (len > 0 && (line[len - 1] == '\r' || line[len - 1] == '\n' || line[len - 1] == ' ')) {
        len--;
    }
    if (len < 4 || len > 768) {
        hook_log("BRIDGE_AUTOSTART_SKIPPED invalid_cfg");
        return;
    }

    char cmd_utf8[900];
    int cl = _snprintf_s(cmd_utf8, sizeof(cmd_utf8), _TRUNCATE,
                         "%.*s --parent-pid %lu", (int)len, line, GetCurrentProcessId());
    if (cl <= 0) return;

    wchar_t cmd_w[960];
    if (MultiByteToWideChar(CP_UTF8, 0, cmd_utf8, -1, cmd_w, 960) <= 0) return;

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    memset(&si, 0, sizeof(si));
    memset(&pi, 0, sizeof(pi));
    si.cb = sizeof(si);

    if (CreateProcessW(NULL, cmd_w, NULL, NULL, FALSE,
                       DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                       NULL, NULL, &si, &pi)) {
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
        hook_log("BRIDGE_AUTOSTART_OK");
    } else {
        hook_log("BRIDGE_AUTOSTART_FAILED");
    }
}

static DWORD WINAPI init_thread(LPVOID param) {
    (void)param;
    wchar_t exe_path[MAX_PATH];
    DWORD n = GetModuleFileNameW(NULL, exe_path, MAX_PATH);
    if (n == 0 || n >= MAX_PATH) return 0;

    /* Only activate inside Earth.exe */
    const wchar_t* base_name = wcsrchr(exe_path, L'\\');
    base_name = base_name ? base_name + 1 : exe_path;
    if (_wcsicmp(base_name, L"Earth.exe") != 0) return 0;

    hook_log("INIT_START Earth.exe (avrt.dll proxy)");

    if (!verify_earth_sha256(exe_path)) {
        hook_log("INIT_ABORT sha256_mismatch");
        return 0;
    }

    uint8_t* mod_base = (uint8_t*)GetModuleHandleW(NULL);
    if (!mod_base) {
        hook_log("INIT_ABORT no_module_base");
        return 0;
    }

    uint8_t* preview_site = mod_base + RVA_PREVIEW_CALL;
    uint8_t* tile_site    = mod_base + RVA_TILE_CALL;
    if (memcmp(preview_site, EXPECTED_PREVIEW_BYTES, 5) != 0 ||
        memcmp(tile_site, EXPECTED_TILE_BYTES, 5) != 0) {
        hook_log("INIT_ABORT opcode_mismatch");
        return 0;
    }

    g_orig_init_canonical = (InitCanonicalFn)(uintptr_t)(mod_base + RVA_INIT_CANON);
    g_stub_page = alloc_near_module(mod_base);
    if (!g_stub_page) {
        hook_log("INIT_ABORT stub_alloc_failed");
        return 0;
    }

    uint8_t* preview_stub = g_stub_page;
    uint8_t* tile_stub    = g_stub_page + 16;
    write_abs_jump(preview_stub, (void*)(uintptr_t)Hook_Preview);
    write_abs_jump(tile_stub,    (void*)(uintptr_t)Hook_Tile);

    DWORD old_prot = 0;
    if (!VirtualProtect(g_stub_page, 4096, PAGE_EXECUTE_READ, &old_prot)) {
        hook_log("INIT_ABORT stub_protect_failed");
        return 0;
    }
    FlushInstructionCache(GetCurrentProcess(), g_stub_page, 32);

    int ok_p = patch_call_site(preview_site, EXPECTED_PREVIEW_BYTES, preview_stub);
    int ok_t = patch_call_site(tile_site, EXPECTED_TILE_BYTES, tile_stub);
    if (ok_p && ok_t) {
        InterlockedExchange(&g_hook_installed, 1);
        hook_log("HOOKS_INSTALLED ok");
        maybe_autostart_bridge();
    } else {
        hook_log("INIT_ABORT patch_failed");
    }
    return 0;
}

BOOL WINAPI DllMain(HINSTANCE inst, DWORD reason, LPVOID reserved) {
    (void)reserved;
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(inst);
        HANDLE t = CreateThread(NULL, 0, init_thread, NULL, 0, NULL);
        if (t) CloseHandle(t);
    }
    return TRUE;
}
