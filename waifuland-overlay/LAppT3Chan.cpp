#include "LAppT3Chan.hpp"

#include "LAppJson.hpp"
#include "LAppPal.hpp"

#include <cerrno>
#include <cstring>
#include <fstream>
#include <sstream>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
#include <vector>

namespace {

struct CatalogEntry
{
    const char* provider;
    const char* model;
    const char* label;
};

const CatalogEntry kCatalog[] = {
    {"", "", "Project default"},
    {"grok", "grok-4.6", "Grok 4.6"},
    {"grok", "grok-4.5", "Grok 4.5"},
    {"cursor", "grok-4.6", "Cursor · Grok 4.6"},
    {"cursor", "grok-4.7", "Cursor · Grok 4.7"},
    {"cursor", "composer-2.5", "Composer 2.5"},
    {"cursor", "claude-opus-5-5", "Cursor · Opus 5.5"},
    {"antigravity", "gemini-4-neon", "Gemini 4 Neon"},
    {"antigravity", "gemini-4-carbon", "Gemini 4 Carbon"},
    {"antigravity", "claude-opus-5-5", "Antigravity · Opus 5.5"},
    {"codex", "gpt-6-luna", "GPT-6 Luna"},
    {"opencode", "opencode/big-pickle", "Big Pickle"},
};

std::string EnvOr(const char* key, const std::string& fallback)
{
    const char* v = getenv(key);
    if (v && v[0]) return std::string(v);
    return fallback;
}

std::string HomeDir()
{
    const char* home = getenv("HOME");
    return (home && home[0]) ? std::string(home) : std::string("/tmp");
}

std::string RuntimeDir()
{
    return EnvOr("XDG_RUNTIME_DIR", "/tmp");
}

std::string ConfigPath()
{
    const char* explicitCfg = getenv("T3_CHAN_CONFIG");
    if (explicitCfg && explicitCfg[0]) return std::string(explicitCfg);
    return EnvOr("XDG_CONFIG_HOME", HomeDir() + "/.config") + "/t3-chan/config";
}

std::string ThreadFilePath()
{
    return EnvOr("XDG_STATE_HOME", HomeDir() + "/.local/state") + "/t3-chan/current_thread";
}

std::string ModelKey(const std::string& provider, const std::string& model)
{
    if (provider.empty() && model.empty()) return "default";
    return provider + "/" + model;
}

std::string ProviderDisplayName(const std::string& provider)
{
    if (provider.empty()) return "Default";
    if (provider == "antigravity") return "Antigravity";
    if (provider == "claudeAgent") return "Claude";
    if (provider == "codex") return "Codex";
    if (provider == "cursor") return "Cursor";
    if (provider == "fx") return "FX";
    if (provider == "grok") return "Grok";
    if (provider == "kiro") return "Kiro";
    if (provider == "muse") return "Muse";
    if (provider == "opencode") return "OpenCode";
    if (provider == "pi") return "Pi";
    std::string out = provider;
    if (!out.empty()) out[0] = static_cast<char>(toupper(static_cast<unsigned char>(out[0])));
    return out;
}

bool UnixSendRecv(const std::string& sockPath, const std::string& payload, std::string* reply, int timeoutMs)
{
    struct stat st;
    if (stat(sockPath.c_str(), &st) != 0) return false;

    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return false;

    struct timeval tv;
    tv.tv_sec = timeoutMs / 1000;
    tv.tv_usec = (timeoutMs % 1000) * 1000;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    if (sockPath.size() >= sizeof(addr.sun_path))
    {
        close(fd);
        return false;
    }
    memcpy(addr.sun_path, sockPath.c_str(), sockPath.size() + 1);
    if (connect(fd, reinterpret_cast<struct sockaddr*>(&addr), sizeof(addr)) != 0)
    {
        close(fd);
        return false;
    }

    std::string msg = payload;
    if (msg.empty() || msg.back() != '\n') msg += '\n';
    const char* p = msg.data();
    size_t left = msg.size();
    while (left > 0)
    {
        ssize_t n = write(fd, p, left);
        if (n < 0)
        {
            if (errno == EINTR) continue;
            close(fd);
            return false;
        }
        p += n;
        left -= static_cast<size_t>(n);
    }

    if (!reply)
    {
        close(fd);
        return true;
    }

    reply->clear();
    char buf[1024];
    while (reply->size() < 65536)
    {
        ssize_t n = read(fd, buf, sizeof(buf));
        if (n < 0)
        {
            if (errno == EINTR) continue;
            break;
        }
        if (n == 0) break;
        reply->append(buf, static_cast<size_t>(n));
        if (!reply->empty() && reply->back() == '\n') break;
    }
    close(fd);
    return !reply->empty();
}

std::string ControlSock()
{
    const char* explicitSock = getenv("T3_CHAN_CONTROL_SOCK");
    if (explicitSock && explicitSock[0]) return std::string(explicitSock);
    return RuntimeDir() + "/t3-chan-control.sock";
}

std::string JsonFieldString(const JsonValue* obj, const char* key)
{
    if (!obj) return "";
    const JsonValue* v = obj->Find(key);
    if (!v || !v->IsString()) return "";
    return v->AsString();
}

bool JsonFieldBool(const JsonValue* obj, const char* key)
{
    if (!obj) return false;
    const JsonValue* v = obj->Find(key);
    return v && v->IsBool() && v->AsBool();
}

std::string ReadFile(const std::string& path)
{
    std::ifstream in(path.c_str());
    if (!in) return "";
    std::ostringstream ss;
    ss << in.rdbuf();
    return ss.str();
}

bool WriteFileAtomic(const std::string& path, const std::string& text)
{
    std::string tmp = path + ".tmp";
    {
        std::ofstream out(tmp.c_str(), std::ios::trunc);
        if (!out) return false;
        out << text;
        if (!out) return false;
    }
    return rename(tmp.c_str(), path.c_str()) == 0;
}

std::string ReadConfigVar(const std::string& text, const std::string& key)
{
    std::string prefix = key + "=";
    std::istringstream in(text);
    std::string line;
    while (std::getline(in, line))
    {
        if (line.compare(0, prefix.size(), prefix) != 0) continue;
        std::string val = line.substr(prefix.size());
        if (!val.empty() && (val.front() == '"' || val.front() == '\''))
        {
            char q = val.front();
            if (val.size() >= 2 && val.back() == q) val = val.substr(1, val.size() - 2);
            else val = val.substr(1);
        }
        return val;
    }
    return "";
}

bool WriteConfigVar(const std::string& key, const std::string& val)
{
    std::string path = ConfigPath();
    std::string dir = path;
    size_t slash = dir.find_last_of('/');
    if (slash != std::string::npos)
    {
        dir.resize(slash);
        mkdir(dir.c_str(), 0700);
    }
    std::string text = ReadFile(path);
    if (text.empty())
    {
        const char* explicitCfg = getenv("T3_CHAN_CONFIG");
        if (!explicitCfg || !explicitCfg[0])
        {
            std::string legacy = EnvOr("XDG_CONFIG_HOME", HomeDir() + "/.config") + "/t3-voice/config";
            std::string legacyText = ReadFile(legacy);
            if (!legacyText.empty()) text = legacyText;
        }
    }
    std::string line = key + "=\"" + val + "\"";
    std::string prefix = key + "=";
    std::istringstream in(text);
    std::ostringstream out;
    bool replaced = false;
    std::string cur;
    while (std::getline(in, cur))
    {
        if (!replaced && cur.compare(0, prefix.size(), prefix) == 0)
        {
            out << line << '\n';
            replaced = true;
        }
        else
        {
            out << cur << '\n';
        }
    }
    if (!replaced)
    {
        if (!text.empty() && text.back() != '\n') out << '\n';
        out << line << '\n';
    }
    return WriteFileAtomic(path, out.str());
}

void ClearCurrentThread()
{
    unlink(ThreadFilePath().c_str());
    // Voice routing reads t3-voice/current_thread, not the t3-chan copy.
    std::string voice = EnvOr("XDG_STATE_HOME", HomeDir() + "/.local/state") + "/t3-voice/current_thread";
    if (voice != ThreadFilePath()) unlink(voice.c_str());
}

std::vector<T3TalkModel> LocalCatalog()
{
    std::string cfg = ReadFile(ConfigPath());
    std::string provider = ReadConfigVar(cfg, "T3_PROVIDER");
    std::string model = ReadConfigVar(cfg, "T3_MODEL");
    std::string curKey = ModelKey(provider, model);

    std::vector<T3TalkModel> rows;
    bool sawCurrent = false;
    for (const CatalogEntry& e : kCatalog)
    {
        T3TalkModel row;
        row.provider = e.provider;
        row.providerLabel = ProviderDisplayName(row.provider);
        row.model = e.model;
        row.label = e.label;
        row.key = ModelKey(row.provider, row.model);
        row.current = (row.key == curKey);
        if (row.current) sawCurrent = true;
        rows.push_back(row);
    }
    if (!sawCurrent)
    {
        T3TalkModel row;
        row.provider = provider;
        row.providerLabel = ProviderDisplayName(provider);
        row.model = model;
        row.key = curKey;
        row.label = model.empty() ? "Project default" : model;
        row.current = true;
        rows.insert(rows.begin() + (rows.empty() ? 0 : 1), row);
    }
    return rows;
}

std::vector<T3TalkModel> ModelsFromJson(const JsonValue& root)
{
    std::vector<T3TalkModel> rows;
    const JsonValue* models = root.Find("models");
    if (!models || !models->IsArray()) return rows;
    for (size_t i = 0; i < models->Items().size(); ++i)
    {
        const JsonValue& item = models->Items()[i];
        if (!item.IsObject()) continue;
        T3TalkModel row;
        row.provider = JsonFieldString(&item, "provider");
        row.providerLabel = JsonFieldString(&item, "provider_label");
        if (row.providerLabel.empty()) row.providerLabel = ProviderDisplayName(row.provider);
        row.model = JsonFieldString(&item, "model");
        row.label = JsonFieldString(&item, "label");
        row.key = JsonFieldString(&item, "key");
        if (row.key.empty()) row.key = ModelKey(row.provider, row.model);
        if (row.label.empty()) row.label = row.model.empty() ? "Project default" : row.model;
        row.current = JsonFieldBool(&item, "current");
        rows.push_back(row);
    }
    return rows;
}

} // namespace

std::vector<T3TalkModel> LAppT3Chan::ListTalkModels()
{
    std::string reply;
    if (UnixSendRecv(ControlSock(), "{\"op\":\"list_models\"}", &reply, 400))
    {
        JsonValue root;
        std::string err;
        if (JsonValue::Parse(reply, root, err) && root.IsObject())
        {
            std::vector<T3TalkModel> rows = ModelsFromJson(root);
            if (!rows.empty()) return rows;
        }
        else
        {
            LAppPal::PrintLogLn("[T3Chan] list_models parse failed: %s", err.c_str());
        }
    }
    return LocalCatalog();
}

bool LAppT3Chan::SetTalkModel(const std::string& provider, const std::string& model)
{
    std::string payload = std::string("{\"op\":\"set_model\",\"provider\":") +
                          JsonQuote(provider) + ",\"model\":" + JsonQuote(model) + "}";
    std::string reply;
    if (UnixSendRecv(ControlSock(), payload, &reply, 5000))
    {
        JsonValue root;
        std::string err;
        if (JsonValue::Parse(reply, root, err) && root.IsObject())
        {
            const JsonValue* ok = root.Find("ok");
            if (ok && ok->IsBool() && ok->AsBool()) return true;
        }
    }

    bool wrote = WriteConfigVar("T3_PROVIDER", provider) &&
                 WriteConfigVar("T3_MODEL", model) &&
                 WriteConfigVar("T3_REASONING_OPTION", "") &&
                 WriteConfigVar("T3_REASONING_VALUE", "");
    ClearCurrentThread();
    return wrote;
}

void LAppT3Chan::HideSpeechBubbles()
{
    std::vector<std::string> socks;
    const char* explicitSock = getenv("T3_CHAN_BUBBLE_SOCK");
    if (explicitSock && explicitSock[0]) socks.push_back(explicitSock);
    socks.push_back(RuntimeDir() + "/t3-chan-bubble.sock");
    socks.push_back(RuntimeDir() + "/t3-voice-bubble.sock");

    for (size_t i = 0; i < socks.size(); ++i)
    {
        UnixSendRecv(socks[i], "HIDE", nullptr, 200);
    }
}
