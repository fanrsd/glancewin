#include "PipeClient.h"
#include <vector>

namespace FaceUnlock {

static std::wstring Utf8ToWide(const std::string& s) {
    if (s.empty()) return L"";
    int n = MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), nullptr, 0);
    std::wstring out(n, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), out.data(), n);
    return out;
}

static void SkipSpace(const std::string& s, size_t& i) {
    while (i < s.size() && (s[i] == ' ' || s[i] == '\t' || s[i] == '\r' || s[i] == '\n')) ++i;
}

static bool ReadHex4(const std::string& s, size_t& i, unsigned& out) {
    if (s.size() - i < 4) return false;
    out = 0;
    for (int n = 0; n < 4; ++n) {
        const char c = s[i++];
        out <<= 4;
        if (c >= '0' && c <= '9') out |= c - '0';
        else if (c >= 'a' && c <= 'f') out |= c - 'a' + 10;
        else if (c >= 'A' && c <= 'F') out |= c - 'A' + 10;
        else return false;
    }
    return true;
}

static void AppendUtf8(std::string& out, unsigned cp) {
    if (cp < 0x80) {
        out += (char)cp;
    } else if (cp < 0x800) {
        out += (char)(0xC0 | (cp >> 6));
        out += (char)(0x80 | (cp & 0x3F));
    } else if (cp < 0x10000) {
        out += (char)(0xE0 | (cp >> 12));
        out += (char)(0x80 | ((cp >> 6) & 0x3F));
        out += (char)(0x80 | (cp & 0x3F));
    } else {
        out += (char)(0xF0 | (cp >> 18));
        out += (char)(0x80 | ((cp >> 12) & 0x3F));
        out += (char)(0x80 | ((cp >> 6) & 0x3F));
        out += (char)(0x80 | (cp & 0x3F));
    }
}

// Read the JSON string starting at s[i] (its opening quote) as UTF-8.
static bool ReadString(const std::string& s, size_t& i, std::string& out) {
    if (i >= s.size() || s[i] != '"') return false;
    ++i;
    out.clear();
    while (i < s.size()) {
        const char c = s[i++];
        if (c == '"') return true;
        if (c != '\\') { out += c; continue; }
        if (i >= s.size()) return false;
        switch (s[i++]) {
            case '"':  out += '"';  break;
            case '\\': out += '\\'; break;
            case '/':  out += '/';  break;
            case 'b':  out += '\b'; break;
            case 'f':  out += '\f'; break;
            case 'n':  out += '\n'; break;
            case 'r':  out += '\r'; break;
            case 't':  out += '\t'; break;
            case 'u': {
                unsigned cp = 0;
                if (!ReadHex4(s, i, cp)) return false;
                if (cp >= 0xD800 && cp < 0xDC00) {  // surrogate pair
                    unsigned lo = 0;
                    if (s.compare(i, 2, "\\u") != 0) return false;
                    i += 2;
                    if (!ReadHex4(s, i, lo) || lo < 0xDC00 || lo > 0xDFFF) return false;
                    cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
                }
                AppendUtf8(out, cp);
                break;
            }
            default: return false;
        }
    }
    return false;  // unterminated
}

// Find where the value of `key` starts in a flat JSON object (no nested
// objects or arrays, which is all the unlock reply ever contains).
static bool FindValue(const std::string& json, const std::string& key, size_t& i) {
    i = 0;
    SkipSpace(json, i);
    if (i >= json.size() || json[i] != '{') return false;
    ++i;
    std::string text;
    while (true) {
        SkipSpace(json, i);
        if (!ReadString(json, i, text)) return false;
        SkipSpace(json, i);
        if (i >= json.size() || json[i] != ':') return false;
        ++i;
        SkipSpace(json, i);
        if (text == key) return true;
        if (i < json.size() && json[i] == '"') {
            if (!ReadString(json, i, text)) return false;
        }
        i = json.find(',', i);
        if (i == std::string::npos) return false;
        ++i;
    }
}

static bool ExtractString(const std::string& json, const std::string& key, std::string& out) {
    size_t i;
    return FindValue(json, key, i) && ReadString(json, i, out);
}

static bool ExtractBool(const std::string& json, const std::string& key, bool& out) {
    size_t i;
    if (!FindValue(json, key, i)) return false;
    if (json.compare(i, 4, "true") == 0) { out = true; return true; }
    if (json.compare(i, 5, "false") == 0) { out = false; return true; }
    return false;
}

static bool OverlappedWait(HANDLE pipe, OVERLAPPED& ov, DWORD timeoutMs, DWORD& transferred) {
    DWORD wr = WaitForSingleObject(ov.hEvent, timeoutMs);
    if (wr != WAIT_OBJECT_0) {
        CancelIoEx(pipe, &ov);
        // drain any pending completion so CloseHandle is safe
        GetOverlappedResult(pipe, &ov, &transferred, TRUE);
        return false;
    }
    return GetOverlappedResult(pipe, &ov, &transferred, FALSE) != 0;
}

bool PipeCall(const std::wstring& pipeName,
              const std::string& requestJson,
              std::string& response,
              DWORD timeoutMs) {
    // Total deadline for the whole transaction.
    const DWORD startTick = GetTickCount();
    auto remaining = [&]() -> DWORD {
        DWORD elapsed = GetTickCount() - startTick;
        return (elapsed >= timeoutMs) ? 0 : (timeoutMs - elapsed);
    };

    // Try to open the pipe within the total timeout.
    HANDLE h = INVALID_HANDLE_VALUE;
    while (true) {
        h = CreateFileW(pipeName.c_str(),
                        GENERIC_READ | GENERIC_WRITE,
                        0, nullptr, OPEN_EXISTING, FILE_FLAG_OVERLAPPED, nullptr);
        if (h != INVALID_HANDLE_VALUE) break;
        DWORD err = GetLastError();
        if (remaining() == 0) return false;
        if (err == ERROR_PIPE_BUSY) {
            WaitNamedPipeW(pipeName.c_str(), (remaining() < 500) ? remaining() : 500);
        } else if (err == ERROR_FILE_NOT_FOUND) {
            // Service not running; short sleep and retry within budget.
            Sleep(200);
        } else {
            return false;
        }
    }

    DWORD mode = PIPE_READMODE_MESSAGE;
    SetNamedPipeHandleState(h, &mode, nullptr, nullptr);

    HANDLE ev = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    if (!ev) { CloseHandle(h); return false; }

    bool success = false;
    OVERLAPPED ov{};
    ov.hEvent = ev;
    DWORD transferred = 0;
    std::vector<char> buf(65536);

    do {
        BOOL w = WriteFile(h, requestJson.data(), (DWORD)requestJson.size(), nullptr, &ov);
        if (!w && GetLastError() != ERROR_IO_PENDING) break;
        if (!OverlappedWait(h, ov, remaining(), transferred)) break;
        if (transferred != requestJson.size()) break;

        ResetEvent(ev);
        BOOL r = ReadFile(h, buf.data(), (DWORD)buf.size(), nullptr, &ov);
        DWORD rerr = r ? 0 : GetLastError();
        if (!r && rerr != ERROR_IO_PENDING && rerr != ERROR_MORE_DATA) break;
        if (!OverlappedWait(h, ov, remaining(), transferred)) break;
        if (transferred == 0) break;

        response.assign(buf.data(), transferred);
        success = true;
    } while (false);

    CloseHandle(ev);
    CloseHandle(h);
    return success;
}

static const wchar_t kPipe[] = L"\\\\.\\pipe\\FaceUnlock";

static DWORD WINAPI PrepareThread(LPVOID module) {
    try {
        // Short budget: if the service is busy, an unlock is already running
        // and a late prepare would only switch the camera back on.
        std::string resp;
        PipeCall(kPipe, "{\"cmd\":\"prepare\"}", resp, 500);
    } catch (...) {
    }
    FreeLibraryAndExitThread((HMODULE)module, 0);
}

void RequestPrepare() {
    // The thread holds its own module reference, so LogonUI cannot unload the
    // DLL while it runs.
    HMODULE self = nullptr;
    if (!GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS,
                            (LPCWSTR)&PrepareThread, &self)) return;
    HANDLE t = CreateThread(nullptr, 0, PrepareThread, self, 0, nullptr);
    if (t) CloseHandle(t);
    else FreeLibrary(self);
}

bool RequestUnlock(std::wstring& username,
                   std::wstring& password,
                   std::wstring& domain,
                   std::string& errorOut) {
    std::string resp;
    // 12s total: if the service is dead or the user is not visible, fail fast
    // so the user can switch to the password tile without feeling stuck.
    if (!PipeCall(kPipe, "{\"cmd\":\"unlock\"}", resp, 12000)) {
        errorOut = "pipe-unavailable";
        return false;
    }
    return ParseUnlockReply(resp, username, password, domain, errorOut);
}

bool ParseUnlockReply(const std::string& resp,
                      std::wstring& username,
                      std::wstring& password,
                      std::wstring& domain,
                      std::string& errorOut) {
    bool ok = false;
    ExtractBool(resp, "ok", ok);
    if (!ok) {
        std::string reason;
        ExtractString(resp, "reason", reason);
        errorOut = reason.empty() ? "no-match" : reason;
        return false;
    }

    std::string u, p, d;
    if (!ExtractString(resp, "username", u) ||
        !ExtractString(resp, "password", p)) {
        errorOut = "malformed-response";
        return false;
    }
    ExtractString(resp, "domain", d);

    username = Utf8ToWide(u);
    password = Utf8ToWide(p);
    domain = Utf8ToWide(d.empty() ? "." : d);
    return true;
}

}  // namespace FaceUnlock
