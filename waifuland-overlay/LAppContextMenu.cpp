#include "LAppContextMenu.hpp"

#include <cairo/cairo.h>
#include <pango/pangocairo.h>

#include <algorithm>
#include <cmath>
#include <cstring>

#include "LAppConfig.hpp"
#include "LAppDelegate.hpp"
#include "LAppLive2DManager.hpp"
#include "LAppPal.hpp"
#include "LAppT3Chan.hpp"

namespace {

constexpr float kMenuPadX = 6.0f;
constexpr float kMenuPadY = 6.0f;
constexpr float kItemHeight = 32.0f;
constexpr float kHeaderHeight = 24.0f;
constexpr float kSepHeight = 11.0f;
constexpr float kItemTextPadLeft = 12.0f;
constexpr float kItemCheckPadLeft = 26.0f;
constexpr float kItemTextPadRight = 14.0f;
constexpr float kSubmenuArrowPad = 24.0f;
constexpr float kCornerRadius = 10.0f;
constexpr float kItemRadius = 6.0f;
constexpr float kScreenMargin = 8.0f;
constexpr float kSubmenuGap = 4.0f;
constexpr float kShadowPad = 14.0f;
constexpr float kMainMinWidth = 186.0f;
constexpr float kSubMinWidth = 148.0f;
constexpr float kMaxPanelHeight = 460.0f;
constexpr float kScrollbarWidth = 5.0f;
constexpr float kScrollbarPad = 5.0f;
constexpr float kScrollStep = kItemHeight * 2.5f;

const char* kVertShaderSrc =
    "#version 120\n"
    "attribute vec2 a_pos;\n"
    "attribute vec2 a_uv;\n"
    "varying vec2 v_uv;\n"
    "void main() {\n"
    "    v_uv = a_uv;\n"
    "    gl_Position = vec4(a_pos, 0.0, 1.0);\n"
    "}\n";

const char* kFragShaderSrc =
    "#version 120\n"
    "varying vec2 v_uv;\n"
    "uniform sampler2D u_tex;\n"
    "void main() {\n"
    "    gl_FragColor = texture2D(u_tex, v_uv);\n"
    "}\n";

GLuint CompileShader(GLenum type, const char* src)
{
    GLuint shader = glCreateShader(type);
    glShaderSource(shader, 1, &src, nullptr);
    glCompileShader(shader);
    GLint ok = GL_FALSE;
    glGetShaderiv(shader, GL_COMPILE_STATUS, &ok);
    if (!ok)
    {
        char log[512] = {0};
        glGetShaderInfoLog(shader, sizeof(log) - 1, nullptr, log);
        LAppPal::PrintLogLn("[ContextMenu] Shader compile failed: %s", log);
        glDeleteShader(shader);
        return 0;
    }
    return shader;
}

void DrawRoundedRect(cairo_t* cr, double x, double y, double w, double h, double r)
{
    if (r > w * 0.5) r = w * 0.5;
    if (r > h * 0.5) r = h * 0.5;
    cairo_new_sub_path(cr);
    cairo_arc(cr, x + w - r, y + r, r, -M_PI * 0.5, 0.0);
    cairo_arc(cr, x + w - r, y + h - r, r, 0.0, M_PI * 0.5);
    cairo_arc(cr, x + r, y + h - r, r, M_PI * 0.5, M_PI);
    cairo_arc(cr, x + r, y + r, r, M_PI, M_PI * 1.5);
    cairo_close_path(cr);
}

int MeasureTextWidth(const std::string& text, bool bold)
{
    cairo_surface_t* tmp = cairo_image_surface_create(CAIRO_FORMAT_ARGB32, 1, 1);
    cairo_t* cr = cairo_create(tmp);
    PangoLayout* layout = pango_cairo_create_layout(cr);
    PangoFontDescription* desc = pango_font_description_from_string(bold ? "Sans SemiBold 10.5" : "Sans 10.5");
    pango_layout_set_font_description(layout, desc);
    pango_layout_set_text(layout, text.c_str(), -1);
    int w = 0, h = 0;
    pango_layout_get_pixel_size(layout, &w, &h);
    pango_font_description_free(desc);
    g_object_unref(layout);
    cairo_destroy(cr);
    cairo_surface_destroy(tmp);
    return w;
}

bool HasAnyCheckedItem(const std::vector<ContextMenuItem>& items)
{
    for (size_t i = 0; i < items.size(); ++i)
    {
        if (items[i].isChecked) return true;
    }
    return false;
}

} // namespace

LAppContextMenu::LAppContextMenu() = default;

LAppContextMenu::~LAppContextMenu()
{
    Release();
}

void LAppContextMenu::Initialize()
{
    EnsureShader();
}

void LAppContextMenu::Release()
{
    if (_textureId != 0)
    {
        glDeleteTextures(1, &_textureId);
        _textureId = 0;
    }
    if (_programId != 0)
    {
        glDeleteProgram(_programId);
        _programId = 0;
    }
    _isOpen = false;
    _dirty = false;
}

bool LAppContextMenu::EnsureShader()
{
    if (_programId != 0) return true;

    GLuint vs = CompileShader(GL_VERTEX_SHADER, kVertShaderSrc);
    GLuint fs = CompileShader(GL_FRAGMENT_SHADER, kFragShaderSrc);
    if (!vs || !fs)
    {
        if (vs) glDeleteShader(vs);
        if (fs) glDeleteShader(fs);
        return false;
    }

    GLuint prog = glCreateProgram();
    glAttachShader(prog, vs);
    glAttachShader(prog, fs);
    glLinkProgram(prog);
    glDeleteShader(vs);
    glDeleteShader(fs);

    GLint ok = GL_FALSE;
    glGetProgramiv(prog, GL_LINK_STATUS, &ok);
    if (!ok)
    {
        char log[512] = {0};
        glGetProgramInfoLog(prog, sizeof(log) - 1, nullptr, log);
        LAppPal::PrintLogLn("[ContextMenu] Shader link failed: %s", log);
        glDeleteProgram(prog);
        return false;
    }

    _programId = prog;
    _posLoc = glGetAttribLocation(_programId, "a_pos");
    _uvLoc = glGetAttribLocation(_programId, "a_uv");
    _texLoc = glGetUniformLocation(_programId, "u_tex");
    return true;
}

void LAppContextMenu::RebuildItems()
{
    _items.clear();

    LAppLive2DManager* mgr = LAppLive2DManager::GetInstance();
    Csm::csmVector<Csm::csmString> dirs = mgr->GetModelDir();
    Csm::csmInt32 currentIdx = mgr->GetSceneIndex();

    // 1. Talk model (T3 brain) submenu
    ContextMenuItem talkModel;
    talkModel.id = "talk_model";
    talkModel.label = "Talk model";
    std::vector<T3TalkModel> brains = LAppT3Chan::ListTalkModels();
    if (brains.empty())
    {
        ContextMenuItem emptyItem;
        emptyItem.id = "talk:none";
        emptyItem.label = "No models found";
        emptyItem.enabled = false;
        talkModel.children.push_back(emptyItem);
    }
    else
    {
        std::string lastProvider;
        for (size_t i = 0; i < brains.size(); ++i)
        {
            T3TalkModel choice = brains[i];
            if (choice.current && !choice.label.empty())
            {
                talkModel.label = "Talk model · " + choice.label;
            }
            if (!choice.provider.empty() && choice.provider != lastProvider)
            {
                if (!talkModel.children.empty())
                {
                    ContextMenuItem sep;
                    sep.isSeparator = true;
                    talkModel.children.push_back(sep);
                }
                ContextMenuItem hdr;
                hdr.id = "hdr:" + choice.provider;
                std::string pLabel = choice.providerLabel.empty() ? choice.provider : choice.providerLabel;
                for (size_t c = 0; c < pLabel.size(); ++c)
                {
                    pLabel[c] = static_cast<char>(toupper(static_cast<unsigned char>(pLabel[c])));
                }
                hdr.label = pLabel;
                hdr.isHeader = true;
                hdr.enabled = false;
                talkModel.children.push_back(hdr);
                lastProvider = choice.provider;
            }
            ContextMenuItem item;
            item.id = "talk:" + choice.key;
            item.label = choice.label.empty() ? choice.key : choice.label;
            item.isChecked = choice.current;
            item.onSelect = [choice]() {
                LAppPal::PrintLogLn("[ContextMenu] Talk model -> %s (%s/%s)",
                                    choice.label.c_str(),
                                    choice.provider.c_str(),
                                    choice.model.c_str());
                if (!LAppT3Chan::SetTalkModel(choice.provider, choice.model))
                {
                    LAppPal::PrintLogLn("[ContextMenu] Failed to set talk model");
                }
            };
            talkModel.children.push_back(item);
        }
    }
    _items.push_back(talkModel);

    // 2. Change Character submenu
    ContextMenuItem changeChar;
    changeChar.id = "change_character";
    changeChar.label = "Change Character";
    for (Csm::csmInt32 i = 0; i < (Csm::csmInt32)dirs.GetSize(); ++i)
    {
        std::string modelName = dirs[i].GetRawString();
        ContextMenuItem charItem;
        charItem.id = "model:" + modelName;
        charItem.label = modelName;
        charItem.isChecked = (i == currentIdx);
        charItem.onSelect = [i, modelName]() {
            LAppPal::PrintLogLn("[ContextMenu] Switching character to: %s (index %d)", modelName.c_str(), (int)i);
            LAppLive2DManager::GetInstance()->ChangeScene(i);
            LAppConfig::GetInstance().SaveDefaultModel(modelName);
        };
        changeChar.children.push_back(charItem);
    }
    if (changeChar.children.empty())
    {
        ContextMenuItem emptyItem;
        emptyItem.id = "model:none";
        emptyItem.label = "No models found";
        emptyItem.enabled = false;
        changeChar.children.push_back(emptyItem);
    }
    _items.push_back(changeChar);

    // 2. Hide overlay (keeps Waifuland running in background)
    ContextMenuItem hideItem;
    hideItem.id = "hide";
    hideItem.label = "Hide";
    hideItem.onSelect = []() {
        LAppPal::PrintLogLn("[ContextMenu] Hiding overlay");
        LAppT3Chan::HideSpeechBubbles();
        LAppDelegate::GetInstance()->SetHidden(true);
    };
    _items.push_back(hideItem);

    // Separator before destructive close action
    ContextMenuItem sep;
    sep.isSeparator = true;
    _items.push_back(sep);

    // 3. Close Waifuland cleanly
    ContextMenuItem closeItem;
    closeItem.id = "close";
    closeItem.label = "Close";
    closeItem.isDanger = true;
    closeItem.onSelect = []() {
        LAppPal::PrintLogLn("[ContextMenu] Closing Waifuland");
        LAppT3Chan::HideSpeechBubbles();
        LAppDelegate::GetInstance()->AppEnd();
    };
    _items.push_back(closeItem);
}

void LAppContextMenu::LayoutPanel(const std::vector<ContextMenuItem>& items,
                                  float anchorX, float anchorY,
                                  float minWidth,
                                  Rect& outRect,
                                  std::vector<Rect>& outItemRects,
                                  float& outContentH) const
{
    bool showChecks = HasAnyCheckedItem(items);
    float leftPad = showChecks ? kItemCheckPadLeft : kItemTextPadLeft;

    float maxContentW = minWidth - kMenuPadX * 2.0f;
    float totalH = kMenuPadY * 2.0f;

    for (size_t i = 0; i < items.size(); ++i)
    {
        const ContextMenuItem& item = items[i];
        if (item.isSeparator)
        {
            totalH += kSepHeight;
            continue;
        }
        if (item.isHeader)
        {
            int tw = MeasureTextWidth(item.label, true);
            float rowW = kItemTextPadLeft + static_cast<float>(tw) + kItemTextPadRight;
            if (rowW > maxContentW) maxContentW = rowW;
            totalH += kHeaderHeight;
            continue;
        }
        int tw = MeasureTextWidth(item.label, item.isChecked);
        float rightPad = item.children.empty() ? kItemTextPadRight : kSubmenuArrowPad;
        float rowW = leftPad + static_cast<float>(tw) + rightPad;
        if (rowW > maxContentW) maxContentW = rowW;
        totalH += kItemHeight;
    }

    float maxH = std::max(120.0f, std::min(kMaxPanelHeight, static_cast<float>(_logicalH) - kScreenMargin * 2.0f));
    float contentH = std::ceil(totalH);
    bool scrollable = (contentH > maxH + 0.5f);
    float scrollReserve = scrollable ? (kScrollbarWidth + kScrollbarPad * 2.0f) : 0.0f;

    float panelW = std::ceil(maxContentW + kMenuPadX * 2.0f + scrollReserve);
    float panelH = scrollable ? std::floor(maxH) : contentH;

    float px = anchorX;
    float py = anchorY;

    if (px + panelW > static_cast<float>(_logicalW) - kScreenMargin)
    {
        px = static_cast<float>(_logicalW) - panelW - kScreenMargin;
    }
    if (px < kScreenMargin) px = kScreenMargin;

    if (py + panelH > static_cast<float>(_logicalH) - kScreenMargin)
    {
        py = static_cast<float>(_logicalH) - panelH - kScreenMargin;
    }
    if (py < kScreenMargin) py = kScreenMargin;

    outRect = { px, py, panelW, panelH };
    outContentH = contentH;
    outItemRects.clear();
    outItemRects.reserve(items.size());

    float itemW = panelW - kMenuPadX * 2.0f - (scrollable ? (kScrollbarWidth + kScrollbarPad) : 0.0f);
    float curY = py + kMenuPadY;
    for (size_t i = 0; i < items.size(); ++i)
    {
        float ih = items[i].isSeparator ? kSepHeight : (items[i].isHeader ? kHeaderHeight : kItemHeight);
        outItemRects.push_back({ px + kMenuPadX, curY, itemW, ih });
        curY += ih;
    }
}

int LAppContextMenu::HitTestPanel(const Rect& panelRect,
                                  float contentH,
                                  float scrollY,
                                  const std::vector<ContextMenuItem>& items,
                                  const std::vector<Rect>& itemRects,
                                  float lx, float ly) const
{
    if (!panelRect.Contains(lx, ly)) return -1;
    if (ly < panelRect.y + kMenuPadY || ly > panelRect.y + panelRect.h - kMenuPadY) return -1;

    bool scrollable = (contentH > panelRect.h + 0.5f);
    if (scrollable && lx > panelRect.x + panelRect.w - (kScrollbarWidth + kScrollbarPad * 2.0f))
    {
        return -1;
    }

    float contentLy = ly + scrollY;
    for (size_t i = 0; i < itemRects.size(); ++i)
    {
        if (!items[i].isSeparator && !items[i].isHeader && items[i].enabled && itemRects[i].Contains(lx, contentLy))
        {
            return static_cast<int>(i);
        }
    }
    return -1;
}

void LAppContextMenu::LayoutSubmenu()
{
    _subRect = {};
    _subItemRects.clear();
    _subContentH = 0.0f;
    _subScrollY = 0.0f;
    _hoveredSubIdx = -1;

    if (_openSubmenuIdx < 0 || _openSubmenuIdx >= static_cast<int>(_items.size()))
    {
        _openSubmenuIdx = -1;
        return;
    }

    const ContextMenuItem& parent = _items[_openSubmenuIdx];
    if (parent.children.empty())
    {
        _openSubmenuIdx = -1;
        return;
    }

    const Rect& parentRect = _mainItemRects[_openSubmenuIdx];

    // Measure submenu width first to decide right vs left placement
    Rect tmpRect;
    std::vector<Rect> tmpItemRects;
    float tmpContentH = 0.0f;
    LayoutPanel(parent.children, 0.0f, 0.0f, kSubMinWidth, tmpRect, tmpItemRects, tmpContentH);

    float desiredX = _mainRect.x + _mainRect.w + kSubmenuGap;
    if (desiredX + tmpRect.w > static_cast<float>(_logicalW) - kScreenMargin)
    {
        desiredX = _mainRect.x - tmpRect.w - kSubmenuGap;
    }
    float desiredY = parentRect.y - _mainScrollY - kMenuPadY;

    LayoutPanel(parent.children, desiredX, desiredY, kSubMinWidth, _subRect, _subItemRects, _subContentH);

    // Center the currently checked item in the viewport if the submenu scrolls
    float maxScroll = std::max(0.0f, _subContentH - _subRect.h);
    if (maxScroll > 0.5f)
    {
        for (size_t i = 0; i < parent.children.size(); ++i)
        {
            if (parent.children[i].isChecked)
            {
                float itemCenter = _subItemRects[i].y + _subItemRects[i].h * 0.5f;
                float desiredScroll = itemCenter - (_subRect.y + _subRect.h * 0.5f);
                _subScrollY = std::max(0.0f, std::min(maxScroll, desiredScroll));
                break;
            }
        }
    }
}

void LAppContextMenu::Open(float bufX, float bufY, int logicalW, int logicalH, double scale)
{
    _logicalW = logicalW > 0 ? logicalW : 1920;
    _logicalH = logicalH > 0 ? logicalH : 1080;
    _scale = scale > 0.0 ? scale : 1.0;

    float lx = static_cast<float>(bufX / _scale);
    float ly = static_cast<float>(bufY / _scale);

    RebuildItems();
    _hoveredMainIdx = -1;
    _openSubmenuIdx = -1;
    _hoveredSubIdx = -1;
    _mainContentH = 0.0f;
    _mainScrollY = 0.0f;
    _subRect = {};
    _subItemRects.clear();
    _subContentH = 0.0f;
    _subScrollY = 0.0f;

    LayoutPanel(_items, lx, ly, kMainMinWidth, _mainRect, _mainItemRects, _mainContentH);

    _isOpen = true;
    _dirty = true;
}

void LAppContextMenu::Close()
{
    if (!_isOpen) return;
    _isOpen = false;
    _dirty = false;
    _hoveredMainIdx = -1;
    _openSubmenuIdx = -1;
    _hoveredSubIdx = -1;
    _mainScrollY = 0.0f;
    _subScrollY = 0.0f;
}

void LAppContextMenu::OnPointerMove(float bufX, float bufY)
{
    if (!_isOpen) return;

    float lx = static_cast<float>(bufX / _scale);
    float ly = static_cast<float>(bufY / _scale);

    int prevMain = _hoveredMainIdx;
    int prevOpenSub = _openSubmenuIdx;
    int prevSub = _hoveredSubIdx;

    // Check submenu first if open
    if (_openSubmenuIdx >= 0 && _subRect.Contains(lx, ly))
    {
        _hoveredMainIdx = _openSubmenuIdx;
        _hoveredSubIdx = HitTestPanel(_subRect, _subContentH, _subScrollY,
                                      _items[_openSubmenuIdx].children, _subItemRects, lx, ly);
    }
    else if (_mainRect.Contains(lx, ly))
    {
        _hoveredSubIdx = -1;
        _hoveredMainIdx = HitTestPanel(_mainRect, _mainContentH, _mainScrollY,
                                       _items, _mainItemRects, lx, ly);

        if (_hoveredMainIdx >= 0 && !_items[_hoveredMainIdx].children.empty())
        {
            if (_openSubmenuIdx != _hoveredMainIdx)
            {
                _openSubmenuIdx = _hoveredMainIdx;
                LayoutSubmenu();
            }
        }
        else if (_hoveredMainIdx >= 0)
        {
            // Hovered a different leaf item -> close submenu
            _openSubmenuIdx = -1;
            _subRect = {};
            _subItemRects.clear();
            _subContentH = 0.0f;
            _subScrollY = 0.0f;
        }
    }
    else
    {
        // Outside both main menu and submenu; keep submenu open if cursor is in
        // the small horizontal bridge between parent row and submenu panel.
        bool inBridge = false;
        if (_openSubmenuIdx >= 0)
        {
            const Rect& pr = _mainItemRects[_openSubmenuIdx];
            float prY = pr.y - _mainScrollY;
            float minX = std::min(_mainRect.x + _mainRect.w, _subRect.x + _subRect.w);
            float maxX = std::max(_mainRect.x, _subRect.x);
            float minY = std::min(prY, _subRect.y);
            float maxY = std::max(prY + pr.h, _subRect.y + _subRect.h);
            if (lx >= minX - 2.0f && lx <= maxX + 2.0f && ly >= minY && ly <= maxY)
            {
                inBridge = true;
            }
        }

        if (inBridge)
        {
            _hoveredMainIdx = _openSubmenuIdx;
            _hoveredSubIdx = -1;
        }
        else
        {
            _hoveredMainIdx = (_openSubmenuIdx >= 0) ? _openSubmenuIdx : -1;
            _hoveredSubIdx = -1;
        }
    }

    if (prevMain != _hoveredMainIdx || prevOpenSub != _openSubmenuIdx || prevSub != _hoveredSubIdx)
    {
        _dirty = true;
    }
}

bool LAppContextMenu::OnScroll(double xoffset, double yoffset, float bufX, float bufY)
{
    (void)xoffset;
    if (!_isOpen) return false;
    if (std::fabs(yoffset) < 1e-6) return true;

    float lx = static_cast<float>(bufX / _scale);
    float ly = static_cast<float>(bufY / _scale);

    // Wayland/LAppWayland passes yoffset < 0 for wheel down, > 0 for wheel up.
    float delta = static_cast<float>(-yoffset * kScrollStep);

    float subMaxScroll = (_openSubmenuIdx >= 0) ? std::max(0.0f, _subContentH - _subRect.h) : 0.0f;
    float mainMaxScroll = std::max(0.0f, _mainContentH - _mainRect.h);

    bool scrolled = false;
    if (subMaxScroll > 0.5f && (_subRect.Contains(lx, ly) || mainMaxScroll <= 0.5f))
    {
        float next = std::max(0.0f, std::min(subMaxScroll, _subScrollY + delta));
        if (std::fabs(next - _subScrollY) > 0.25f)
        {
            _subScrollY = next;
            scrolled = true;
        }
    }
    else if (mainMaxScroll > 0.5f && _mainRect.Contains(lx, ly))
    {
        float next = std::max(0.0f, std::min(mainMaxScroll, _mainScrollY + delta));
        if (std::fabs(next - _mainScrollY) > 0.25f)
        {
            _mainScrollY = next;
            scrolled = true;
        }
    }

    if (scrolled)
    {
        _dirty = true;
        OnPointerMove(bufX, bufY);
    }
    return true;
}

bool LAppContextMenu::OnMouseButton(int button, int action, float bufX, float bufY)
{
    if (!_isOpen) return false;

    // Consume release events while open
    if (action == 0) return true;

    float lx = static_cast<float>(bufX / _scale);
    float ly = static_cast<float>(bufY / _scale);

    if (button == 0)
    {
        // Left click inside submenu
        if (_openSubmenuIdx >= 0 && _subRect.Contains(lx, ly))
        {
            const std::vector<ContextMenuItem>& children = _items[_openSubmenuIdx].children;
            int hit = HitTestPanel(_subRect, _subContentH, _subScrollY, children, _subItemRects, lx, ly);
            if (hit >= 0)
            {
                std::function<void()> cb = children[hit].onSelect;
                Close();
                if (cb) cb();
                return true;
            }
            return true;
        }

        // Left click inside main menu
        if (_mainRect.Contains(lx, ly))
        {
            int hit = HitTestPanel(_mainRect, _mainContentH, _mainScrollY, _items, _mainItemRects, lx, ly);
            if (hit >= 0)
            {
                if (!_items[hit].children.empty())
                {
                    if (_openSubmenuIdx == hit)
                    {
                        _openSubmenuIdx = -1;
                        _subRect = {};
                        _subItemRects.clear();
                        _subContentH = 0.0f;
                        _subScrollY = 0.0f;
                    }
                    else
                    {
                        _openSubmenuIdx = hit;
                        LayoutSubmenu();
                    }
                    _dirty = true;
                    return true;
                }
                std::function<void()> cb = _items[hit].onSelect;
                Close();
                if (cb) cb();
                return true;
            }
            return true;
        }

        // Left click outside dismisses menu
        Close();
        return true;
    }

    // Right or middle click outside dismisses menu; inside is ignored
    bool inside = _mainRect.Contains(lx, ly) || (_openSubmenuIdx >= 0 && _subRect.Contains(lx, ly));
    if (!inside)
    {
        Close();
    }
    return true;
}

void LAppContextMenu::DrawPanel(void* cairoCtx,
                                const Rect& panelRect,
                                float contentH,
                                float scrollY,
                                const std::vector<ContextMenuItem>& items,
                                const std::vector<Rect>& itemRects,
                                int hoveredIdx,
                                int expandedIdx) const
{
    cairo_t* cr = static_cast<cairo_t*>(cairoCtx);
    bool showChecks = HasAnyCheckedItem(items);
    float leftPad = showChecks ? kItemCheckPadLeft : kItemTextPadLeft;
    float maxScroll = std::max(0.0f, contentH - panelRect.h);
    bool scrollable = (maxScroll > 0.5f);

    // Soft layered drop shadow
    for (int s = 3; s >= 1; --s)
    {
        double spread = s * 2.2;
        DrawRoundedRect(cr,
                        panelRect.x - spread * 0.35,
                        panelRect.y + s * 1.5 - spread * 0.25,
                        panelRect.w + spread * 0.7,
                        panelRect.h + spread * 0.7,
                        kCornerRadius + s * 1.0);
        cairo_set_source_rgba(cr, 0.0, 0.0, 0.0, 0.11);
        cairo_fill(cr);
    }

    // Panel background (dark translucent glass matching t3-chan speech bubble)
    DrawRoundedRect(cr, panelRect.x, panelRect.y, panelRect.w, panelRect.h, kCornerRadius);
    cairo_set_source_rgba(cr, 0.095, 0.102, 0.145, 0.94);
    cairo_fill_preserve(cr);

    // Subtle crisp accent border
    cairo_set_source_rgba(cr, 0.62, 0.58, 0.90, 0.36);
    cairo_set_line_width(cr, 1.0);
    cairo_stroke(cr);

    PangoLayout* layout = pango_cairo_create_layout(cr);
    PangoFontDescription* fontNormal = pango_font_description_from_string("Sans 10.5");
    PangoFontDescription* fontBold = pango_font_description_from_string("Sans SemiBold 10.5");
    PangoFontDescription* fontHeader = pango_font_description_from_string("Sans Bold 8.5");

    cairo_save(cr);
    if (scrollable)
    {
        cairo_rectangle(cr,
                        panelRect.x + 1.0,
                        panelRect.y + kMenuPadY - 1.0,
                        panelRect.w - 2.0,
                        panelRect.h - (kMenuPadY - 1.0) * 2.0);
        cairo_clip(cr);
        cairo_translate(cr, 0.0, -static_cast<double>(scrollY));
    }

    float visTop = panelRect.y + scrollY - kItemHeight;
    float visBottom = panelRect.y + scrollY + panelRect.h + kItemHeight;

    for (size_t i = 0; i < items.size(); ++i)
    {
        const ContextMenuItem& item = items[i];
        const Rect& r = itemRects[i];
        if (scrollable && (r.y + r.h < visTop || r.y > visBottom))
        {
            continue;
        }

        if (item.isSeparator)
        {
            double sy = std::floor(r.y + r.h * 0.5) + 0.5;
            cairo_move_to(cr, r.x + 8.0, sy);
            cairo_line_to(cr, r.x + r.w - 8.0, sy);
            cairo_set_source_rgba(cr, 1.0, 1.0, 1.0, 0.11);
            cairo_set_line_width(cr, 1.0);
            cairo_stroke(cr);
            continue;
        }

        if (item.isHeader)
        {
            pango_layout_set_font_description(layout, fontHeader);
            pango_layout_set_text(layout, item.label.c_str(), -1);
            int tw = 0, th = 0;
            pango_layout_get_pixel_size(layout, &tw, &th);
            double tx = r.x + kItemTextPadLeft;
            double ty = r.y + (r.h - static_cast<double>(th)) * 0.5 + 1.0;
            cairo_move_to(cr, tx, ty);
            cairo_set_source_rgba(cr, 0.68, 0.64, 0.96, 0.88);
            pango_cairo_show_layout(cr, layout);
            continue;
        }

        bool isHovered = (static_cast<int>(i) == hoveredIdx);
        bool isExpanded = (static_cast<int>(i) == expandedIdx);

        if ((isHovered || isExpanded) && item.enabled)
        {
            DrawRoundedRect(cr, r.x, r.y, r.w, r.h, kItemRadius);
            if (item.isDanger)
            {
                cairo_set_source_rgba(cr, 0.92, 0.28, 0.36, 0.28);
            }
            else
            {
                cairo_set_source_rgba(cr, 0.58, 0.52, 0.94, isHovered ? 0.30 : 0.18);
            }
            cairo_fill(cr);
        }

        // Active checkmark in submenus
        if (showChecks && item.isChecked)
        {
            double cx = r.x + 9.0;
            double cy = r.y + r.h * 0.5;
            cairo_new_path(cr);
            cairo_move_to(cr, cx, cy + 0.5);
            cairo_line_to(cr, cx + 3.5, cy + 4.0);
            cairo_line_to(cr, cx + 10.0, cy - 3.5);
            cairo_set_source_rgba(cr, 0.68, 0.62, 1.0, 0.98);
            cairo_set_line_width(cr, 1.8);
            cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
            cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);
            cairo_stroke(cr);
        }

        // Item text
        pango_layout_set_font_description(layout, item.isChecked ? fontBold : fontNormal);
        pango_layout_set_text(layout, item.label.c_str(), -1);
        int tw = 0, th = 0;
        pango_layout_get_pixel_size(layout, &tw, &th);

        double tx = r.x + leftPad;
        double ty = r.y + (r.h - static_cast<double>(th)) * 0.5;
        cairo_move_to(cr, tx, ty);

        if (!item.enabled)
        {
            cairo_set_source_rgba(cr, 0.62, 0.64, 0.72, 0.55);
        }
        else if (item.isDanger)
        {
            if (isHovered)
                cairo_set_source_rgba(cr, 1.0, 0.56, 0.60, 1.0);
            else
                cairo_set_source_rgba(cr, 0.96, 0.72, 0.75, 0.95);
        }
        else if (isHovered || item.isChecked)
        {
            cairo_set_source_rgba(cr, 0.98, 0.98, 1.0, 1.0);
        }
        else
        {
            cairo_set_source_rgba(cr, 0.89, 0.90, 0.95, 0.94);
        }
        pango_cairo_show_layout(cr, layout);

        // Submenu chevron '▸'
        if (!item.children.empty())
        {
            double ax = r.x + r.w - 13.0;
            double ay = r.y + r.h * 0.5;
            cairo_new_path(cr);
            cairo_move_to(cr, ax - 2.0, ay - 4.0);
            cairo_line_to(cr, ax + 3.0, ay);
            cairo_line_to(cr, ax - 2.0, ay + 4.0);
            cairo_close_path(cr);
            if (isHovered || isExpanded)
                cairo_set_source_rgba(cr, 0.95, 0.95, 1.0, 0.95);
            else
                cairo_set_source_rgba(cr, 0.68, 0.70, 0.80, 0.75);
            cairo_fill(cr);
        }
    }

    cairo_restore(cr);

    if (scrollable)
    {
        double trackX = panelRect.x + panelRect.w - kScrollbarPad - kScrollbarWidth;
        double trackY = panelRect.y + kMenuPadY + 2.0;
        double trackH = std::max(24.0, static_cast<double>(panelRect.h) - (kMenuPadY + 2.0) * 2.0);
        DrawRoundedRect(cr, trackX, trackY, kScrollbarWidth, trackH, kScrollbarWidth * 0.5);
        cairo_set_source_rgba(cr, 1.0, 1.0, 1.0, 0.08);
        cairo_fill(cr);

        double ratio = static_cast<double>(panelRect.h) / static_cast<double>(contentH);
        double thumbH = std::max(26.0, trackH * ratio);
        if (thumbH > trackH) thumbH = trackH;
        double progress = (maxScroll > 0.0f) ? static_cast<double>(scrollY / maxScroll) : 0.0;
        double thumbY = trackY + (trackH - thumbH) * progress;
        DrawRoundedRect(cr, trackX, thumbY, kScrollbarWidth, thumbH, kScrollbarWidth * 0.5);
        cairo_set_source_rgba(cr, 0.68, 0.62, 1.0, 0.62);
        cairo_fill(cr);
    }

    pango_font_description_free(fontNormal);
    pango_font_description_free(fontBold);
    pango_font_description_free(fontHeader);
    g_object_unref(layout);
}

void LAppContextMenu::RebuildTexture()
{
    float minX = _mainRect.x;
    float minY = _mainRect.y;
    float maxX = _mainRect.x + _mainRect.w;
    float maxY = _mainRect.y + _mainRect.h;

    if (_openSubmenuIdx >= 0 && _subRect.w > 0.0f && _subRect.h > 0.0f)
    {
        minX = std::min(minX, _subRect.x);
        minY = std::min(minY, _subRect.y);
        maxX = std::max(maxX, _subRect.x + _subRect.w);
        maxY = std::max(maxY, _subRect.y + _subRect.h);
    }

    _texBounds.x = std::floor(minX - kShadowPad);
    _texBounds.y = std::floor(minY - kShadowPad);
    _texBounds.w = std::ceil(maxX + kShadowPad) - _texBounds.x;
    _texBounds.h = std::ceil(maxY + kShadowPad) - _texBounds.y;

    _texWidth = std::max(1, static_cast<int>(std::ceil(_texBounds.w * _scale)));
    _texHeight = std::max(1, static_cast<int>(std::ceil(_texBounds.h * _scale)));

    cairo_surface_t* surf = cairo_image_surface_create(CAIRO_FORMAT_ARGB32, _texWidth, _texHeight);
    cairo_t* cr = cairo_create(surf);

    // Clear transparent
    cairo_set_operator(cr, CAIRO_OPERATOR_CLEAR);
    cairo_paint(cr);
    cairo_set_operator(cr, CAIRO_OPERATOR_OVER);

    cairo_scale(cr, _scale, _scale);
    cairo_translate(cr, -_texBounds.x, -_texBounds.y);

    DrawPanel(cr, _mainRect, _mainContentH, _mainScrollY, _items, _mainItemRects, _hoveredMainIdx, _openSubmenuIdx);

    if (_openSubmenuIdx >= 0 && _openSubmenuIdx < static_cast<int>(_items.size()))
    {
        DrawPanel(cr, _subRect, _subContentH, _subScrollY, _items[_openSubmenuIdx].children, _subItemRects, _hoveredSubIdx, -1);
    }

    cairo_surface_flush(surf);

    // Convert Cairo premultiplied ARGB32 (BGRA bytes on little-endian) to RGBA bytes
    const unsigned char* src = cairo_image_surface_get_data(surf);
    int stride = cairo_image_surface_get_stride(surf);
    std::vector<unsigned char> rgba(static_cast<size_t>(_texWidth) * _texHeight * 4);

    for (int y = 0; y < _texHeight; ++y)
    {
        const unsigned char* row = src + y * stride;
        unsigned char* dst = rgba.data() + static_cast<size_t>(y) * _texWidth * 4;
        for (int x = 0; x < _texWidth; ++x)
        {
            dst[x * 4 + 0] = row[x * 4 + 2]; // R
            dst[x * 4 + 1] = row[x * 4 + 1]; // G
            dst[x * 4 + 2] = row[x * 4 + 0]; // B
            dst[x * 4 + 3] = row[x * 4 + 3]; // A (already premultiplied)
        }
    }

    cairo_destroy(cr);
    cairo_surface_destroy(surf);

    if (_textureId == 0)
    {
        glGenTextures(1, &_textureId);
    }

    GLint prevActiveTex = 0;
    GLint prevTex = 0;
    glGetIntegerv(GL_ACTIVE_TEXTURE, &prevActiveTex);
    glActiveTexture(GL_TEXTURE0);
    glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex);

    glBindTexture(GL_TEXTURE_2D, _textureId);
    glPixelStorei(GL_UNPACK_ALIGNMENT, 4);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
    glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, _texWidth, _texHeight, 0, GL_RGBA, GL_UNSIGNED_BYTE, rgba.data());

    glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex));
    glActiveTexture(static_cast<GLenum>(prevActiveTex));

    _dirty = false;
}

void LAppContextMenu::Render(int bufW, int bufH)
{
    if (!_isOpen || bufW <= 0 || bufH <= 0) return;
    if (!EnsureShader()) return;

    if (_dirty || _textureId == 0)
    {
        RebuildTexture();
    }

    // Convert logical texture bounds to buffer pixels and then NDC
    float x0 = static_cast<float>(_texBounds.x * _scale);
    float y0 = static_cast<float>(_texBounds.y * _scale);
    float x1 = static_cast<float>((_texBounds.x + _texBounds.w) * _scale);
    float y1 = static_cast<float>((_texBounds.y + _texBounds.h) * _scale);

    float ndcX0 = (x0 / static_cast<float>(bufW)) * 2.0f - 1.0f;
    float ndcX1 = (x1 / static_cast<float>(bufW)) * 2.0f - 1.0f;
    float ndcY0 = 1.0f - (y0 / static_cast<float>(bufH)) * 2.0f;
    float ndcY1 = 1.0f - (y1 / static_cast<float>(bufH)) * 2.0f;

    const GLfloat verts[8] = {
        ndcX0, ndcY0,
        ndcX1, ndcY0,
        ndcX1, ndcY1,
        ndcX0, ndcY1
    };
    const GLfloat uvs[8] = {
        0.0f, 0.0f,
        1.0f, 0.0f,
        1.0f, 1.0f,
        0.0f, 1.0f
    };

    // Save GL state
    GLint prevProgram = 0;
    GLint prevActiveTex = 0;
    GLint prevTex = 0;
    GLint prevArrayBuf = 0;
    GLint prevElemBuf = 0;
    GLint prevBlendSrcRgb = 0, prevBlendDstRgb = 0, prevBlendSrcA = 0, prevBlendDstA = 0;
    glGetIntegerv(GL_CURRENT_PROGRAM, &prevProgram);
    glGetIntegerv(GL_ACTIVE_TEXTURE, &prevActiveTex);
    glGetIntegerv(GL_ARRAY_BUFFER_BINDING, &prevArrayBuf);
    glGetIntegerv(GL_ELEMENT_ARRAY_BUFFER_BINDING, &prevElemBuf);
    glGetIntegerv(GL_BLEND_SRC_RGB, &prevBlendSrcRgb);
    glGetIntegerv(GL_BLEND_DST_RGB, &prevBlendDstRgb);
    glGetIntegerv(GL_BLEND_SRC_ALPHA, &prevBlendSrcA);
    glGetIntegerv(GL_BLEND_DST_ALPHA, &prevBlendDstA);
    GLboolean prevBlend = glIsEnabled(GL_BLEND);
    GLboolean prevDepth = glIsEnabled(GL_DEPTH_TEST);
    GLboolean prevCull = glIsEnabled(GL_CULL_FACE);
    GLboolean prevScissor = glIsEnabled(GL_SCISSOR_TEST);

    glActiveTexture(GL_TEXTURE0);
    glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex);

    glDisable(GL_DEPTH_TEST);
    glDisable(GL_CULL_FACE);
    glDisable(GL_SCISSOR_TEST);
    glEnable(GL_BLEND);
    glBlendFunc(GL_ONE, GL_ONE_MINUS_SRC_ALPHA);

    glBindBuffer(GL_ARRAY_BUFFER, 0);
    glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, 0);

    glUseProgram(_programId);
    glBindTexture(GL_TEXTURE_2D, _textureId);
    glUniform1i(_texLoc, 0);

    glEnableVertexAttribArray(static_cast<GLuint>(_posLoc));
    glEnableVertexAttribArray(static_cast<GLuint>(_uvLoc));
    glVertexAttribPointer(static_cast<GLuint>(_posLoc), 2, GL_FLOAT, GL_FALSE, 0, verts);
    glVertexAttribPointer(static_cast<GLuint>(_uvLoc), 2, GL_FLOAT, GL_FALSE, 0, uvs);

    glDrawArrays(GL_TRIANGLE_FAN, 0, 4);

    glDisableVertexAttribArray(static_cast<GLuint>(_posLoc));
    glDisableVertexAttribArray(static_cast<GLuint>(_uvLoc));

    // Restore GL state
    glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex));
    glActiveTexture(static_cast<GLenum>(prevActiveTex));
    glBindBuffer(GL_ARRAY_BUFFER, static_cast<GLuint>(prevArrayBuf));
    glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, static_cast<GLuint>(prevElemBuf));
    glUseProgram(static_cast<GLuint>(prevProgram));
    glBlendFuncSeparate(static_cast<GLenum>(prevBlendSrcRgb),
                        static_cast<GLenum>(prevBlendDstRgb),
                        static_cast<GLenum>(prevBlendSrcA),
                        static_cast<GLenum>(prevBlendDstA));
    if (!prevBlend) glDisable(GL_BLEND);
    if (prevDepth) glEnable(GL_DEPTH_TEST);
    if (prevCull) glEnable(GL_CULL_FACE);
    if (prevScissor) glEnable(GL_SCISSOR_TEST);
}
