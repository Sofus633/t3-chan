#pragma once

#include <GL/glew.h>
#include <functional>
#include <string>
#include <vector>

struct ContextMenuItem
{
    std::string id;
    std::string label;
    bool isSeparator = false;
    bool isHeader = false;
    bool isDanger = false;
    bool isChecked = false;
    bool enabled = true;
    std::vector<ContextMenuItem> children;
    std::function<void()> onSelect;
};

class LAppContextMenu
{
public:
    LAppContextMenu();
    ~LAppContextMenu();

    void Initialize();
    void Release();

    // Open the menu at buffer-pixel coordinates (bufX, bufY) on a surface of
    // logical size (logicalW, logicalH) with scaling factor `scale`.
    void Open(float bufX, float bufY, int logicalW, int logicalH, double scale);
    void Close();
    bool IsOpen() const { return _isOpen; }

    // Update hover state from buffer-pixel pointer coordinates.
    void OnPointerMove(float bufX, float bufY);

    // Handle mouse button events while open (button: 0=left, 1=right, 2=middle;
    // action: 1=press, 0=release). Returns true if consumed by the menu.
    bool OnMouseButton(int button, int action, float bufX, float bufY);

    // Handle mouse wheel scroll events while open. Returns true if consumed.
    bool OnScroll(double xoffset, double yoffset, float bufX, float bufY);

    // Render the menu into the current OpenGL framebuffer (buffer dimensions).
    void Render(int bufW, int bufH);

private:
    struct Rect
    {
        float x = 0.0f;
        float y = 0.0f;
        float w = 0.0f;
        float h = 0.0f;

        bool Contains(float px, float py) const
        {
            return px >= x && px <= (x + w) && py >= y && py <= (y + h);
        }
    };

    void RebuildItems();
    void LayoutPanel(const std::vector<ContextMenuItem>& items,
                     float anchorX, float anchorY,
                     float minWidth,
                     Rect& outRect,
                     std::vector<Rect>& outItemRects,
                     float& outContentH) const;
    int HitTestPanel(const Rect& panelRect,
                     float contentH,
                     float scrollY,
                     const std::vector<ContextMenuItem>& items,
                     const std::vector<Rect>& itemRects,
                     float lx, float ly) const;
    void LayoutSubmenu();
    bool EnsureShader();
    void RebuildTexture();
    void DrawPanel(void* cairoCtx,
                   const Rect& panelRect,
                   float contentH,
                   float scrollY,
                   const std::vector<ContextMenuItem>& items,
                   const std::vector<Rect>& itemRects,
                   int hoveredIdx,
                   int expandedIdx) const;

    bool _isOpen = false;
    bool _dirty = false;

    int _logicalW = 1920;
    int _logicalH = 1080;
    double _scale = 1.0;

    std::vector<ContextMenuItem> _items;
    Rect _mainRect;
    std::vector<Rect> _mainItemRects;
    float _mainContentH = 0.0f;
    float _mainScrollY = 0.0f;
    int _hoveredMainIdx = -1;

    int _openSubmenuIdx = -1;
    Rect _subRect;
    std::vector<Rect> _subItemRects;
    float _subContentH = 0.0f;
    float _subScrollY = 0.0f;
    int _hoveredSubIdx = -1;

    // Bounding box in logical pixels for the rendered Cairo texture
    Rect _texBounds;
    int _texWidth = 0;
    int _texHeight = 0;

    GLuint _programId = 0;
    GLint _posLoc = -1;
    GLint _uvLoc = -1;
    GLint _texLoc = -1;
    GLuint _textureId = 0;
};
