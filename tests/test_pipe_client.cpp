// Reads one reply per line on stdin and prints ok|username|password|domain,
// each as UTF-16 hex. Driven by tests/test_pipe_client.py.
#include "../credential_provider/PipeClient.h"
#include <cstdio>
#include <iostream>

static void Hex(const std::wstring& s) {
    printf("|");
    for (wchar_t c : s) printf("%04x", (unsigned)c);
}

int main() {
    std::string line;
    while (std::getline(std::cin, line)) {
        std::wstring u, p, d;
        std::string err;
        printf("%d", FaceUnlock::ParseUnlockReply(line, u, p, d, err) ? 1 : 0);
        Hex(u); Hex(p); Hex(d);
        printf("\n");
    }
}
