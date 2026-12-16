#define _GNU_SOURCE
#include <cairo/cairo.h>
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <pango/pangocairo.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <wayland-client.h>

#include "xdg-shell-client-protocol.h"
#include "wlr-layer-shell-unstable-v1-client-protocol.h"

#define MAX_TEXT 4096
#define MAX_LABEL 64
#define MAX_WIDTH 460
#define PAD_X 18
#define PAD_Y 14
#define TAIL_W 14
#define GAP_Y 10
#define EDGE_PAD 24

typedef struct {
    struct wl_display *display;
    struct wl_registry *registry;
    struct wl_compositor *compositor;
    struct wl_shm *shm;
    struct zwlr_layer_shell_v1 *layer_shell;
    struct wl_output *output;

    int out_w;
    int out_h;
    int out_scale;

    struct wl_surface *surface;
    struct zwlr_layer_surface_v1 *layer_surface;
    struct wl_buffer *buffer;
    void *shm_data;
    size_t shm_size;

    int width;
    int height;
    int margin_left;
    int margin_top;
    bool tail_right; /* true: bubble is left of character, tail points right */

    bool visible;
    bool configured;

    /* Tracked character position from Waifuland */
    bool has_model_pos;
    double model_x;
    double model_y;
    double model_zoom;
    char waifu_sock[108];

    bool listening;
    char bot_label[MAX_LABEL];
    char user_text[MAX_TEXT];
    char bot_text[MAX_TEXT];
} App;

static volatile sig_atomic_t g_quit = 0;

static void on_sig(int sig) {
    (void)sig;
    g_quit = 1;
}

static bool parse_json_double(const char *json, const char *key, double *out) {
    char pat[64];
    snprintf(pat, sizeof(pat), "\"%s\"", key);
    const char *p = strstr(json, pat);
    if (!p) return false;
    p += strlen(pat);
    while (*p == ' ' || *p == '\t' || *p == ':') p++;
    char *end = NULL;
    double val = strtod(p, &end);
    if (end == p) return false;
    *out = val;
    return true;
}

static bool query_waifuland_pos(App *app) {
    if (!app->waifu_sock[0]) return false;
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return false;

    struct timeval tv = { .tv_sec = 0, .tv_usec = 80000 };
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    snprintf(addr.sun_path, sizeof(addr.sun_path), "%s", app->waifu_sock);

    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        close(fd);
        return false;
    }

    const char *req = "{\"command\":\"get_model_position\"}\n";
    if (write(fd, req, strlen(req)) < 0) {
        close(fd);
        return false;
    }

    char buf[512];
    ssize_t n;
    /* Retry on EINTR; on timeout (EAGAIN) give up, but half-close first so
       Waifuland still sees the request and our disconnect is orderly. */
    do {
        n = read(fd, buf, sizeof(buf) - 1);
    } while (n < 0 && errno == EINTR);
    shutdown(fd, SHUT_WR);
    close(fd);
    if (n <= 0) return false;
    buf[n] = '\0';

    if (!strstr(buf, "\"ok\":true") && !strstr(buf, "\"ok\": true")) return false;
    double nx = 0.0, ny = 0.0, nz = 0.75;
    if (!parse_json_double(buf, "x", &nx) ||
        !parse_json_double(buf, "y", &ny) ||
        !parse_json_double(buf, "zoom", &nz)) {
        return false;
    }
    if (nz < 0.05) nz = 0.75;

    bool changed = !app->has_model_pos ||
                   fabs(nx - app->model_x) > 0.002 ||
                   fabs(ny - app->model_y) > 0.002 ||
                   fabs(nz - app->model_zoom) > 0.002;
    app->model_x = nx;
    app->model_y = ny;
    app->model_zoom = nz;
    app->has_model_pos = true;
    return changed;
}

static void compute_anchor_margins(App *app, int w, int h,
                                   int *out_left, int *out_top, bool *out_tail_right) {
    int scale = app->out_scale > 0 ? app->out_scale : 1;
    int sw = (app->out_w > 0 ? app->out_w : 1920) / scale;
    int sh = (app->out_h > 0 ? app->out_h : 1080) / scale;

    double mx = app->has_model_pos ? app->model_x : 0.65;
    double my = app->has_model_pos ? app->model_y : -0.25;
    double zoom = app->has_model_pos ? app->model_zoom : 0.75;

    /* Matches Waifuland LAppDelegate.cpp coordinate mapping */
    double cx = sw * 0.5 + mx * zoom * (sh * 0.5);
    double cy = sh * 0.5 - my * zoom * (sh * 0.5);

    double char_half_w = 135.0 * zoom;
    double head_y = cy - 115.0 * zoom;

    bool place_left = (cx - char_half_w - w - 16.0 >= EDGE_PAD) || (cx >= sw * 0.5);
    if (!place_left && (cx + char_half_w + w + 16.0 > sw - EDGE_PAD)) {
        place_left = (cx >= sw * 0.5);
    }

    int left = place_left
        ? (int)lround(cx - char_half_w - w - 12.0)
        : (int)lround(cx + char_half_w + 12.0);
    int top = (int)lround(head_y - h * 0.55);

    if (left < EDGE_PAD) left = EDGE_PAD;
    if (left + w > sw - EDGE_PAD) left = sw - EDGE_PAD - w;
    if (top < EDGE_PAD) top = EDGE_PAD;
    if (top + h > sh - EDGE_PAD) top = sh - EDGE_PAD - h;

    *out_left = left;
    *out_top = top;
    *out_tail_right = place_left;
}

static void destroy_buffer(App *app) {
    if (app->buffer) {
        wl_buffer_destroy(app->buffer);
        app->buffer = NULL;
    }
    if (app->shm_data) {
        munmap(app->shm_data, app->shm_size);
        app->shm_data = NULL;
        app->shm_size = 0;
    }
}

static void unmap_surface(App *app) {
    if (app->layer_surface) {
        zwlr_layer_surface_v1_destroy(app->layer_surface);
        app->layer_surface = NULL;
    }
    if (app->surface) {
        wl_surface_destroy(app->surface);
        app->surface = NULL;
    }
    destroy_buffer(app);
    app->visible = false;
    app->configured = false;
    app->width = 0;
    app->height = 0;
    wl_display_flush(app->display);
}

static void rounded_rect(cairo_t *cr, double x, double y, double w, double h, double r) {
    if (r > h / 2.0) r = h / 2.0;
    if (r > w / 2.0) r = w / 2.0;
    cairo_new_sub_path(cr);
    cairo_arc(cr, x + w - r, y + r, r, -M_PI / 2.0, 0);
    cairo_arc(cr, x + w - r, y + h - r, r, 0, M_PI / 2.0);
    cairo_arc(cr, x + r, y + h - r, r, M_PI / 2.0, M_PI);
    cairo_arc(cr, x + r, y + r, r, M_PI, 3.0 * M_PI / 2.0);
    cairo_close_path(cr);
}

static void rounded_bubble_with_tail(cairo_t *cr, double x, double y, double w, double h,
                                     double r, double tail_w, bool tail_right) {
    if (r > h / 2.0) r = h / 2.0;
    if (r > w / 2.0) r = w / 2.0;
    double ty = y + h * 0.55;
    double th = 9.0;
    if (ty - th < y + r) ty = y + r + th;
    if (ty + th > y + h - r) ty = y + h - r - th;

    cairo_new_sub_path(cr);
    cairo_arc(cr, x + w - r, y + r, r, -M_PI / 2.0, 0);
    if (tail_right) {
        cairo_line_to(cr, x + w, ty - th);
        cairo_line_to(cr, x + w + tail_w, ty);
        cairo_line_to(cr, x + w, ty + th);
    }
    cairo_arc(cr, x + w - r, y + h - r, r, 0, M_PI / 2.0);
    cairo_arc(cr, x + r, y + h - r, r, M_PI / 2.0, M_PI);
    if (!tail_right) {
        cairo_line_to(cr, x, ty + th);
        cairo_line_to(cr, x - tail_w, ty);
        cairo_line_to(cr, x, ty - th);
    }
    cairo_arc(cr, x + r, y + r, r, M_PI, 3.0 * M_PI / 2.0);
    cairo_close_path(cr);
}

static void measure_block(const char *label, const char *text, int max_text_w,
                          int *out_w, int *out_h) {
    cairo_surface_t *tmp = cairo_image_surface_create(CAIRO_FORMAT_ARGB32, 1, 1);
    cairo_t *cr = cairo_create(tmp);

    PangoLayout *l_hdr = pango_cairo_create_layout(cr);
    PangoFontDescription *f_hdr = pango_font_description_from_string("Sans Bold 9");
    pango_layout_set_font_description(l_hdr, f_hdr);
    pango_layout_set_text(l_hdr, label, -1);
    int hw = 0, hh = 0;
    pango_layout_get_pixel_size(l_hdr, &hw, &hh);

    PangoLayout *l_body = pango_cairo_create_layout(cr);
    PangoFontDescription *f_body = pango_font_description_from_string("Sans 11.5");
    pango_layout_set_font_description(l_body, f_body);
    pango_layout_set_width(l_body, max_text_w * PANGO_SCALE);
    pango_layout_set_wrap(l_body, PANGO_WRAP_WORD_CHAR);
    pango_layout_set_text(l_body, text, -1);
    int bw = 0, bh = 0;
    pango_layout_get_pixel_size(l_body, &bw, &bh);

    int content_w = bw > hw + 14 ? bw : hw + 14;
    if (content_w < 120) content_w = 120;
    *out_w = content_w + PAD_X * 2;
    *out_h = hh + 5 + bh + PAD_Y * 2;

    pango_font_description_free(f_hdr);
    pango_font_description_free(f_body);
    g_object_unref(l_hdr);
    g_object_unref(l_body);
    cairo_destroy(cr);
    cairo_surface_destroy(tmp);
}

static void draw_card(cairo_t *cr, double x, double y, double w, double h,
                      bool with_tail, bool tail_right,
                      double br, double bg, double bb,
                      double ar, double ag, double ab,
                      const char *label, const char *text, int max_text_w) {
    /* Subtle shadow */
    if (with_tail)
        rounded_bubble_with_tail(cr, x + 2, y + 3, w, h, 14.0, TAIL_W, tail_right);
    else
        rounded_rect(cr, x + 2, y + 3, w, h, 14.0);
    cairo_set_source_rgba(cr, 0.0, 0.0, 0.0, 0.32);
    cairo_fill(cr);

    /* Card fill */
    if (with_tail)
        rounded_bubble_with_tail(cr, x, y, w, h, 14.0, TAIL_W, tail_right);
    else
        rounded_rect(cr, x, y, w, h, 14.0);
    cairo_set_source_rgba(cr, br, bg, bb, 0.89);
    cairo_fill_preserve(cr);

    /* Accent border */
    cairo_set_source_rgba(cr, ar, ag, ab, 0.75);
    cairo_set_line_width(cr, 1.5);
    cairo_stroke(cr);

    /* Accent dot */
    cairo_arc(cr, x + PAD_X + 4.0, y + PAD_Y + 6.5, 4.0, 0, 2.0 * M_PI);
    cairo_set_source_rgba(cr, ar, ag, ab, 0.95);
    cairo_fill(cr);

    /* Header label */
    PangoLayout *l_hdr = pango_cairo_create_layout(cr);
    PangoFontDescription *f_hdr = pango_font_description_from_string("Sans Bold 9");
    pango_layout_set_font_description(l_hdr, f_hdr);
    pango_layout_set_text(l_hdr, label, -1);
    int hw = 0, hh = 0;
    pango_layout_get_pixel_size(l_hdr, &hw, &hh);
    cairo_move_to(cr, x + PAD_X + 13.0, y + PAD_Y - 1.0);
    cairo_set_source_rgba(cr, ar, ag, ab, 0.98);
    pango_cairo_show_layout(cr, l_hdr);

    /* Body text */
    PangoLayout *l_body = pango_cairo_create_layout(cr);
    PangoFontDescription *f_body = pango_font_description_from_string("Sans 11.5");
    pango_layout_set_font_description(l_body, f_body);
    pango_layout_set_width(l_body, max_text_w * PANGO_SCALE);
    pango_layout_set_wrap(l_body, PANGO_WRAP_WORD_CHAR);
    pango_layout_set_text(l_body, text, -1);
    cairo_move_to(cr, x + PAD_X, y + PAD_Y + hh + 5.0);
    cairo_set_source_rgba(cr, 0.96, 0.96, 0.98, 0.98);
    pango_cairo_show_layout(cr, l_body);

    pango_font_description_free(f_hdr);
    pango_font_description_free(f_body);
    g_object_unref(l_hdr);
    g_object_unref(l_body);
}

static int create_shm_file(size_t size) {
    int fd = memfd_create("t3-chan-bubble", MFD_CLOEXEC);
    if (fd < 0) return -1;
    if (ftruncate(fd, (off_t)size) < 0) {
        close(fd);
        return -1;
    }
    return fd;
}

static void compute_size(App *app, int *out_w, int *out_h,
                         int *u_w, int *u_h, int *b_w, int *b_h) {
    int max_text_w = MAX_WIDTH - PAD_X * 2;
    *u_w = *u_h = *b_w = *b_h = 0;

    bool has_user = app->listening || app->user_text[0] != '\0';
    bool has_bot = app->bot_text[0] != '\0';

    if (has_user) {
        const char *lbl = app->listening ? "LISTENING" : "YOU";
        const char *txt = app->listening ? "Listening..." : app->user_text;
        measure_block(lbl, txt, max_text_w, u_w, u_h);
    }
    if (has_bot) {
        measure_block(app->bot_label, app->bot_text, max_text_w, b_w, b_h);
    }

    int card_w = (*u_w > *b_w) ? *u_w : *b_w;
    int total_h = 0;
    if (has_user) total_h += *u_h;
    if (has_bot) total_h += (has_user ? GAP_Y : 0) + *b_h;

    *out_w = card_w + TAIL_W + 10;
    *out_h = total_h + 10;
}

static void render_frame(App *app) {
    if (!app->surface || !app->configured) return;

    int w = 0, h = 0, uw = 0, uh = 0, bw = 0, bh = 0;
    compute_size(app, &w, &h, &uw, &uh, &bw, &bh);
    if (w <= 10 || h <= 10) {
        unmap_surface(app);
        return;
    }

    int left = 0, top = 0;
    bool tail_right = true;
    compute_anchor_margins(app, w, h, &left, &top, &tail_right);

    if (w != app->width || h != app->height) {
        app->width = w;
        app->height = h;
        zwlr_layer_surface_v1_set_size(app->layer_surface, (uint32_t)w, (uint32_t)h);
    }
    if (left != app->margin_left || top != app->margin_top) {
        app->margin_left = left;
        app->margin_top = top;
        zwlr_layer_surface_v1_set_margin(app->layer_surface, top, 0, 0, left);
    }
    app->tail_right = tail_right;

    int stride = w * 4;
    size_t size = (size_t)stride * (size_t)h;
    destroy_buffer(app);

    int fd = create_shm_file(size);
    if (fd < 0) return;
    void *data = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (data == MAP_FAILED) {
        close(fd);
        return;
    }

    struct wl_shm_pool *pool = wl_shm_create_pool(app->shm, fd, (int32_t)size);
    struct wl_buffer *buf = wl_shm_pool_create_buffer(pool, 0, w, h, stride, WL_SHM_FORMAT_ARGB8888);
    wl_shm_pool_destroy(pool);
    close(fd);

    app->buffer = buf;
    app->shm_data = data;
    app->shm_size = size;

    memset(data, 0, size);
    cairo_surface_t *cs = cairo_image_surface_create_for_data(
        (unsigned char *)data, CAIRO_FORMAT_ARGB32, w, h, stride);
    cairo_t *cr = cairo_create(cs);

    int max_text_w = MAX_WIDTH - PAD_X * 2;
    double cur_y = 2.0;

    bool has_user = app->listening || app->user_text[0] != '\0';
    bool has_bot = app->bot_text[0] != '\0';

    if (has_user) {
        double ux = tail_right ? (double)(w - TAIL_W - 6 - uw) : (double)(TAIL_W + 4);
        if (ux < 2.0) ux = 2.0;
        if (app->listening) {
            draw_card(cr, ux, cur_y, uw, uh, false, tail_right,
                      0.11, 0.11, 0.16,
                      1.00, 0.45, 0.56,
                      "LISTENING", "Listening...", max_text_w);
        } else {
            draw_card(cr, ux, cur_y, uw, uh, false, tail_right,
                      0.09, 0.12, 0.18,
                      0.45, 0.78, 1.00,
                      "YOU", app->user_text, max_text_w);
        }
        cur_y += uh + GAP_Y;
    }

    if (has_bot) {
        double bx = tail_right ? (double)(w - TAIL_W - 6 - bw) : (double)(TAIL_W + 4);
        if (bx < 2.0) bx = 2.0;
        draw_card(cr, bx, cur_y, bw, bh, true, tail_right,
                  0.12, 0.10, 0.17,
                  0.98, 0.62, 0.80,
                  app->bot_label, app->bot_text, max_text_w);
    }

    cairo_destroy(cr);
    cairo_surface_destroy(cs);

    struct wl_region *empty = wl_compositor_create_region(app->compositor);
    wl_surface_set_input_region(app->surface, empty);
    wl_region_destroy(empty);

    wl_surface_attach(app->surface, app->buffer, 0, 0);
    wl_surface_damage_buffer(app->surface, 0, 0, w, h);
    wl_surface_commit(app->surface);
    wl_display_flush(app->display);
}

static void update_position_only(App *app) {
    if (!app->surface || !app->configured || app->width <= 0 || app->height <= 0) return;
    int left = 0, top = 0;
    bool tail_right = app->tail_right;
    compute_anchor_margins(app, app->width, app->height, &left, &top, &tail_right);
    if (tail_right != app->tail_right) {
        render_frame(app);
        return;
    }
    if (abs(left - app->margin_left) >= 2 || abs(top - app->margin_top) >= 2) {
        app->margin_left = left;
        app->margin_top = top;
        zwlr_layer_surface_v1_set_margin(app->layer_surface, top, 0, 0, left);
        wl_surface_commit(app->surface);
        wl_display_flush(app->display);
    }
}

static void layer_configure(void *data, struct zwlr_layer_surface_v1 *ls,
                            uint32_t serial, uint32_t width, uint32_t height) {
    (void)width;
    (void)height;
    App *app = (App *)data;
    zwlr_layer_surface_v1_ack_configure(ls, serial);
    app->configured = true;
    render_frame(app);
}

static void layer_closed(void *data, struct zwlr_layer_surface_v1 *ls) {
    (void)ls;
    App *app = (App *)data;
    unmap_surface(app);
}

static const struct zwlr_layer_surface_v1_listener layer_listener = {
    .configure = layer_configure,
    .closed = layer_closed,
};

static void ensure_surface(App *app) {
    query_waifuland_pos(app);

    int w = 0, h = 0, uw = 0, uh = 0, bw = 0, bh = 0;
    compute_size(app, &w, &h, &uw, &uh, &bw, &bh);
    if (w <= 10 || h <= 10) {
        unmap_surface(app);
        return;
    }

    int left = 0, top = 0;
    bool tail_right = true;
    compute_anchor_margins(app, w, h, &left, &top, &tail_right);

    if (!app->surface) {
        app->surface = wl_compositor_create_surface(app->compositor);
        struct wl_region *empty = wl_compositor_create_region(app->compositor);
        wl_surface_set_input_region(app->surface, empty);
        wl_region_destroy(empty);

        app->layer_surface = zwlr_layer_shell_v1_get_layer_surface(
            app->layer_shell, app->surface, NULL,
            ZWLR_LAYER_SHELL_V1_LAYER_OVERLAY, "t3-chan-bubble");
        zwlr_layer_surface_v1_set_anchor(
            app->layer_surface,
            ZWLR_LAYER_SURFACE_V1_ANCHOR_TOP | ZWLR_LAYER_SURFACE_V1_ANCHOR_LEFT);
        zwlr_layer_surface_v1_set_margin(app->layer_surface, top, 0, 0, left);
        zwlr_layer_surface_v1_set_keyboard_interactivity(
            app->layer_surface, ZWLR_LAYER_SURFACE_V1_KEYBOARD_INTERACTIVITY_NONE);
        zwlr_layer_surface_v1_set_exclusive_zone(app->layer_surface, -1);
        zwlr_layer_surface_v1_set_size(app->layer_surface, (uint32_t)w, (uint32_t)h);
        zwlr_layer_surface_v1_add_listener(app->layer_surface, &layer_listener, app);

        app->width = w;
        app->height = h;
        app->margin_left = left;
        app->margin_top = top;
        app->tail_right = tail_right;
        app->visible = true;
        app->configured = false;
        wl_surface_commit(app->surface);
        wl_display_flush(app->display);
    } else if (app->configured) {
        render_frame(app);
    }
}

static void trim_text(char *dst, size_t dst_sz, const char *src, size_t max_chars) {
    while (*src == ' ' || *src == '\t') src++;
    size_t len = strlen(src);
    while (len > 0 && (src[len - 1] == '\n' || src[len - 1] == '\r' || src[len - 1] == ' '))
        len--;
    if (len >= dst_sz) len = dst_sz - 1;
    memcpy(dst, src, len);
    dst[len] = '\0';

    if (len > max_chars) {
        size_t cut = max_chars;
        while (cut > 0 && ((unsigned char)dst[cut] & 0xC0) == 0x80) cut--;
        if (cut + 4 < dst_sz) {
            memcpy(dst + cut, "...", 4);
        } else {
            dst[cut] = '\0';
        }
    }
}

static void set_bot_label(App *app, const char *name) {
    char tmp[MAX_LABEL];
    trim_text(tmp, sizeof(tmp), name, MAX_LABEL - 1);
    if (!tmp[0]) return;
    for (size_t i = 0; tmp[i]; i++) {
        app->bot_label[i] = (char)toupper((unsigned char)tmp[i]);
    }
    app->bot_label[strlen(tmp)] = '\0';
}

static void handle_command(App *app, const char *line) {
    if (strncmp(line, "HIDE", 4) == 0) {
        app->listening = false;
        app->user_text[0] = '\0';
        app->bot_text[0] = '\0';
        unmap_surface(app);
    } else if (strncmp(line, "LISTEN", 6) == 0) {
        app->listening = true;
        app->user_text[0] = '\0';
        app->bot_text[0] = '\0';
        ensure_surface(app);
    } else if (strncmp(line, "USER ", 5) == 0) {
        app->listening = false;
        trim_text(app->user_text, sizeof(app->user_text), line + 5, 220);
        app->bot_text[0] = '\0';
        ensure_surface(app);
    } else if (strncmp(line, "BOT ", 4) == 0) {
        app->listening = false;
        trim_text(app->bot_text, sizeof(app->bot_text), line + 4, 340);
        ensure_surface(app);
    } else if (strncmp(line, "NAME ", 5) == 0) {
        set_bot_label(app, line + 5);
        if (app->visible && app->configured) render_frame(app);
    } else if (strncmp(line, "CLEAR_USER", 10) == 0) {
        app->listening = false;
        app->user_text[0] = '\0';
        ensure_surface(app);
    }
}

static void output_geometry(void *data, struct wl_output *out, int32_t x, int32_t y,
                            int32_t pw, int32_t ph, int32_t sub, const char *make,
                            const char *model, int32_t tf) {
    (void)data; (void)out; (void)x; (void)y; (void)pw; (void)ph;
    (void)sub; (void)make; (void)model; (void)tf;
}

static void output_mode(void *data, struct wl_output *out, uint32_t flags,
                        int32_t width, int32_t height, int32_t refresh) {
    (void)out; (void)refresh;
    App *app = (App *)data;
    if (flags & WL_OUTPUT_MODE_CURRENT) {
        if (width > 0 && height > 0) {
            app->out_w = width;
            app->out_h = height;
        }
    }
}

static void output_done(void *data, struct wl_output *out) { (void)data; (void)out; }
static void output_scale(void *data, struct wl_output *out, int32_t factor) {
    (void)out;
    App *app = (App *)data;
    if (factor > 0) app->out_scale = factor;
}
static void output_name(void *data, struct wl_output *out, const char *name) { (void)data; (void)out; (void)name; }
static void output_desc(void *data, struct wl_output *out, const char *desc) { (void)data; (void)out; (void)desc; }

static const struct wl_output_listener output_listener = {
    .geometry = output_geometry,
    .mode = output_mode,
    .done = output_done,
    .scale = output_scale,
    .name = output_name,
    .description = output_desc,
};

static void registry_global(void *data, struct wl_registry *reg,
                            uint32_t name, const char *iface, uint32_t version) {
    App *app = (App *)data;
    if (strcmp(iface, wl_compositor_interface.name) == 0) {
        app->compositor = wl_registry_bind(reg, name, &wl_compositor_interface, version < 4 ? version : 4);
    } else if (strcmp(iface, wl_shm_interface.name) == 0) {
        app->shm = wl_registry_bind(reg, name, &wl_shm_interface, 1);
    } else if (strcmp(iface, zwlr_layer_shell_v1_interface.name) == 0) {
        app->layer_shell = wl_registry_bind(reg, name, &zwlr_layer_shell_v1_interface, version < 2 ? version : 2);
    } else if (strcmp(iface, wl_output_interface.name) == 0 && !app->output) {
        app->output = wl_registry_bind(reg, name, &wl_output_interface, version < 4 ? version : 4);
        wl_output_add_listener(app->output, &output_listener, app);
    }
}

static void registry_remove(void *data, struct wl_registry *reg, uint32_t name) {
    (void)data; (void)reg; (void)name;
}

static const struct wl_registry_listener registry_listener = {
    .global = registry_global,
    .global_remove = registry_remove,
};

int main(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "-h") == 0 || strcmp(argv[i], "--help") == 0) {
            printf("Usage: t3-chan-bubble\nWayland wlr-layer-shell speech bubble overlay daemon for t3-chan.\n");
            return 0;
        }
        if (strcmp(argv[i], "-v") == 0 || strcmp(argv[i], "--version") == 0) {
            printf("t3-chan-bubble 1.0.0\n");
            return 0;
        }
    }
    signal(SIGINT, on_sig);
    signal(SIGTERM, on_sig);
    signal(SIGPIPE, SIG_IGN);

    App app;
    memset(&app, 0, sizeof(app));
    app.out_w = 1920;
    app.out_h = 1080;
    app.out_scale = 1;
    const char *env_name = getenv("T3_CHAN_NAME");
    set_bot_label(&app, (env_name && *env_name) ? env_name : "T3-CHAN");

    const char *runtime = getenv("XDG_RUNTIME_DIR");
    const char *rt = (runtime && *runtime) ? runtime : "/tmp";
    snprintf(app.waifu_sock, sizeof(app.waifu_sock), "%s/waifuland.sock", rt);

    app.display = wl_display_connect(NULL);
    if (!app.display) {
        fprintf(stderr, "[t3-chan-bubble] Cannot connect to Wayland display\n");
        return 1;
    }

    app.registry = wl_display_get_registry(app.display);
    wl_registry_add_listener(app.registry, &registry_listener, &app);
    wl_display_roundtrip(app.display);
    wl_display_roundtrip(app.display);

    if (!app.compositor || !app.shm || !app.layer_shell) {
        fprintf(stderr, "[t3-chan-bubble] Missing required Wayland globals (compositor needs wlr-layer-shell)\n");
        return 1;
    }

    char sock_path[108];
    const char *env_sock = getenv("T3_CHAN_BUBBLE_SOCK");
    if (env_sock && *env_sock) {
        snprintf(sock_path, sizeof(sock_path), "%s", env_sock);
    } else {
        snprintf(sock_path, sizeof(sock_path), "%s/t3-chan-bubble.sock", rt);
    }
    unlink(sock_path);

    int srv = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (srv < 0) {
        perror("socket");
        return 1;
    }
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    snprintf(addr.sun_path, sizeof(addr.sun_path), "%s", sock_path);
    if (bind(srv, (struct sockaddr *)&addr, sizeof(addr)) < 0 || listen(srv, 16) < 0) {
        perror("bind/listen");
        close(srv);
        return 1;
    }

    fprintf(stderr, "[t3-chan-bubble] Listening on %s (output %dx%d scale %d)\n",
            sock_path, app.out_w, app.out_h, app.out_scale);

    int wl_fd = wl_display_get_fd(app.display);
    while (!g_quit) {
        while (wl_display_prepare_read(app.display) != 0) {
            wl_display_dispatch_pending(app.display);
        }
        wl_display_flush(app.display);

        struct pollfd fds[2];
        fds[0].fd = wl_fd;
        fds[0].events = POLLIN;
        fds[1].fd = srv;
        fds[1].events = POLLIN;

        /* When visible, poll at 20Hz to smoothly follow character drags; when hidden, sleep indefinitely */
        int timeout_ms = app.visible ? 50 : -1;
        int ret = poll(fds, 2, timeout_ms);
        if (ret < 0) {
            wl_display_cancel_read(app.display);
            if (errno == EINTR) continue;
            break;
        }

        if (fds[0].revents & POLLIN) {
            wl_display_read_events(app.display);
            wl_display_dispatch_pending(app.display);
        } else {
            wl_display_cancel_read(app.display);
        }
        if (fds[0].revents & (POLLERR | POLLHUP)) {
            break;
        }

        if (fds[1].revents & POLLIN) {
            for (;;) {
                int cfd = accept4(srv, NULL, NULL, SOCK_CLOEXEC);
                if (cfd < 0) break;
                char buf[MAX_TEXT + 64];
                ssize_t n = 0;
                ssize_t r;
                while (n < (ssize_t)sizeof(buf) - 1 &&
                       (r = read(cfd, buf + n, sizeof(buf) - 1 - (size_t)n)) > 0) {
                    n += r;
                    if (memchr(buf, '\n', (size_t)n)) break;
                }
                close(cfd);
                if (n > 0) {
                    buf[n] = '\0';
                    char *saveptr = NULL;
                    char *line = strtok_r(buf, "\n", &saveptr);
                    while (line) {
                        handle_command(&app, line);
                        line = strtok_r(NULL, "\n", &saveptr);
                    }
                }
            }
        }

        /* Follow Waifuland character position live while bubble is visible */
        if (app.visible && app.configured) {
            if (query_waifuland_pos(&app)) {
                update_position_only(&app);
            }
        }
    }

    unmap_surface(&app);
    close(srv);
    unlink(sock_path);
    wl_display_disconnect(app.display);
    return 0;
}
