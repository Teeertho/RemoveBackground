#define UNICODE
#define _UNICODE
#define WIN32_LEAN_AND_MEAN

#include <windows.h>
#include <objbase.h>
#include <shobjidl.h>
#include <shlwapi.h>
#include <atomic>
#include <cwctype>
#include <new>
#include <string>
#include <vector>

namespace {

std::atomic<long> g_cRef{0};
HMODULE g_hInst = nullptr;

// {8D6F7201-4A1E-4D1A-9F3E-1B8E2C4D0001}
constexpr GUID CLSID_RemoveBackgroundCmd = {
    0x8d6f7201, 0x4a1e, 0x4d1a, {0x9f, 0x3e, 0x1b, 0x8e, 0x2c, 0x4d, 0x00, 0x01}};

// {8D6F7202-4A1E-4D1A-9F3E-1B8E2C4D0002}
constexpr GUID CLSID_ConvertImageCmd = {
    0x8d6f7202, 0x4a1e, 0x4d1a, {0x9f, 0x3e, 0x1b, 0x8e, 0x2c, 0x4d, 0x00, 0x02}};

// Subcommand canonical GUIDs
constexpr GUID CLSID_ConvertPngCmd = {
    0x8d6f7203, 0x4a1e, 0x4d1a, {0x9f, 0x3e, 0x1b, 0x8e, 0x2c, 0x4d, 0x00, 0x03}};
constexpr GUID CLSID_ConvertJpgCmd = {
    0x8d6f7204, 0x4a1e, 0x4d1a, {0x9f, 0x3e, 0x1b, 0x8e, 0x2c, 0x4d, 0x00, 0x04}};
constexpr GUID CLSID_ConvertWebpCmd = {
    0x8d6f7205, 0x4a1e, 0x4d1a, {0x9f, 0x3e, 0x1b, 0x8e, 0x2c, 0x4d, 0x00, 0x05}};

enum class CommandAction {
    RemoveBackground,
    ConvertMenu,
    ConvertPng,
    ConvertJpg,
    ConvertWebp,
};

std::wstring GetAppDir() {
    wchar_t buf[MAX_PATH] = {};
    DWORD len = GetModuleFileNameW(g_hInst, buf, MAX_PATH);
    if (len == 0 || len >= MAX_PATH) {
        return L"";
    }
    std::wstring path(buf, len);
    size_t pos = path.find_last_of(L"\\/");
    return (pos == std::wstring::npos) ? path : path.substr(0, pos);
}

bool IsSupportedExt(const std::wstring& path) {
    size_t dot = path.find_last_of(L'.');
    size_t slash = path.find_last_of(L"\\/");
    if (dot == std::wstring::npos || (slash != std::wstring::npos && dot < slash)) {
        return false;
    }
    std::wstring ext = path.substr(dot);
    for (wchar_t& ch : ext) {
        ch = static_cast<wchar_t>(std::towlower(ch));
    }
    static const wchar_t* const kExts[] = {
        L".png",  L".jpg",  L".jpeg", L".jfif", L".webp", L".avif", L".heic", L".heif",
        L".jxl",  L".bmp",  L".gif",  L".tiff", L".tif",  L".ico",  L".tga",
    };
    for (const wchar_t* allowed : kExts) {
        if (ext == allowed) {
            return true;
        }
    }
    return false;
}

bool CollectSupportedPaths(IShellItemArray* psiItemArray, std::vector<std::wstring>* outPaths) {
    if (!psiItemArray) {
        return false;
    }
    DWORD count = 0;
    if (FAILED(psiItemArray->GetCount(&count)) || count == 0) {
        return false;
    }
    for (DWORD i = 0; i < count; ++i) {
        IShellItem* item = nullptr;
        if (FAILED(psiItemArray->GetItemAt(i, &item)) || !item) {
            return false;
        }
        PWSTR pszPath = nullptr;
        HRESULT hr = item->GetDisplayName(SIGDN_FILESYSPATH, &pszPath);
        item->Release();
        if (FAILED(hr) || !pszPath) {
            return false;
        }
        std::wstring p(pszPath);
        CoTaskMemFree(pszPath);
        if (!IsSupportedExt(p)) {
            return false;
        }
        if (outPaths) {
            outPaths->push_back(std::move(p));
        }
    }
    return true;
}

std::wstring QuoteArg(const std::wstring& s) {
    std::wstring out = L"\"";
    for (wchar_t c : s) {
        if (c == L'"') {
            out += L"\\\"";
        } else {
            out.push_back(c);
        }
    }
    out.push_back(L'"');
    return out;
}

HRESULT LaunchWorker(const std::vector<std::wstring>& paths, const wchar_t* convertFmt) {
    if (paths.empty()) {
        return E_INVALIDARG;
    }
    std::wstring appDir = GetAppDir();
    if (appDir.empty()) {
        return E_FAIL;
    }
    std::wstring pythonw = appDir + L"\\venv\\Scripts\\pythonw.exe";
    std::wstring script = appDir + L"\\rembg_context.pyw";

    std::wstring prefix = QuoteArg(pythonw) + L" " + QuoteArg(script);
    if (convertFmt) {
        prefix += L" --convert ";
        prefix += convertFmt;
    }

    size_t idx = 0;
    while (idx < paths.size()) {
        std::wstring cmd = prefix;
        while (idx < paths.size()) {
            std::wstring nextArg = L" " + QuoteArg(paths[idx]);
            if (cmd.size() + nextArg.size() > 30000 && cmd.size() > prefix.size()) {
                break;
            }
            cmd += nextArg;
            ++idx;
        }
        std::vector<wchar_t> mutableCmd(cmd.begin(), cmd.end());
        mutableCmd.push_back(L'\0');

        STARTUPINFOW si{};
        si.cb = sizeof(si);
        PROCESS_INFORMATION pi{};
        BOOL ok = CreateProcessW(
            pythonw.c_str(),
            mutableCmd.data(),
            nullptr,
            nullptr,
            FALSE,
            CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
            nullptr,
            appDir.c_str(),
            &si,
            &pi);
        if (!ok) {
            return HRESULT_FROM_WIN32(GetLastError());
        }
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
    }
    return S_OK;
}

class ExplorerCommand;

class EnumExplorerCommand final : public IEnumExplorerCommand {
public:
    explicit EnumExplorerCommand(std::vector<IExplorerCommand*> items, size_t index = 0)
        : m_cRef(1), m_items(std::move(items)), m_index(index) {
        g_cRef.fetch_add(1, std::memory_order_relaxed);
        for (IExplorerCommand* cmd : m_items) {
            if (cmd) {
                cmd->AddRef();
            }
        }
    }

    ~EnumExplorerCommand() {
        for (IExplorerCommand* cmd : m_items) {
            if (cmd) {
                cmd->Release();
            }
        }
        g_cRef.fetch_sub(1, std::memory_order_relaxed);
    }

    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) {
            return E_POINTER;
        }
        if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IEnumExplorerCommand)) {
            *ppv = static_cast<IEnumExplorerCommand*>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }

    ULONG STDMETHODCALLTYPE AddRef() override {
        return static_cast<ULONG>(m_cRef.fetch_add(1, std::memory_order_relaxed) + 1);
    }

    ULONG STDMETHODCALLTYPE Release() override {
        long res = m_cRef.fetch_sub(1, std::memory_order_acq_rel) - 1;
        if (res == 0) {
            delete this;
        }
        return static_cast<ULONG>(res);
    }

    HRESULT STDMETHODCALLTYPE Next(ULONG celt, IExplorerCommand** pUICommand, ULONG* pceltFetched) override {
        if (!pUICommand) {
            return E_POINTER;
        }
        ULONG fetched = 0;
        while (fetched < celt && m_index < m_items.size()) {
            IExplorerCommand* cmd = m_items[m_index++];
            cmd->AddRef();
            pUICommand[fetched++] = cmd;
        }
        if (pceltFetched) {
            *pceltFetched = fetched;
        }
        return (fetched == celt) ? S_OK : S_FALSE;
    }

    HRESULT STDMETHODCALLTYPE Skip(ULONG celt) override {
        size_t remain = m_items.size() - m_index;
        if (celt > remain) {
            m_index = m_items.size();
            return S_FALSE;
        }
        m_index += celt;
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE Reset() override {
        m_index = 0;
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE Clone(IEnumExplorerCommand** ppenum) override {
        if (!ppenum) {
            return E_POINTER;
        }
        auto* copy = new (std::nothrow) EnumExplorerCommand(m_items, m_index);
        if (!copy) {
            *ppenum = nullptr;
            return E_OUTOFMEMORY;
        }
        *ppenum = copy;
        return S_OK;
    }

private:
    std::atomic<long> m_cRef;
    std::vector<IExplorerCommand*> m_items;
    size_t m_index;
};

class ExplorerCommand final : public IExplorerCommand {
public:
    explicit ExplorerCommand(CommandAction action) : m_cRef(1), m_action(action) {
        g_cRef.fetch_add(1, std::memory_order_relaxed);
    }

    ~ExplorerCommand() { g_cRef.fetch_sub(1, std::memory_order_relaxed); }

    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) {
            return E_POINTER;
        }
        if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IExplorerCommand)) {
            *ppv = static_cast<IExplorerCommand*>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }

    ULONG STDMETHODCALLTYPE AddRef() override {
        return static_cast<ULONG>(m_cRef.fetch_add(1, std::memory_order_relaxed) + 1);
    }

    ULONG STDMETHODCALLTYPE Release() override {
        long res = m_cRef.fetch_sub(1, std::memory_order_acq_rel) - 1;
        if (res == 0) {
            delete this;
        }
        return static_cast<ULONG>(res);
    }

    HRESULT STDMETHODCALLTYPE GetTitle(IShellItemArray*, LPWSTR* ppszName) override {
        if (!ppszName) {
            return E_POINTER;
        }
        const wchar_t* title = L"Remove Background";
        switch (m_action) {
            case CommandAction::RemoveBackground: title = L"Remove Background"; break;
            case CommandAction::ConvertMenu:      title = L"Convert Image"; break;
            case CommandAction::ConvertPng:       title = L"Convert to PNG"; break;
            case CommandAction::ConvertJpg:       title = L"Convert to JPG"; break;
            case CommandAction::ConvertWebp:      title = L"Convert to WebP"; break;
        }
        return SHStrDupW(title, ppszName);
    }

    HRESULT STDMETHODCALLTYPE GetIcon(IShellItemArray*, LPWSTR* ppszIcon) override {
        if (!ppszIcon) {
            return E_POINTER;
        }
        if (m_action != CommandAction::RemoveBackground && m_action != CommandAction::ConvertMenu) {
            *ppszIcon = nullptr;
            return E_NOTIMPL;
        }
        std::wstring appDir = GetAppDir();
        if (appDir.empty()) {
            *ppszIcon = nullptr;
            return E_FAIL;
        }
        std::wstring iconPath = appDir + L"\\app.ico,0";
        return SHStrDupW(iconPath.c_str(), ppszIcon);
    }

    HRESULT STDMETHODCALLTYPE GetToolTip(IShellItemArray*, LPWSTR* ppszInfotip) override {
        if (ppszInfotip) {
            *ppszInfotip = nullptr;
        }
        return E_NOTIMPL;
    }

    HRESULT STDMETHODCALLTYPE GetCanonicalName(GUID* pguidCommandName) override {
        if (!pguidCommandName) {
            return E_POINTER;
        }
        switch (m_action) {
            case CommandAction::RemoveBackground: *pguidCommandName = CLSID_RemoveBackgroundCmd; break;
            case CommandAction::ConvertMenu:      *pguidCommandName = CLSID_ConvertImageCmd; break;
            case CommandAction::ConvertPng:       *pguidCommandName = CLSID_ConvertPngCmd; break;
            case CommandAction::ConvertJpg:       *pguidCommandName = CLSID_ConvertJpgCmd; break;
            case CommandAction::ConvertWebp:      *pguidCommandName = CLSID_ConvertWebpCmd; break;
        }
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE GetState(IShellItemArray* psiItemArray, BOOL, EXPCMDSTATE* pCmdState) override {
        if (!pCmdState) {
            return E_POINTER;
        }
        if (m_action == CommandAction::ConvertPng || m_action == CommandAction::ConvertJpg ||
            m_action == CommandAction::ConvertWebp) {
            *pCmdState = ECS_ENABLED;
            return S_OK;
        }
        if (!psiItemArray) {
            *pCmdState = ECS_ENABLED;
            return S_OK;
        }
        *pCmdState = CollectSupportedPaths(psiItemArray, nullptr) ? ECS_ENABLED : ECS_HIDDEN;
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE Invoke(IShellItemArray* psiItemArray, IBindCtx*) override {
        std::vector<std::wstring> paths;
        if (!CollectSupportedPaths(psiItemArray, &paths)) {
            return E_FAIL;
        }
        switch (m_action) {
            case CommandAction::RemoveBackground: return LaunchWorker(paths, nullptr);
            case CommandAction::ConvertPng:       return LaunchWorker(paths, L"png");
            case CommandAction::ConvertJpg:       return LaunchWorker(paths, L"jpg");
            case CommandAction::ConvertWebp:      return LaunchWorker(paths, L"webp");
            default:                              return E_NOTIMPL;
        }
    }

    HRESULT STDMETHODCALLTYPE GetFlags(EXPCMDFLAGS* pFlags) override {
        if (!pFlags) {
            return E_POINTER;
        }
        *pFlags = (m_action == CommandAction::ConvertMenu) ? ECF_HASSUBCOMMANDS : ECF_DEFAULT;
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE EnumSubCommands(IEnumExplorerCommand** ppEnum) override {
        if (!ppEnum) {
            return E_POINTER;
        }
        if (m_action != CommandAction::ConvertMenu) {
            *ppEnum = nullptr;
            return E_NOTIMPL;
        }
        auto* cPng = new (std::nothrow) ExplorerCommand(CommandAction::ConvertPng);
        auto* cJpg = new (std::nothrow) ExplorerCommand(CommandAction::ConvertJpg);
        auto* cWebp = new (std::nothrow) ExplorerCommand(CommandAction::ConvertWebp);
        if (!cPng || !cJpg || !cWebp) {
            if (cPng) cPng->Release();
            if (cJpg) cJpg->Release();
            if (cWebp) cWebp->Release();
            *ppEnum = nullptr;
            return E_OUTOFMEMORY;
        }
        std::vector<IExplorerCommand*> items{cPng, cJpg, cWebp};
        auto* en = new (std::nothrow) EnumExplorerCommand(items);
        cPng->Release();
        cJpg->Release();
        cWebp->Release();
        if (!en) {
            *ppEnum = nullptr;
            return E_OUTOFMEMORY;
        }
        *ppEnum = en;
        return S_OK;
    }

private:
    std::atomic<long> m_cRef;
    CommandAction m_action;
};

class ClassFactory final : public IClassFactory {
public:
    explicit ClassFactory(CommandAction action) : m_cRef(1), m_action(action) {
        g_cRef.fetch_add(1, std::memory_order_relaxed);
    }

    ~ClassFactory() { g_cRef.fetch_sub(1, std::memory_order_relaxed); }

    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) {
            return E_POINTER;
        }
        if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IClassFactory)) {
            *ppv = static_cast<IClassFactory*>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }

    ULONG STDMETHODCALLTYPE AddRef() override {
        return static_cast<ULONG>(m_cRef.fetch_add(1, std::memory_order_relaxed) + 1);
    }

    ULONG STDMETHODCALLTYPE Release() override {
        long res = m_cRef.fetch_sub(1, std::memory_order_acq_rel) - 1;
        if (res == 0) {
            delete this;
        }
        return static_cast<ULONG>(res);
    }

    HRESULT STDMETHODCALLTYPE CreateInstance(IUnknown* pUnkOuter, REFIID riid, void** ppv) override {
        if (!ppv) {
            return E_POINTER;
        }
        if (pUnkOuter) {
            *ppv = nullptr;
            return CLASS_E_NOAGGREGATION;
        }
        auto* cmd = new (std::nothrow) ExplorerCommand(m_action);
        if (!cmd) {
            *ppv = nullptr;
            return E_OUTOFMEMORY;
        }
        HRESULT hr = cmd->QueryInterface(riid, ppv);
        cmd->Release();
        return hr;
    }

    HRESULT STDMETHODCALLTYPE LockServer(BOOL fLock) override {
        if (fLock) {
            g_cRef.fetch_add(1, std::memory_order_relaxed);
        } else {
            g_cRef.fetch_sub(1, std::memory_order_relaxed);
        }
        return S_OK;
    }

private:
    std::atomic<long> m_cRef;
    CommandAction m_action;
};

}  // namespace

BOOL APIENTRY DllMain(HMODULE hModule, DWORD ul_reason_for_call, LPVOID) {
    if (ul_reason_for_call == DLL_PROCESS_ATTACH) {
        g_hInst = hModule;
        DisableThreadLibraryCalls(hModule);
    }
    return TRUE;
}

STDAPI DllCanUnloadNow() {
    return (g_cRef.load(std::memory_order_acquire) == 0) ? S_OK : S_FALSE;
}

STDAPI DllGetClassObject(REFCLSID rclsid, REFIID riid, void** ppv) {
    if (!ppv) {
        return E_POINTER;
    }
    CommandAction action;
    if (IsEqualGUID(rclsid, CLSID_RemoveBackgroundCmd)) {
        action = CommandAction::RemoveBackground;
    } else if (IsEqualGUID(rclsid, CLSID_ConvertImageCmd)) {
        action = CommandAction::ConvertMenu;
    } else {
        *ppv = nullptr;
        return CLASS_E_CLASSNOTAVAILABLE;
    }

    auto* factory = new (std::nothrow) ClassFactory(action);
    if (!factory) {
        *ppv = nullptr;
        return E_OUTOFMEMORY;
    }
    HRESULT hr = factory->QueryInterface(riid, ppv);
    factory->Release();
    return hr;
}
