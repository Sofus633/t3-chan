#pragma once

#include <string>
#include <vector>

struct T3TalkModel
{
    std::string provider;
    std::string providerLabel;
    std::string model;
    std::string label;
    std::string key;
    bool current = false;
};

class LAppT3Chan
{
public:
    static std::vector<T3TalkModel> ListTalkModels();
    static bool SetTalkModel(const std::string& provider, const std::string& model);
    static void HideSpeechBubbles();
};
