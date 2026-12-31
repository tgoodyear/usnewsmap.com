// Native boundary for the pinned b12084 ggml ABI and the OpenCL ICD API.
// No GPU inference or ordinal fallback: emit one PCI-verified Vulkan device or fail.
#include <algorithm>
#include <array>
#include <cctype>
#include <cstdint>
#include <cstring>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <stdexcept>
#include <string>
#include <vector>
#ifdef _WIN32
#define NOMINMAX
#include <windows.h>
#include <winternl.h>
#include <d3dkmthk.h>
#define CL_CALL __stdcall
#else
#include <dlfcn.h>
#define CL_CALL
#endif

struct Library {
#ifdef _WIN32
    HMODULE handle;
    explicit Library(const std::string &path): handle(LoadLibraryA(path.c_str())) {
#else
    void *handle;
    explicit Library(const std::string &path): handle(dlopen(path.c_str(), RTLD_NOW | RTLD_GLOBAL)) {
#endif
        if (!handle) {
#ifdef _WIN32
            throw std::runtime_error("identity library unavailable: " + path + " (Windows error " + std::to_string(GetLastError()) + ")");
#else
            throw std::runtime_error("identity library unavailable: " + path + ": " + dlerror());
#endif
        }
    }
    template<class T> T symbol(const char *name) {
#ifdef _WIN32
        auto value = GetProcAddress(handle, name);
#else
        auto value = dlsym(handle, name);
#endif
        if (!value) throw std::runtime_error(std::string("identity API unavailable: ") + name);
        static_assert(sizeof(T) == sizeof(value));
        T function;
        std::memcpy(&function, &value, sizeof(function));
        return function;
    }
};

struct Pci {
    uint32_t domain, bus, device, function;
    bool domain_known;
};
static bool matches(const Pci &a, const Pci &b) {
    // A Windows adapter address cannot establish an OpenCL-reported PCI domain.
    return (!a.domain_known || (b.domain_known && a.domain == b.domain))
        && a.bus == b.bus && a.device == b.device && a.function == b.function;
}
static Pci parse_pci(const char *text) {
    Pci value{};
    int end = 0;
    if (!text || std::sscanf(text, "%x:%x:%x.%x%n", &value.domain, &value.bus,
                            &value.device, &value.function, &end) != 4 || text[end]
            || value.bus > 255 || value.device > 31 || value.function > 7) {
        throw std::runtime_error("missing or invalid Vulkan PCI identity");
    }
    value.domain_known = true;
    return value;
}

// Layout of ggml_backend_dev_props/caps in the unchanged b12084 ggml-backend.h
// (b12084 added caps.mmap_support after events).
struct Props {
    const char *name, *description;
    size_t memory_free, memory_total;
    int type;
    const char *device_id;
    struct { bool async, host_buffer, buffer_from_host_ptr, events, mmap_support; } caps;
};
struct Adapter { std::string name; Pci pci; std::string description = {}; };

using Luid = std::array<unsigned char, 8>;
static Luid parse_luid(const std::string &text) {
    if (text.size() != 21 || text.rfind("luid:", 0) != 0)
        throw std::runtime_error("invalid Vulkan LUID");
    Luid luid{};
    const std::string hex = "0123456789abcdef";
    for (size_t i = 0; i < luid.size(); ++i) {
        auto hi = hex.find(text[5 + i * 2]), lo = hex.find(text[6 + i * 2]);
        if (hi == std::string::npos || lo == std::string::npos)
            throw std::runtime_error("invalid Vulkan LUID");
        luid[i] = static_cast<unsigned char>(hi * 16 + lo);
    }
    if (std::all_of(luid.begin(), luid.end(), [](unsigned char b) { return b == 0; }))
        throw std::runtime_error("zero Vulkan LUID");
    return luid;
}

#ifdef _WIN32
template<class Open, class Query, class Close>
static Pci query_windows_luid(const Luid &luid, Open open, Query query, Close close) {
    D3DKMT_OPENADAPTERFROMLUID adapter{};
    static_assert(sizeof(adapter.AdapterLuid) == sizeof(luid));
    std::memcpy(&adapter.AdapterLuid, luid.data(), luid.size());
    if (open(&adapter) < 0) throw std::runtime_error("Vulkan LUID adapter unavailable");
    D3DKMT_ADAPTERADDRESS address{};
    D3DKMT_QUERYADAPTERINFO request{};
    request.hAdapter = adapter.hAdapter;
    request.Type = KMTQAITYPE_ADAPTERADDRESS;
    request.pPrivateDriverData = &address;
    request.PrivateDriverDataSize = sizeof(address);
    auto status = query(&request);
    D3DKMT_CLOSEADAPTER closing{adapter.hAdapter};
    auto closed = close(&closing);
    if (status < 0 || closed < 0) throw std::runtime_error("Vulkan LUID PCI address unavailable");
    if (address.BusNumber > 255 || address.DeviceNumber > 31 || address.FunctionNumber > 7)
        throw std::runtime_error("invalid Windows PCI address");
    // D3DKMT_ADAPTERADDRESS has no PCI domain; do not invent domain zero.
    return {0, address.BusNumber, address.DeviceNumber, address.FunctionNumber, false};
}
#endif

static Pci windows_luid_pci(const Luid &luid) {
#ifdef _WIN32
    Library gdi("gdi32.dll");
    auto open = gdi.symbol<NTSTATUS(APIENTRY *)(D3DKMT_OPENADAPTERFROMLUID *)>("D3DKMTOpenAdapterFromLuid");
    auto query = gdi.symbol<NTSTATUS(APIENTRY *)(const D3DKMT_QUERYADAPTERINFO *)>("D3DKMTQueryAdapterInfo");
    auto close = gdi.symbol<NTSTATUS(APIENTRY *)(const D3DKMT_CLOSEADAPTER *)>("D3DKMTCloseAdapter");
    return query_windows_luid(luid, open, query, close);
#else
    (void)luid;
    throw std::runtime_error("Windows Vulkan LUID is unsupported on this platform");
#endif
}

using LuidResolver = Pci (*)(const Luid &);
static Pci vulkan_identity(const char *text, LuidResolver resolve = windows_luid_pci) {
    if (text && std::string(text).rfind("luid:", 0) == 0) return resolve(parse_luid(text));
    return parse_pci(text);
}

// PCI identity as dddd:bb:dd.f, with ????: when OpenCL's AMD topology gives no domain.
static std::string format_pci(const Pci &p) {
    char text[32];
    if (p.domain_known) std::snprintf(text, sizeof text, "%04x:%02x:%02x.%x", p.domain, p.bus, p.device, p.function);
    else std::snprintf(text, sizeof text, "????:%02x:%02x.%x", p.bus, p.device, p.function);
    return text;
}

// What was compared, so a refusal on a volunteer's machine can be diagnosed from its report.
static std::string describe(const std::vector<Pci> &assigned, const std::vector<Adapter> &devices) {
    std::string text = "OpenCL [";
    for (size_t i = 0; i < assigned.size(); ++i) text += (i ? ", " : "") + format_pci(assigned[i]);
    text += "], Vulkan [";
    for (size_t i = 0; i < devices.size(); ++i) text += (i ? ", " : "") + devices[i].name + "=" + format_pci(devices[i].pci);
    return text + "]";
}

static std::string unique_match(const std::vector<Pci> &assigned, const std::vector<Adapter> &devices) {
    if (assigned.empty()) throw std::runtime_error("no assigned OpenCL device; " + describe(assigned, devices));
    std::string selected;
    for (const auto &identity : assigned) {
        std::vector<std::string> found;
        for (const auto &device : devices) if (matches(identity, device.pci)) found.push_back(device.name);
        if (found.size() != 1 || (!selected.empty() && selected != found[0])) {
            throw std::runtime_error("missing or ambiguous assigned Vulkan device; " + describe(assigned, devices));
        }
        selected = found[0];
    }
    return selected;
}

// The device's description if no other device listed here has it, else empty. The app looks for it
// in llama-server's listing, because Windows can number a laptop's GPUs differently per program.
static std::string unique_description(const std::string &name, const std::vector<Adapter> &devices) {
    std::string selected;
    for (const auto &device : devices) if (device.name == name) selected = device.description;
    auto same = std::count_if(devices.begin(), devices.end(),
                              [&](const Adapter &device) { return device.description == selected; });
    if (same != 1 || selected.find_first_of("\r\n") != std::string::npos) return {};
    return selected;
}

// Throws "assigned AMD GPU not listed by OpenCL" if every platform answered and none has an AMD GPU
// at `index`. The app looks for those words (gpu.rs): the GPU was there when the BOINC client started
// and is now gone. A failed query says nothing about that, so it gets a different message.
static std::vector<Pci> opencl_assignment(uint32_t index) {
#ifdef _WIN32
    Library cl("OpenCL.dll");
#else
    Library cl("libOpenCL.so.1");
#endif
    auto platforms = cl.symbol<int(CL_CALL *)(uint32_t, void **, uint32_t *)>("clGetPlatformIDs");
    auto devices = cl.symbol<int(CL_CALL *)(void *, uint64_t, uint32_t, void **, uint32_t *)>("clGetDeviceIDs");
    auto info = cl.symbol<int(CL_CALL *)(void *, uint32_t, size_t, void *, size_t *)>("clGetDeviceInfo");
    void *ids[64]{};
    uint32_t count = 0;
    if (platforms(64, ids, &count) || count > 64) throw std::runtime_error("OpenCL platforms unavailable");
    std::vector<Pci> assigned;
    std::string counts;
    bool failed = false;
    for (uint32_t p = 0; p < count; ++p) {
        void *gpus[256]{};
        uint32_t n = 0;
        const int status = devices(ids[p], 4, 256, gpus, &n);
        if (status == -1) n = 0;  // CL_DEVICE_NOT_FOUND: the platform has no GPU
        counts += p ? ", " : "";
        if ((status && status != -1) || n > 256) {
            counts += "error " + std::to_string(status);
            failed = true;
            continue;
        }
        counts += std::to_string(n);
        if (index >= n) continue;
        uint32_t vendor = 0;
        if (const int error = info(gpus[index], 0x1001, sizeof(vendor), &vendor, nullptr)) {
            counts += " (vendor error " + std::to_string(error) + ")";
            failed = true;
            continue;
        }
        if (vendor != 0x1002) continue;
        // gpu_opencl_dev_index indexes all GPU devices on each platform, as in BOINC's
        // boinc_get_opencl_ids_aux. gpu_device_num is not an OpenCL/Vulkan index.
        Pci pci{};
        uint32_t khr[4]{};
        if (!info(gpus[index], 0x410F, sizeof(khr), khr, nullptr)) {
            pci = {khr[0], khr[1], khr[2], khr[3], true};
        } else {
            // CL_DEVICE_TOPOLOGY_AMD has no PCI domain. Matching must remain unique
            // across every Vulkan domain; otherwise refuse rather than guess domain 0.
            struct { uint32_t type; unsigned char data[20]; } topology{};
            if (info(gpus[index], 0x4037, sizeof(topology), &topology, nullptr) || topology.type != 1) {
                throw std::runtime_error("assigned AMD OpenCL device has no PCI topology");
            }
            pci = {0, topology.data[17], topology.data[18], topology.data[19], false};
        }
        if (pci.bus > 255 || pci.device > 31 || pci.function > 7) throw std::runtime_error("invalid OpenCL PCI topology");
        assigned.push_back(pci);
    }
    if (assigned.empty()) {
        throw std::runtime_error((failed ? "OpenCL GPU query failed; index "
                                         : "assigned AMD GPU not listed by OpenCL; index ") + std::to_string(index)
                                 + ", GPUs on each platform [" + counts + "]");
    }
    return assigned;
}

static std::vector<Adapter> vulkan_devices(const std::filesystem::path &dir) {
#ifdef _WIN32
    Library base((dir / "ggml-base.dll").string());
    Library registry((dir / "ggml.dll").string());
    auto backend = (dir / "ggml-vulkan.dll").string();
#else
    Library base((dir / "libggml-base.so").string());
    Library registry((dir / "libggml.so").string());
    auto backend = (dir / "libggml-vulkan.so").string();
#endif
    auto load = registry.symbol<void *(*)(const char *)>("ggml_backend_load");
    auto count = base.symbol<size_t(*)(void *)>("ggml_backend_reg_dev_count");
    auto device = base.symbol<void *(*)(void *, size_t)>("ggml_backend_reg_dev_get");
    auto props = base.symbol<void(*)(void *, Props *)>("ggml_backend_dev_get_props");
    void *reg = load(backend.c_str());
    if (!reg) throw std::runtime_error("pinned Vulkan backend unavailable");
    size_t n = count(reg);
    if (n > 256) throw std::runtime_error("too many Vulkan devices");
    std::vector<Adapter> result;
    for (size_t i = 0; i < n; ++i) {
        Props value{};
        props(device(reg, i), &value);
        if (!value.name || !value.description) continue;
        std::string name(value.name), description(value.description);
        std::transform(description.begin(), description.end(), description.begin(),
                       [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
        if (description.find("llvmpipe") != std::string::npos || description.find("lavapipe") != std::string::npos
                || description.find("swiftshader") != std::string::npos) continue;
        if (name.rfind("Vulkan", 0) != 0) continue;
        if (!value.device_id)
            throw std::runtime_error("Vulkan adapter " + name + " has no physical identity; corrected signed runtime required");
        result.push_back({name, vulkan_identity(value.device_id), value.description});
    }
    return result;
}

int main(int argc, char **argv) {
    try {
        if (argc == 2 && std::string(argv[1]) == "--self-test") {
            auto a = parse_pci("0000:03:00.0"), b = parse_pci("0000:04:00.0");
            if (unique_match({a}, {{"Vulkan5", b}, {"Vulkan2", a}}) != "Vulkan2") return 1;
            if (unique_description("Vulkan1", {{"Vulkan0", b, "NVIDIA"}, {"Vulkan1", a, "AMD"}}) != "AMD") return 1;
            if (!unique_description("Vulkan1", {{"Vulkan0", b, "AMD"}, {"Vulkan1", a, "AMD"}}).empty()) return 1;
            for (const auto &devices : std::vector<std::vector<Adapter>>{
                    {{"Vulkan0", b}}, {{"Vulkan0", a}, {"Vulkan1", a}}, {}}) {
                bool refused = false;
                try { unique_match({a}, devices); } catch (const std::exception &) { refused = true; }
                if (!refused) return 1;
            }
            for (const auto &identities : std::vector<std::vector<Pci>>{{}, {a, b}}) {
                bool refused = false;
                try { unique_match(identities, {{"Vulkan0", a}, {"Vulkan1", b}}); }
                catch (const std::exception &) { refused = true; }
                if (!refused) return 1;
            }
            bool refused = false;
            a.domain_known = false;
            auto other_domain = parse_pci("0001:03:00.0");
            try { unique_match({a}, {{"Vulkan0", a}, {"Vulkan1", other_domain}}); }
            catch (const std::exception &) { refused = true; }
            if (!refused) return 1;
            auto windows = vulkan_identity("luid:0102030405060708", [](const Luid &luid) -> Pci {
                if (luid != Luid{1, 2, 3, 4, 5, 6, 7, 8}) throw std::runtime_error("wrong LUID byte order");
                return {0, 3, 0, 0, false};
            });
            if (unique_match({a}, {{"Vulkan7", windows}}) != "Vulkan7") return 1;
            if (matches(parse_pci("0001:03:00.0"), windows)) return 1;
#ifdef _WIN32
            for (int mode = 0; mode < 4; ++mode) {
                int closed = 0;
                bool failed = false;
                try {
                    auto pci = query_windows_luid(parse_luid("luid:0102030405060708"),
                        [mode](D3DKMT_OPENADAPTERFROMLUID *adapter) -> NTSTATUS {
                            if (adapter->AdapterLuid.LowPart != 0x04030201 ||
                                    adapter->AdapterLuid.HighPart != 0x08070605)
                                throw std::runtime_error("incorrect Windows LUID byte order");
                            adapter->hAdapter = 42;
                            return mode == 1 ? -1 : 0;
                        },
                        [mode](const D3DKMT_QUERYADAPTERINFO *request) -> NTSTATUS {
                            auto *address = static_cast<D3DKMT_ADAPTERADDRESS *>(request->pPrivateDriverData);
                            address->BusNumber = mode == 3 ? 256 : 3;
                            return request->hAdapter == 42 && mode != 2 ? 0 : -1;
                        },
                        [&closed](const D3DKMT_CLOSEADAPTER *adapter) -> NTSTATUS {
                            if (adapter->hAdapter == 42) ++closed;
                            return 0;
                        });
                    if (pci.domain_known || pci.bus != 3) return 1;
                } catch (const std::exception &) { failed = true; }
                if (failed != (mode != 0) || closed != (mode == 1 ? 0 : 1)) return 1;
            }
#endif
            for (const auto &text : {"luid:", "luid:0000000000000000", "luid:010203040506070x",
                                     "luid:010203040506070809"}) {
                bool invalid = false;
                try { parse_luid(text); } catch (const std::exception &) { invalid = true; }
                if (!invalid) return 1;
            }
            return 0;
        }
        if (argc != 3) throw std::runtime_error("expected bundle directory and OpenCL device index");
        std::string raw(argv[2]);
        if (raw.empty() || raw.find_first_not_of("0123456789") != std::string::npos) throw std::runtime_error("invalid OpenCL index");
        auto index = std::stoul(raw);
        if (index > 255) throw std::runtime_error("invalid OpenCL index");
        auto assigned = opencl_assignment(static_cast<uint32_t>(index));
        auto devices = vulkan_devices(std::filesystem::absolute(argv[1]));
        auto selected = unique_match(assigned, devices);
        std::printf("%s\n%s\n", selected.c_str(), unique_description(selected, devices).c_str());
        return 0;
    } catch (const std::exception &error) {
        std::fprintf(stderr, "AMD identity refusal: %s\n", error.what());
        return 1;
    }
}
