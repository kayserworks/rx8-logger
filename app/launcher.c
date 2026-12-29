#define UNICODE
#define _UNICODE
#include <windows.h>
#include <shellapi.h>
#include <wchar.h>

/* Paths are always relative to this launcher, never to the shell's cwd. */
static wchar_t folder[32768], python[32768], line[32768];
int WINAPI WinMain(HINSTANCE h, HINSTANCE prev, LPSTR tail, int show) {
    DWORD n = GetModuleFileNameW(NULL, folder, 32768);
    if (!n || n >= 32768) return 1;
    wchar_t *sep = wcsrchr(folder, L'\\');
    if (!sep) return 1;
    *sep = 0;
    int count = 0;
    LPWSTR *args = CommandLineToArgvW(GetCommandLineW(), &count);
    if (!args) return 1;
    if (count > 2 || (count == 2 && wcschr(args[1], L'"'))) {
        MessageBoxW(NULL,L"Drop one raw CSV file at a time.",L"RX-8 Logger",MB_ICONINFORMATION);
        LocalFree(args);
        return 1;
    }
    if (swprintf(python,32768,L"%ls\\runtime\\pythonw.exe",folder) < 0) return 1;
    int len = swprintf(line,32768,L"\"%ls\" -I -B \"%ls\\app\\boot.py\"%ls%ls%ls",
                       python,folder, count==2 ? L" --replay \"" : L"",
                       count==2 ? args[1] : L"", count==2 ? L"\"" : L"");
    LocalFree(args);
    STARTUPINFOW si = {0};
    PROCESS_INFORMATION pi = {0};
    si.cb = sizeof(si);
    if (len < 0 || !CreateProcessW(python, line, NULL, NULL, FALSE, 0, NULL, NULL, &si, &pi)) {
        MessageBoxW(NULL,L"Extract the entire ZIP first. Keep runtime and app beside RX8_Logger.exe.",
                    L"RX-8 Logger",MB_ICONERROR);
        return 1;
    }
    CloseHandle(pi.hThread);
    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD code = 1;
    GetExitCodeProcess(pi.hProcess, &code);
    CloseHandle(pi.hProcess);
    if (code && code != 2) MessageBoxW(NULL,L"Startup error. Run SelfTest.cmd to check the portable runtime.",
                                       L"RX-8 Logger",MB_ICONERROR);
    return (int)code;
}
