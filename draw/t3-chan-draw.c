#define _GNU_SOURCE
#include <cairo/cairo.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/input-event-codes.h>
#include <math.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>
#include <wayland-cursor.h>

#include "xdg-shell-client-protocol.h"
#include "wlr-layer-shell-unstable-v1-client-protocol.h"

#define MAX_CMD 8192
#define TILE_SIZE 20
#define MAX_GROUPS 32
#define MAX_MENU_ITEMS 360
#define MAX_MODELS 320
#define MENU_MAX_HEIGHT 460
#define MENU_SCROLLBAR_W 5
#define MENU_SCROLLBAR_PAD 5

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

typedef enum {
    SRC_NONE = 0,
    SRC_PNG,
    SRC_RAW_BGRA,
} SourceKind;

typedef enum {
    ACT_NONE = 0,
    ACT_HIDE,
    ACT_SHOW,
    ACT_DELETE_GROUP,
    ACT_DELETE_ALL,
    ACT_MODELS_MENU,
    ACT_SET_MODEL,
    ACT_MENU_BACK,
    ACT_HEADER,
} MenuAction;

typedef struct {
    int x1, y1, x2, y2;
    char name[64];
} GroupRegion;

typedef struct {
    MenuAction action;
    char label[96];
    char target_group[64];
    char provider[48];
    char model[80];
    bool destructive;
    int y;
    int h;
} MenuItem;

typedef struct {
    struct wl_display *display;
    struct wl_registry *registry;
    struct wl_compositor *compositor;
    struct wl_shm *shm;
    struct zwlr_layer_shell_v1 *layer_shell;
    struct wl_output *output;
    struct wl_seat *seat;
    struct wl_pointer *pointer;

    struct wl_cursor_theme *cursor_theme;
    struct wl_surface *cursor_surface;
    struct wl_cursor *cursor_default;
    struct wl_cursor *cursor_pointer;
    uint32_t pointer_enter_serial;
    int active_cursor; /* -1 = unset, 0 = default, 1 = pointer */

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
    bool visible;
    bool configured;

    SourceKind src_kind;
    char src_path[1024];
    int raw_w;
    int raw_h;
    bool src_dirty;

    unsigned char *base_pixels;
    int base_w;
    int base_h;
    bool has_base;

    uint8_t *hit_tiles;
    int tile_cols;
    int tile_rows;

    GroupRegion groups[MAX_GROUPS];
    int group_count;
    int groups_ref_w;
    int groups_ref_h;

    bool pointer_in;
    double pointer_x;
    double pointer_y;

    bool hidden_by_user;
    bool menu_open;
    bool menu_models;
    double menu_origin_x;
    double menu_origin_y;
    int menu_x;
    int menu_y;
    int menu_w;
    int menu_h;
    int menu_pinned_count;
    int menu_scroll_top;
    int menu_scroll_h;
    int menu_scroll_y;
    int menu_max_scroll;
    int axis_discrete;
    MenuItem menu_items[MAX_MENU_ITEMS];
    int menu_count;
    int menu_hover;
    char models_overlay[65536];
    char current_model_key[128];
    char current_model_label[96];

    int pill_x;
    int pill_y;
    int pill_w;
    int pill_h;
    int pill_close_x;
    int pill_hover; /* 0 = none, 1 = show body, 2 = delete X */

    char runtime_dir[256];
    char control_sock[108];
} App;

static volatile sig_atomic_t g_quit = 0;

static void on_sig(int sig) {
    (void)sig;
    g_quit = 1;
}

/* ── Control daemon & TTL helpers ──────────────────────────────────────── */

typedef struct {
    char sock_path[108];
    char payload[512];
} NotifyTask;

static void *notify_worker(void *arg) {
    NotifyTask *task = (NotifyTask *)arg;
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd >= 0) {
        struct timeval tv = { .tv_sec = 1, .tv_usec = 0 };
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
        struct sockaddr_un addr;
        memset(&addr, 0, sizeof(addr));
        addr.sun_family = AF_UNIX;
        snprintf(addr.sun_path, sizeof(addr.sun_path), "%s", task->sock_path);
        if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) == 0) {
            size_t len = strlen(task->payload);
            ssize_t w = write(fd, task->payload, len);
            (void)w;
            char reply[256];
            ssize_t r = read(fd, reply, sizeof(reply) - 1);
            (void)r;
        }
        close(fd);
    }
    free(task);
    return NULL;
}

static void notify_control_async(App *app, const char *json_line) {
    if (!app->control_sock[0]) return;
    struct stat st;
    if (stat(app->control_sock, &st) != 0) return;

    NotifyTask *task = (NotifyTask *)calloc(1, sizeof(NotifyTask));
    if (!task) return;
    snprintf(task->sock_path, sizeof(task->sock_path), "%s", app->control_sock);
    snprintf(task->payload, sizeof(task->payload), "%s\n", json_line);

    pthread_t th;
    pthread_attr_t attr;
    pthread_attr_init(&attr);
    pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);
    if (pthread_create(&th, &attr, notify_worker, task) != 0) {
        free(task);
    }
    pthread_attr_destroy(&attr);
}

static bool json_string_after(const char *json, const char *key, char *dst, size_t dst_sz) {
    char pat[80];
    snprintf(pat, sizeof(pat), "\"%s\"", key);
    const char *p = strstr(json, pat);
    if (!p) return false;
    p += strlen(pat);
    while (*p == ' ' || *p == '\t' || *p == ':') p++;
    if (*p != '"') return false;
    p++;
    size_t j = 0;
    while (*p && *p != '"' && j + 1 < dst_sz) {
        if (*p == '\\' && p[1]) p++;
        dst[j++] = *p++;
    }
    dst[j] = '\0';
    return j > 0;
}

static bool control_rpc(App *app, const char *json_line, char *reply, size_t reply_sz) {
    if (!app->control_sock[0] || !reply || reply_sz < 2) return false;
    struct stat st;
    if (stat(app->control_sock, &st) != 0) return false;

    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return false;
    struct timeval tv = { .tv_sec = 1, .tv_usec = 0 };
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    snprintf(addr.sun_path, sizeof(addr.sun_path), "%s", app->control_sock);
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        close(fd);
        return false;
    }

    char payload[256];
    snprintf(payload, sizeof(payload), "%s\n", json_line);
    if (write(fd, payload, strlen(payload)) < 0) {
        close(fd);
        return false;
    }

    size_t got = 0;
    while (got + 1 < reply_sz) {
        ssize_t n = read(fd, reply + got, reply_sz - 1 - got);
        if (n <= 0) break;
        got += (size_t)n;
        if (got > 0 && reply[got - 1] == '\n') break;
    }
    close(fd);
    reply[got] = '\0';
    return got > 0;
}

static void hide_speech_bubbles(App *app) {
    char sock_path[320];
    snprintf(sock_path, sizeof(sock_path), "%s/t3-chan-bubble.sock", app->runtime_dir);
    struct stat st;
    if (stat(sock_path, &st) != 0) return;

    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return;
    struct timeval tv = { .tv_sec = 0, .tv_usec = 200000 };
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    if (strlen(sock_path) >= sizeof(addr.sun_path)) {
        close(fd);
        return;
    }
    memcpy(addr.sun_path, sock_path, strlen(sock_path) + 1);
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) == 0) {
        ssize_t w = write(fd, "HIDE\n", 5);
        (void)w;
    }
    close(fd);
}

static void fetch_models(App *app) {
    char reply[65536];
    if (!control_rpc(app, "{\"op\":\"list_models\",\"format\":\"overlay\"}", reply, sizeof(reply))) return;
    json_string_after(reply, "overlay", app->models_overlay, sizeof(app->models_overlay));
    const char *cur = strstr(reply, "\"current\"");
    if (cur) {
        json_string_after(cur, "key", app->current_model_key, sizeof(app->current_model_key));
        json_string_after(cur, "label", app->current_model_label, sizeof(app->current_model_label));
    }
}

static void json_escape(const char *src, char *dst, size_t dst_sz) {
    size_t j = 0;
    for (size_t i = 0; src[i] && j + 2 < dst_sz; i++) {
        unsigned char c = (unsigned char)src[i];
        if (c == '"' || c == '\\') {
            dst[j++] = '\\';
            dst[j++] = (char)c;
        } else if (c >= 0x20) {
            dst[j++] = (char)c;
        }
    }
    dst[j] = '\0';
}

static void bump_explain_clear_gen(App *app) {
    char dir_path[320];
    char gen_path[384];
    snprintf(dir_path, sizeof(dir_path), "%s/t3-chan", app->runtime_dir);
    mkdir(dir_path, 0700);
    snprintf(gen_path, sizeof(gen_path), "%s/explain_clear_gen", dir_path);
    int fd = open(gen_path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
    if (fd >= 0) {
        struct timespec ts;
        clock_gettime(CLOCK_REALTIME, &ts);
        char tok[96];
        int n = snprintf(tok, sizeof(tok), "%lld%09ld-%d",
                         (long long)ts.tv_sec, ts.tv_nsec, (int)getpid());
        if (n > 0) {
            ssize_t w = write(fd, tok, (size_t)n);
            (void)w;
        }
        close(fd);
    }
}

static void stop_active_explain_sequence(App *app) {
    char pid_path[384];
    snprintf(pid_path, sizeof(pid_path), "%s/t3-chan/explain.pid", app->runtime_dir);
    int fd = open(pid_path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return;
    char buf[64];
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0) return;
    buf[n] = '\0';
    long pid = strtol(buf, NULL, 10);
    if (pid > 1 && (pid_t)pid != getpid()) {
        kill((pid_t)pid, SIGTERM);
    }
}

/* ── SHM & Surface Lifecycle ───────────────────────────────────────────── */

static int create_shm_file(size_t size) {
    int fd = memfd_create("t3-chan-draw-shm", MFD_CLOEXEC);
    if (fd < 0) return -1;
    if (ftruncate(fd, (off_t)size) < 0) {
        close(fd);
        return -1;
    }
    return fd;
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

static void free_base_cache(App *app) {
    free(app->base_pixels);
    app->base_pixels = NULL;
    app->base_w = 0;
    app->base_h = 0;
    app->has_base = false;
    free(app->hit_tiles);
    app->hit_tiles = NULL;
    app->tile_cols = 0;
    app->tile_rows = 0;
}

static void unmap_surface(App *app) {
    destroy_buffer(app);
    if (app->layer_surface) {
        zwlr_layer_surface_v1_destroy(app->layer_surface);
        app->layer_surface = NULL;
    }
    if (app->surface) {
        wl_surface_destroy(app->surface);
        app->surface = NULL;
    }
    app->visible = false;
    app->configured = false;
    app->pointer_in = false;
    app->menu_open = false;
    app->menu_hover = -1;
    app->pill_hover = 0;
    app->active_cursor = -1;
    if (app->display) wl_display_flush(app->display);
}

static void get_logical_size(App *app, int *out_w, int *out_h) {
    int scale = app->out_scale > 0 ? app->out_scale : 1;
    int w = app->width > 0 ? app->width : (app->out_w / scale);
    int h = app->height > 0 ? app->height : (app->out_h / scale);
    if (w <= 0) w = 1920;
    if (h <= 0) h = 1080;
    *out_w = w;
    *out_h = h;
}

/* ── Cursor Management ─────────────────────────────────────────────────── */

static void ensure_cursors(App *app) {
    if (app->cursor_theme || !app->shm || !app->compositor) return;
    const char *theme_name = getenv("XCURSOR_THEME");
    int size = 24;
    const char *sz_env = getenv("XCURSOR_SIZE");
    if (sz_env && *sz_env) {
        int v = atoi(sz_env);
        if (v >= 12 && v <= 64) size = v;
    }
    app->cursor_theme = wl_cursor_theme_load(theme_name && *theme_name ? theme_name : NULL, size, app->shm);
    if (!app->cursor_theme) {
        app->cursor_theme = wl_cursor_theme_load(NULL, 24, app->shm);
    }
    if (!app->cursor_theme) return;

    app->cursor_default = wl_cursor_theme_get_cursor(app->cursor_theme, "left_ptr");
    if (!app->cursor_default)
        app->cursor_default = wl_cursor_theme_get_cursor(app->cursor_theme, "default");
    app->cursor_pointer = wl_cursor_theme_get_cursor(app->cursor_theme, "hand2");
    if (!app->cursor_pointer)
        app->cursor_pointer = wl_cursor_theme_get_cursor(app->cursor_theme, "pointer");
    if (!app->cursor_pointer)
        app->cursor_pointer = app->cursor_default;
    if (!app->cursor_surface)
        app->cursor_surface = wl_compositor_create_surface(app->compositor);
}

static void update_cursor(App *app, int kind) {
    if (!app->pointer || !app->pointer_in) return;
    if (app->active_cursor == kind) return;
    ensure_cursors(app);
    struct wl_cursor *cur = (kind == 1) ? app->cursor_pointer : app->cursor_default;
    if (!cur || cur->image_count == 0 || !app->cursor_surface) return;

    struct wl_cursor_image *img = cur->images[0];
    struct wl_buffer *buf = wl_cursor_image_get_buffer(img);
    if (!buf) return;
    wl_pointer_set_cursor(app->pointer, app->pointer_enter_serial,
                          app->cursor_surface, (int32_t)img->hotspot_x, (int32_t)img->hotspot_y);
    wl_surface_attach(app->cursor_surface, buf, 0, 0);
    wl_surface_damage(app->cursor_surface, 0, 0, (int32_t)img->width, (int32_t)img->height);
    wl_surface_commit(app->cursor_surface);
    app->active_cursor = kind;
}

/* ── Base Image Loader & Pixel-Fitted Hit Tile Mask ────────────────────── */

static void recompute_hit_tiles(App *app) {
    free(app->hit_tiles);
    app->hit_tiles = NULL;
    app->tile_cols = 0;
    app->tile_rows = 0;
    if (!app->base_pixels || app->base_w <= 0 || app->base_h <= 0) return;

    int w = app->base_w;
    int h = app->base_h;
    int cols = (w + TILE_SIZE - 1) / TILE_SIZE;
    int rows = (h + TILE_SIZE - 1) / TILE_SIZE;
    size_t count = (size_t)cols * (size_t)rows;
    uint8_t *raw = (uint8_t *)calloc(count, 1);
    uint8_t *dilated = (uint8_t *)calloc(count, 1);
    if (!raw || !dilated) {
        free(raw);
        free(dilated);
        return;
    }

    const unsigned char *px = app->base_pixels;
    size_t stride = (size_t)w * 4;
    for (int y = 0; y < h; y += 2) {
        int ty = y / TILE_SIZE;
        const unsigned char *row = px + (size_t)y * stride;
        uint8_t *trow = raw + (size_t)ty * (size_t)cols;
        for (int x = 0; x < w; x += 2) {
            if (row[x * 4 + 3] >= 10) {
                trow[x / TILE_SIZE] = 1;
            }
        }
    }

    /* Dilate by 1 tile (20px padding around strokes so thin lines & text are effortless to right-click) */
    for (int ty = 0; ty < rows; ty++) {
        for (int tx = 0; tx < cols; tx++) {
            if (!raw[ty * cols + tx]) continue;
            int y0 = ty > 0 ? ty - 1 : 0;
            int y1 = ty + 1 < rows ? ty + 1 : rows - 1;
            int x0 = tx > 0 ? tx - 1 : 0;
            int x1 = tx + 1 < cols ? tx + 1 : cols - 1;
            for (int ny = y0; ny <= y1; ny++) {
                memset(dilated + ny * cols + x0, 1, (size_t)(x1 - x0 + 1));
            }
        }
    }

    free(raw);
    app->hit_tiles = dilated;
    app->tile_cols = cols;
    app->tile_rows = rows;
}

static bool load_base_pixels(App *app, int w, int h) {
    if (app->src_kind == SRC_NONE || !app->src_path[0]) return false;

    size_t stride = (size_t)w * 4;
    size_t size = stride * (size_t)h;
    unsigned char *buf = (unsigned char *)calloc(1, size);
    if (!buf) return false;

    bool loaded = false;
    if (app->src_kind == SRC_RAW_BGRA && app->raw_w == w && app->raw_h == h) {
        int sfd = open(app->src_path, O_RDONLY | O_CLOEXEC);
        if (sfd >= 0) {
            size_t got = 0;
            while (got < size) {
                ssize_t r = read(sfd, buf + got, size - got);
                if (r <= 0) break;
                got += (size_t)r;
            }
            close(sfd);
            loaded = (got == size);
        }
    } else if (app->src_kind == SRC_RAW_BGRA && app->raw_w > 0 && app->raw_h > 0) {
        size_t src_size = (size_t)app->raw_w * (size_t)app->raw_h * 4;
        int sfd = open(app->src_path, O_RDONLY | O_CLOEXEC);
        if (sfd >= 0) {
            unsigned char *src_buf = (unsigned char *)malloc(src_size);
            if (src_buf) {
                size_t got = 0;
                while (got < src_size) {
                    ssize_t r = read(sfd, src_buf + got, src_size - got);
                    if (r <= 0) break;
                    got += (size_t)r;
                }
                if (got == src_size) {
                    cairo_surface_t *src_cs = cairo_image_surface_create_for_data(
                        src_buf, CAIRO_FORMAT_ARGB32, app->raw_w, app->raw_h, app->raw_w * 4);
                    cairo_surface_t *dst_cs = cairo_image_surface_create_for_data(
                        buf, CAIRO_FORMAT_ARGB32, w, h, (int)stride);
                    cairo_t *cr = cairo_create(dst_cs);
                    cairo_set_operator(cr, CAIRO_OPERATOR_SOURCE);
                    cairo_scale(cr, (double)w / (double)app->raw_w, (double)h / (double)app->raw_h);
                    cairo_set_source_surface(cr, src_cs, 0, 0);
                    cairo_paint(cr);
                    cairo_destroy(cr);
                    cairo_surface_destroy(dst_cs);
                    cairo_surface_destroy(src_cs);
                    loaded = true;
                }
                free(src_buf);
            }
            close(sfd);
        }
    } else if (app->src_kind == SRC_PNG) {
        cairo_surface_t *png = cairo_image_surface_create_from_png(app->src_path);
        if (png && cairo_surface_status(png) == CAIRO_STATUS_SUCCESS) {
            int pw = cairo_image_surface_get_width(png);
            int ph = cairo_image_surface_get_height(png);
            if (pw > 0 && ph > 0) {
                cairo_surface_t *dst_cs = cairo_image_surface_create_for_data(
                    buf, CAIRO_FORMAT_ARGB32, w, h, (int)stride);
                cairo_t *cr = cairo_create(dst_cs);
                cairo_set_operator(cr, CAIRO_OPERATOR_SOURCE);
                if (pw != w || ph != h) {
                    cairo_scale(cr, (double)w / (double)pw, (double)h / (double)ph);
                }
                cairo_set_source_surface(cr, png, 0, 0);
                cairo_paint(cr);
                cairo_destroy(cr);
                cairo_surface_destroy(dst_cs);
                loaded = true;
            }
        }
        if (png) cairo_surface_destroy(png);
    }

    if (!loaded) {
        free(buf);
        return false;
    }

    free(app->base_pixels);
    app->base_pixels = buf;
    app->base_w = w;
    app->base_h = h;
    app->has_base = true;
    app->src_dirty = false;
    recompute_hit_tiles(app);
    return true;
}

/* ── Cairo Vector Drawing for Restore Pill & Right-Click Context Menu ─── */

static void cairo_rounded_rect(cairo_t *cr, double x, double y, double w, double h, double r) {
    if (r > w * 0.5) r = w * 0.5;
    if (r > h * 0.5) r = h * 0.5;
    cairo_new_sub_path(cr);
    cairo_arc(cr, x + w - r, y + r, r, -M_PI * 0.5, 0.0);
    cairo_arc(cr, x + w - r, y + h - r, r, 0.0, M_PI * 0.5);
    cairo_arc(cr, x + r, y + h - r, r, M_PI * 0.5, M_PI);
    cairo_arc(cr, x + r, y + r, r, M_PI, M_PI * 1.5);
    cairo_close_path(cr);
}

static void draw_eye_icon(cairo_t *cr, double cx, double cy, bool slashed) {
    cairo_save(cr);
    cairo_set_line_width(cr, 1.6);
    cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
    cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);

    /* Upper and lower eye arcs */
    cairo_move_to(cr, cx - 7.5, cy);
    cairo_curve_to(cr, cx - 4.0, cy - 5.2, cx + 4.0, cy - 5.2, cx + 7.5, cy);
    cairo_curve_to(cr, cx + 4.0, cy + 5.2, cx - 4.0, cy + 5.2, cx - 7.5, cy);
    cairo_stroke(cr);

    /* Pupil */
    cairo_arc(cr, cx, cy, 2.2, 0, M_PI * 2.0);
    cairo_fill(cr);

    if (slashed) {
        cairo_set_line_width(cr, 1.8);
        cairo_move_to(cr, cx - 6.5, cy + 6.0);
        cairo_line_to(cr, cx + 6.5, cy - 6.0);
        cairo_stroke(cr);
    }
    cairo_restore(cr);
}

static void draw_trash_icon(cairo_t *cr, double cx, double cy) {
    cairo_save(cr);
    cairo_set_line_width(cr, 1.55);
    cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
    cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);

    /* Lid */
    cairo_move_to(cr, cx - 6.0, cy - 4.2);
    cairo_line_to(cr, cx + 6.0, cy - 4.2);
    cairo_move_to(cr, cx - 2.3, cy - 4.2);
    cairo_line_to(cr, cx - 2.3, cy - 6.2);
    cairo_line_to(cr, cx + 2.3, cy - 6.2);
    cairo_line_to(cr, cx + 2.3, cy - 4.2);
    cairo_stroke(cr);

    /* Can body */
    cairo_move_to(cr, cx - 4.6, cy - 3.6);
    cairo_line_to(cr, cx - 3.8, cy + 5.6);
    cairo_line_to(cr, cx + 3.8, cy + 5.6);
    cairo_line_to(cr, cx + 4.6, cy - 3.6);
    cairo_stroke(cr);

    /* Inner lines */
    cairo_set_line_width(cr, 1.25);
    cairo_move_to(cr, cx - 1.5, cy - 1.2);
    cairo_line_to(cr, cx - 1.3, cy + 3.4);
    cairo_move_to(cr, cx + 1.5, cy - 1.2);
    cairo_line_to(cr, cx + 1.3, cy + 3.4);
    cairo_stroke(cr);
    cairo_restore(cr);
}

static void draw_model_icon(cairo_t *cr, double cx, double cy) {
    cairo_save(cr);
    cairo_set_line_width(cr, 1.55);
    cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
    cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);
    cairo_move_to(cr, cx, cy - 6.2);
    cairo_line_to(cr, cx + 5.4, cy);
    cairo_line_to(cr, cx, cy + 6.2);
    cairo_line_to(cr, cx - 5.4, cy);
    cairo_close_path(cr);
    cairo_stroke(cr);
    cairo_arc(cr, cx, cy, 1.7, 0, M_PI * 2.0);
    cairo_fill(cr);
    cairo_restore(cr);
}

static void draw_back_icon(cairo_t *cr, double cx, double cy) {
    cairo_save(cr);
    cairo_set_line_width(cr, 1.7);
    cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
    cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);
    cairo_move_to(cr, cx + 3.4, cy - 5.2);
    cairo_line_to(cr, cx - 4.2, cy);
    cairo_line_to(cr, cx + 3.4, cy + 5.2);
    cairo_stroke(cr);
    cairo_restore(cr);
}

static void draw_check_icon(cairo_t *cr, double cx, double cy) {
    cairo_save(cr);
    cairo_set_line_width(cr, 1.8);
    cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
    cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);
    cairo_move_to(cr, cx - 4.2, cy + 0.4);
    cairo_line_to(cr, cx - 1.2, cy + 3.6);
    cairo_line_to(cr, cx + 4.8, cy - 3.4);
    cairo_stroke(cr);
    cairo_restore(cr);
}

static void draw_close_x(cairo_t *cr, double cx, double cy, double r) {
    cairo_save(cr);
    cairo_set_line_width(cr, 1.7);
    cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
    cairo_move_to(cr, cx - r, cy - r);
    cairo_line_to(cr, cx + r, cy + r);
    cairo_move_to(cr, cx + r, cy - r);
    cairo_line_to(cr, cx - r, cy + r);
    cairo_stroke(cr);
    cairo_restore(cr);
}

static void layout_hidden_pill(App *app, int w) {
    app->pill_w = 248;
    app->pill_h = 34;
    app->pill_x = (w - app->pill_w) / 2;
    if (app->pill_x < 10) app->pill_x = 10;
    app->pill_y = 14;
    app->pill_close_x = app->pill_x + app->pill_w - 34;
}

static void draw_hidden_pill(App *app, cairo_t *cr, int w) {
    layout_hidden_pill(app, w);
    double x = (double)app->pill_x;
    double y = (double)app->pill_y;
    double pw = (double)app->pill_w;
    double ph = (double)app->pill_h;
    double rad = ph * 0.5;

    cairo_save(cr);
    /* Drop shadow */
    cairo_rounded_rect(cr, x + 1, y + 3, pw, ph, rad);
    cairo_set_source_rgba(cr, 0.0, 0.0, 0.0, 0.36);
    cairo_fill(cr);

    /* Dark glass capsule */
    cairo_rounded_rect(cr, x, y, pw, ph, rad);
    cairo_set_source_rgba(cr, 0.075, 0.090, 0.145, 0.90);
    cairo_fill_preserve(cr);
    cairo_set_line_width(cr, 1.0);
    cairo_set_source_rgba(cr, 0.655, 0.545, 0.980, 0.40);
    cairo_stroke(cr);

    /* Hover highlight on Show region */
    if (app->pill_hover == 1) {
        cairo_rounded_rect(cr, x + 2, y + 2, (double)(app->pill_close_x - app->pill_x - 3), ph - 4, rad - 2);
        cairo_set_source_rgba(cr, 0.545, 0.361, 0.965, 0.24);
        cairo_fill(cr);
    } else if (app->pill_hover == 2) {
        cairo_rounded_rect(cr, (double)app->pill_close_x + 2, y + 2, 30, ph - 4, rad - 2);
        cairo_set_source_rgba(cr, 0.957, 0.247, 0.369, 0.28);
        cairo_fill(cr);
    }

    /* Open-eye icon */
    cairo_set_source_rgba(cr, 0.769, 0.710, 0.992, 0.95);
    draw_eye_icon(cr, x + 21, y + ph * 0.5, false);

    /* Label */
    cairo_select_font_face(cr, "Sans", CAIRO_FONT_SLANT_NORMAL, CAIRO_FONT_WEIGHT_NORMAL);
    cairo_set_font_size(cr, 12.5);
    cairo_set_source_rgba(cr, 0.945, 0.961, 0.976, 0.94);
    cairo_move_to(cr, x + 36, y + 21.5);
    cairo_show_text(cr, "Explanation hidden");

    /* Small "Show" chip */
    cairo_rounded_rect(cr, x + 160, y + 7, 46, ph - 14, 8);
    if (app->pill_hover == 1) {
        cairo_set_source_rgba(cr, 0.545, 0.361, 0.965, 0.60);
    } else {
        cairo_set_source_rgba(cr, 0.545, 0.361, 0.965, 0.32);
    }
    cairo_fill(cr);
    cairo_select_font_face(cr, "Sans", CAIRO_FONT_SLANT_NORMAL, CAIRO_FONT_WEIGHT_BOLD);
    cairo_set_font_size(cr, 11.5);
    cairo_set_source_rgba(cr, 0.980, 0.985, 1.0, 0.98);
    cairo_move_to(cr, x + 168.5, y + 21.0);
    cairo_show_text(cr, "Show");

    /* Divider */
    cairo_set_line_width(cr, 1.0);
    cairo_set_source_rgba(cr, 0.580, 0.639, 0.722, 0.25);
    cairo_move_to(cr, (double)app->pill_close_x, y + 8);
    cairo_line_to(cr, (double)app->pill_close_x, y + ph - 8);
    cairo_stroke(cr);

    /* Close / Delete X button */
    if (app->pill_hover == 2) {
        cairo_set_source_rgba(cr, 0.992, 0.643, 0.686, 1.0);
    } else {
        cairo_set_source_rgba(cr, 0.580, 0.639, 0.722, 0.85);
    }
    draw_close_x(cr, (double)app->pill_close_x + 17.0, y + ph * 0.5, 4.3);
    cairo_restore(cr);
}

static void draw_menu_item_row(App *app, cairo_t *cr, int i, double mx, double row_w) {
    const MenuItem *it = &app->menu_items[i];
    double iy = (double)it->y;
    double ih = (double)it->h;

    if (it->action == ACT_HEADER) {
        if (i > app->menu_pinned_count) {
            cairo_set_line_width(cr, 1.0);
            cairo_set_source_rgba(cr, 0.580, 0.639, 0.722, 0.16);
            cairo_move_to(cr, mx + 12, iy - 3.5);
            cairo_line_to(cr, mx + row_w - 10, iy - 3.5);
            cairo_stroke(cr);
        }
        cairo_select_font_face(cr, "Sans", CAIRO_FONT_SLANT_NORMAL, CAIRO_FONT_WEIGHT_BOLD);
        cairo_set_font_size(cr, 10.5);
        cairo_set_source_rgba(cr, 0.680, 0.640, 0.960, 0.88);
        cairo_text_extents_t ext;
        cairo_text_extents(cr, it->label, &ext);
        double tx = mx + 16.0;
        double ty = iy + (ih - ext.height) * 0.5 - ext.y_bearing + 1.0;
        cairo_move_to(cr, tx, ty);
        cairo_show_text(cr, it->label);
        return;
    }

    /* Subtle divider before first destructive item */
    if (i > 0 && it->destructive && !app->menu_items[i - 1].destructive) {
        cairo_set_line_width(cr, 1.0);
        cairo_set_source_rgba(cr, 0.580, 0.639, 0.722, 0.16);
        cairo_move_to(cr, mx + 12, iy - 3.5);
        cairo_line_to(cr, mx + row_w - 6, iy - 3.5);
        cairo_stroke(cr);
    }

    /* Hover pill */
    if (app->menu_hover == i) {
        cairo_rounded_rect(cr, mx + 6, iy, row_w - 12, ih, 8.0);
        if (it->destructive) {
            cairo_set_source_rgba(cr, 0.957, 0.247, 0.369, 0.24);
            cairo_fill_preserve(cr);
            cairo_set_line_width(cr, 1.0);
            cairo_set_source_rgba(cr, 0.984, 0.443, 0.522, 0.45);
            cairo_stroke(cr);
        } else {
            cairo_set_source_rgba(cr, 0.545, 0.361, 0.965, 0.26);
            cairo_fill_preserve(cr);
            cairo_set_line_width(cr, 1.0);
            cairo_set_source_rgba(cr, 0.655, 0.545, 0.980, 0.45);
            cairo_stroke(cr);
        }
    }

    double icon_cx = mx + 24.0;
    double icon_cy = iy + ih * 0.5;
    if (it->action == ACT_HIDE) {
        cairo_set_source_rgba(cr, 0.886, 0.910, 0.941, 0.95);
        draw_eye_icon(cr, icon_cx, icon_cy, true);
    } else if (it->action == ACT_SHOW) {
        cairo_set_source_rgba(cr, 0.769, 0.710, 0.992, 0.98);
        draw_eye_icon(cr, icon_cx, icon_cy, false);
    } else if (it->action == ACT_MODELS_MENU || it->action == ACT_SET_MODEL) {
        cairo_set_source_rgba(cr, 0.769, 0.710, 0.992, 0.98);
        draw_model_icon(cr, icon_cx, icon_cy);
    } else if (it->action == ACT_MENU_BACK) {
        cairo_set_source_rgba(cr, 0.886, 0.910, 0.941, 0.95);
        draw_back_icon(cr, icon_cx, icon_cy);
    } else {
        cairo_set_source_rgba(cr, 0.984, 0.443, 0.522, 0.98);
        draw_trash_icon(cr, icon_cx, icon_cy);
    }

    cairo_select_font_face(cr, "Sans", CAIRO_FONT_SLANT_NORMAL, CAIRO_FONT_WEIGHT_NORMAL);
    cairo_set_font_size(cr, 13.0);
    if (it->destructive) {
        if (app->menu_hover == i)
            cairo_set_source_rgba(cr, 1.0, 0.78, 0.81, 1.0);
        else
            cairo_set_source_rgba(cr, 0.992, 0.643, 0.686, 0.96);
    } else {
        cairo_set_source_rgba(cr, 0.973, 0.980, 0.988, 0.96);
    }
    cairo_text_extents_t ext;
    cairo_text_extents(cr, it->label, &ext);
    double tx = mx + 41.0;
    double ty = iy + (ih - ext.height) * 0.5 - ext.y_bearing;
    cairo_move_to(cr, tx, ty);
    cairo_show_text(cr, it->label);

    if (it->action == ACT_SET_MODEL) {
        char key[160];
        if (it->provider[0])
            snprintf(key, sizeof(key), "%s/%s", it->provider, it->model);
        else
            snprintf(key, sizeof(key), "default");
        if (app->current_model_key[0] && strcmp(key, app->current_model_key) == 0) {
            cairo_set_source_rgba(cr, 0.769, 0.710, 0.992, 0.98);
            draw_check_icon(cr, mx + row_w - 18.0, iy + ih * 0.5);
        }
    }
}

static void draw_context_menu(App *app, cairo_t *cr) {
    if (!app->menu_open || app->menu_count <= 0) return;

    double mx = (double)app->menu_x;
    double my = (double)app->menu_y;
    double mw = (double)app->menu_w;
    double mh = (double)app->menu_h;
    bool scrollable = (app->menu_max_scroll > 0);
    double row_w = scrollable ? (mw - (double)(MENU_SCROLLBAR_W + MENU_SCROLLBAR_PAD)) : mw;

    cairo_save(cr);
    /* Layered soft drop shadow */
    cairo_rounded_rect(cr, mx + 2, my + 6, mw, mh, 12.0);
    cairo_set_source_rgba(cr, 0.0, 0.0, 0.0, 0.28);
    cairo_fill(cr);
    cairo_rounded_rect(cr, mx + 1, my + 3, mw, mh, 12.0);
    cairo_set_source_rgba(cr, 0.0, 0.0, 0.0, 0.34);
    cairo_fill(cr);

    /* Glass panel body */
    cairo_rounded_rect(cr, mx, my, mw, mh, 12.0);
    cairo_set_source_rgba(cr, 0.071, 0.086, 0.137, 0.95);
    cairo_fill_preserve(cr);
    cairo_set_line_width(cr, 1.0);
    cairo_set_source_rgba(cr, 0.580, 0.639, 0.722, 0.30);
    cairo_stroke(cr);

    /* Pinned header items (e.g. Back button in scrollable model picker) */
    for (int i = 0; i < app->menu_pinned_count && i < app->menu_count; i++) {
        draw_menu_item_row(app, cr, i, mx, mw);
    }
    if (app->menu_pinned_count > 0 && app->menu_pinned_count < app->menu_count) {
        double div_y = (double)app->menu_scroll_top - 3.5;
        cairo_set_line_width(cr, 1.0);
        cairo_set_source_rgba(cr, 0.580, 0.639, 0.722, 0.20);
        cairo_move_to(cr, mx + 10, div_y);
        cairo_line_to(cr, mx + mw - 10, div_y);
        cairo_stroke(cr);
    }

    /* Scrollable items */
    cairo_save(cr);
    if (scrollable) {
        cairo_rectangle(cr, mx + 1.0, (double)app->menu_scroll_top,
                        mw - 2.0, (double)app->menu_scroll_h);
        cairo_clip(cr);
        cairo_translate(cr, 0.0, -(double)app->menu_scroll_y);
    }

    int vis_top = app->menu_scroll_top + app->menu_scroll_y - 40;
    int vis_bot = app->menu_scroll_top + app->menu_scroll_y + app->menu_scroll_h + 40;
    for (int i = app->menu_pinned_count; i < app->menu_count; i++) {
        const MenuItem *it = &app->menu_items[i];
        if (scrollable && (it->y + it->h < vis_top || it->y > vis_bot)) continue;
        draw_menu_item_row(app, cr, i, mx, row_w);
    }
    cairo_restore(cr);

    /* Scrollbar track + thumb */
    if (scrollable) {
        double track_x = mx + mw - (double)(MENU_SCROLLBAR_PAD + MENU_SCROLLBAR_W);
        double track_y = (double)app->menu_scroll_top + 2.0;
        double track_h = (double)app->menu_scroll_h - 4.0;
        if (track_h < 24.0) track_h = 24.0;
        cairo_rounded_rect(cr, track_x, track_y, (double)MENU_SCROLLBAR_W, track_h,
                           (double)MENU_SCROLLBAR_W * 0.5);
        cairo_set_source_rgba(cr, 1.0, 1.0, 1.0, 0.08);
        cairo_fill(cr);

        double content_h = (double)(app->menu_scroll_h + app->menu_max_scroll);
        double thumb_h = track_h * ((double)app->menu_scroll_h / content_h);
        if (thumb_h < 26.0) thumb_h = 26.0;
        if (thumb_h > track_h) thumb_h = track_h;
        double progress = (double)app->menu_scroll_y / (double)app->menu_max_scroll;
        double thumb_y = track_y + (track_h - thumb_h) * progress;
        cairo_rounded_rect(cr, track_x, thumb_y, (double)MENU_SCROLLBAR_W, thumb_h,
                           (double)MENU_SCROLLBAR_W * 0.5);
        cairo_set_source_rgba(cr, 0.68, 0.62, 1.0, 0.62);
        cairo_fill(cr);
    }

    cairo_restore(cr);
}

/* ── Input Region & Frame Rendering ────────────────────────────────────── */

static void apply_input_region(App *app, int w, int h) {
    if (!app->surface || !app->compositor) return;
    struct wl_region *reg = wl_compositor_create_region(app->compositor);

    if (app->menu_open) {
        /* Capture whole surface while menu is open so clicking outside dismisses cleanly */
        wl_region_add(reg, 0, 0, w, h);
    } else if (app->hidden_by_user) {
        layout_hidden_pill(app, w);
        wl_region_add(reg, app->pill_x, app->pill_y, app->pill_w, app->pill_h);
    } else if (app->has_base && app->hit_tiles && app->tile_cols > 0 && app->tile_rows > 0) {
        /* Tight pixel-fitted input region around drawn strokes; rest of screen is click-through */
        for (int ty = 0; ty < app->tile_rows; ty++) {
            const uint8_t *row = app->hit_tiles + (size_t)ty * (size_t)app->tile_cols;
            int tx = 0;
            while (tx < app->tile_cols) {
                while (tx < app->tile_cols && !row[tx]) tx++;
                if (tx >= app->tile_cols) break;
                int start = tx;
                while (tx < app->tile_cols && row[tx]) tx++;
                int rx = start * TILE_SIZE;
                int ry = ty * TILE_SIZE;
                int rw = (tx - start) * TILE_SIZE;
                int rh = TILE_SIZE;
                if (rx + rw > w) rw = w - rx;
                if (ry + rh > h) rh = h - ry;
                if (rw > 0 && rh > 0) {
                    wl_region_add(reg, rx, ry, rw, rh);
                }
            }
        }
    }

    wl_surface_set_input_region(app->surface, reg);
    wl_region_destroy(reg);
}

static void render_frame(App *app) {
    if (!app->surface || !app->configured) return;

    int w = 0, h = 0;
    get_logical_size(app, &w, &h);

    if (app->src_dirty || (app->src_kind != SRC_NONE && (!app->has_base || app->base_w != w || app->base_h != h))) {
        load_base_pixels(app, w, h);
    }
    if (!app->has_base && !app->hidden_by_user && !app->menu_open) return;

    size_t stride = (size_t)w * 4;
    size_t size = stride * (size_t)h;

    int fd = create_shm_file(size);
    if (fd < 0) return;

    void *data = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (data == MAP_FAILED) {
        close(fd);
        return;
    }

    struct wl_shm_pool *pool = wl_shm_create_pool(app->shm, fd, (int32_t)size);
    struct wl_buffer *buf = wl_shm_pool_create_buffer(
        pool, 0, w, h, (int32_t)stride, WL_SHM_FORMAT_ARGB8888);
    wl_shm_pool_destroy(pool);
    close(fd);

    if (!app->hidden_by_user && app->has_base && app->base_pixels && app->base_w == w && app->base_h == h) {
        memcpy(data, app->base_pixels, size);
    } else {
        memset(data, 0, size);
    }

    if (app->hidden_by_user || app->menu_open) {
        cairo_surface_t *dst_cs = cairo_image_surface_create_for_data(
            (unsigned char *)data, CAIRO_FORMAT_ARGB32, w, h, (int)stride);
        cairo_t *cr = cairo_create(dst_cs);
        if (app->hidden_by_user) {
            draw_hidden_pill(app, cr, w);
        }
        if (app->menu_open) {
            draw_context_menu(app, cr);
        }
        cairo_destroy(cr);
        cairo_surface_destroy(dst_cs);
    }

    destroy_buffer(app);
    app->buffer = buf;
    app->shm_data = data;
    app->shm_size = size;

    apply_input_region(app, w, h);

    wl_surface_attach(app->surface, app->buffer, 0, 0);
    wl_surface_damage_buffer(app->surface, 0, 0, w, h);
    wl_surface_commit(app->surface);
    wl_display_flush(app->display);
}

/* ── Context Menu Logic & Pointer Hit Testing ──────────────────────────── */

static int find_group_at(App *app, double px, double py, int w, int h) {
    if (app->group_count < 2) return -1;
    double sx = (app->groups_ref_w > 0) ? ((double)w / (double)app->groups_ref_w) : 1.0;
    double sy = (app->groups_ref_h > 0) ? ((double)h / (double)app->groups_ref_h) : 1.0;
    int best = -1;
    double best_area = 1e18;
    const double pad = 18.0;
    for (int i = 0; i < app->group_count; i++) {
        double gx1 = app->groups[i].x1 * sx - pad;
        double gy1 = app->groups[i].y1 * sy - pad;
        double gx2 = app->groups[i].x2 * sx + pad;
        double gy2 = app->groups[i].y2 * sy + pad;
        if (px >= gx1 && px <= gx2 && py >= gy1 && py <= gy2) {
            double area = (gx2 - gx1) * (gy2 - gy1);
            if (area < best_area) {
                best_area = area;
                best = i;
            }
        }
    }
    return best;
}

static int menu_item_at(App *app, double px, double py) {
    if (!app->menu_open) return -1;
    if (px < app->menu_x + 6 || px > app->menu_x + app->menu_w - 6) return -1;

    for (int i = 0; i < app->menu_pinned_count && i < app->menu_count; i++) {
        if (py >= app->menu_items[i].y && py <= app->menu_items[i].y + app->menu_items[i].h) {
            return i;
        }
    }

    if (app->menu_max_scroll > 0) {
        if (px > app->menu_x + app->menu_w - (MENU_SCROLLBAR_W + MENU_SCROLLBAR_PAD * 2)) {
            return -1;
        }
        if (py < app->menu_scroll_top || py > app->menu_scroll_top + app->menu_scroll_h) {
            return -1;
        }
    }

    double content_py = py + (double)app->menu_scroll_y;
    for (int i = app->menu_pinned_count; i < app->menu_count; i++) {
        if (app->menu_items[i].action == ACT_HEADER) continue;
        if (content_py >= app->menu_items[i].y && content_py <= app->menu_items[i].y + app->menu_items[i].h) {
            return i;
        }
    }
    return -1;
}

static int pill_zone_at(App *app, double px, double py) {
    if (!app->hidden_by_user) return 0;
    if (px < app->pill_x || px > app->pill_x + app->pill_w ||
        py < app->pill_y || py > app->pill_y + app->pill_h) {
        return 0;
    }
    if (px >= app->pill_close_x) return 2;
    return 1;
}

static void format_provider_header(const char *provider, char *out, size_t out_sz) {
    const char *label = provider;
    if (strcmp(provider, "antigravity") == 0) label = "ANTIGRAVITY";
    else if (strcmp(provider, "claudeAgent") == 0) label = "CLAUDE";
    else if (strcmp(provider, "codex") == 0) label = "CODEX";
    else if (strcmp(provider, "cursor") == 0) label = "CURSOR";
    else if (strcmp(provider, "fx") == 0) label = "FX";
    else if (strcmp(provider, "grok") == 0) label = "GROK";
    else if (strcmp(provider, "kiro") == 0) label = "KIRO";
    else if (strcmp(provider, "muse") == 0) label = "MUSE";
    else if (strcmp(provider, "opencode") == 0) label = "OPENCODE";
    else if (strcmp(provider, "pi") == 0) label = "PI";

    size_t i = 0;
    for (; label[i] && i + 1 < out_sz; i++) {
        unsigned char c = (unsigned char)label[i];
        out[i] = (c >= 'a' && c <= 'z') ? (char)(c - 'a' + 'A') : (char)c;
    }
    out[i] = '\0';
}

static void add_model_menu_items(App *app) {
    if (app->menu_count < MAX_MENU_ITEMS) {
        MenuItem *back = &app->menu_items[app->menu_count++];
        back->action = ACT_MENU_BACK;
        snprintf(back->label, sizeof(back->label), "Back");
        back->destructive = false;
    }

    char copy[65536];
    snprintf(copy, sizeof(copy), "%s", app->models_overlay);
    char *saveptr = NULL;
    char *tok = strtok_r(copy, "|", &saveptr);
    char last_provider[48];
    last_provider[0] = '\0';
    int added = 0;
    while (tok && app->menu_count < MAX_MENU_ITEMS && added < MAX_MODELS) {
        char key[128];
        char label[96];
        char prov[48];
        char mod[80];
        key[0] = '\0';
        label[0] = '\0';
        prov[0] = '\0';
        mod[0] = '\0';
        const char *colon = strchr(tok, ':');
        if (colon && colon > tok) {
            size_t klen = (size_t)(colon - tok);
            if (klen >= sizeof(key)) klen = sizeof(key) - 1;
            memcpy(key, tok, klen);
            key[klen] = '\0';
            snprintf(label, sizeof(label), "%s", colon + 1);
        } else {
            snprintf(key, sizeof(key), "%s", tok);
            snprintf(label, sizeof(label), "%s", tok);
        }
        if (strcmp(key, "default") != 0) {
            const char *slash = strchr(key, '/');
            if (slash && slash > key) {
                size_t plen = (size_t)(slash - key);
                if (plen >= sizeof(prov)) plen = sizeof(prov) - 1;
                memcpy(prov, key, plen);
                prov[plen] = '\0';
                snprintf(mod, sizeof(mod), "%s", slash + 1);
            }
        }
        if (prov[0] && strcmp(prov, last_provider) != 0 && app->menu_count + 1 < MAX_MENU_ITEMS) {
            MenuItem *hdr = &app->menu_items[app->menu_count++];
            hdr->action = ACT_HEADER;
            hdr->destructive = false;
            format_provider_header(prov, hdr->label, sizeof(hdr->label));
            snprintf(last_provider, sizeof(last_provider), "%s", prov);
        }
        MenuItem *mi = &app->menu_items[app->menu_count++];
        mi->action = ACT_SET_MODEL;
        mi->destructive = false;
        snprintf(mi->label, sizeof(mi->label), "%s", label[0] ? label : key);
        snprintf(mi->provider, sizeof(mi->provider), "%s", prov);
        snprintf(mi->model, sizeof(mi->model), "%s", mod);
        added++;
        tok = strtok_r(NULL, "|", &saveptr);
    }
    if (added == 0 && app->menu_count < MAX_MENU_ITEMS) {
        MenuItem *mi = &app->menu_items[app->menu_count++];
        mi->action = ACT_SET_MODEL;
        snprintf(mi->label, sizeof(mi->label), "Project default");
        mi->destructive = false;
    }
}

static void open_context_menu(App *app, double px, double py) {
    int w = 0, h = 0;
    get_logical_size(app, &w, &h);

    app->menu_origin_x = px;
    app->menu_origin_y = py;
    memset(app->menu_items, 0, sizeof(app->menu_items));
    app->menu_count = 0;

    if (!app->menu_models) {
        fetch_models(app);
    }

    if (app->menu_models) {
        add_model_menu_items(app);
    } else if (app->hidden_by_user) {
        MenuItem *mm = &app->menu_items[app->menu_count++];
        mm->action = ACT_MODELS_MENU;
        if (app->current_model_label[0])
            snprintf(mm->label, sizeof(mm->label), "Talk model: %.80s", app->current_model_label);
        else
            snprintf(mm->label, sizeof(mm->label), "Talk model");
        mm->destructive = false;

        MenuItem *m0 = &app->menu_items[app->menu_count++];
        m0->action = ACT_SHOW;
        snprintf(m0->label, sizeof(m0->label), "Show explanation");
        m0->destructive = false;

        MenuItem *m1 = &app->menu_items[app->menu_count++];
        m1->action = ACT_DELETE_ALL;
        snprintf(m1->label, sizeof(m1->label), "Delete explanation");
        m1->destructive = true;
    } else {
        MenuItem *mm = &app->menu_items[app->menu_count++];
        mm->action = ACT_MODELS_MENU;
        if (app->current_model_label[0])
            snprintf(mm->label, sizeof(mm->label), "Talk model: %.80s", app->current_model_label);
        else
            snprintf(mm->label, sizeof(mm->label), "Talk model");
        mm->destructive = false;

        MenuItem *m0 = &app->menu_items[app->menu_count++];
        m0->action = ACT_HIDE;
        snprintf(m0->label, sizeof(m0->label), "Hide explanation");
        m0->destructive = false;

        int gidx = -1;
        struct stat ctl_st;
        if (app->control_sock[0] && stat(app->control_sock, &ctl_st) == 0) {
            gidx = find_group_at(app, px, py, w, h);
        }
        if (gidx >= 0) {
            MenuItem *mg = &app->menu_items[app->menu_count++];
            mg->action = ACT_DELETE_GROUP;
            memcpy(mg->target_group, app->groups[gidx].name, sizeof(mg->target_group));
            mg->target_group[sizeof(mg->target_group) - 1] = '\0';
            char short_name[24];
            size_t glen = strlen(mg->target_group);
            if (glen >= sizeof(short_name)) {
                memcpy(short_name, mg->target_group, sizeof(short_name) - 4);
                memcpy(short_name + sizeof(short_name) - 4, "...", 4);
            } else {
                memcpy(short_name, mg->target_group, glen + 1);
            }
            snprintf(mg->label, sizeof(mg->label), "Delete \"%s\"", short_name);
            mg->destructive = true;

            MenuItem *ma = &app->menu_items[app->menu_count++];
            ma->action = ACT_DELETE_ALL;
            snprintf(ma->label, sizeof(ma->label), "Delete all");
            ma->destructive = true;
        } else {
            MenuItem *ma = &app->menu_items[app->menu_count++];
            ma->action = ACT_DELETE_ALL;
            snprintf(ma->label, sizeof(ma->label), "Delete explanation");
            ma->destructive = true;
        }
    }

    /* Measure menu width via a tiny scratch cairo context */
    int max_text_w = 135;
    cairo_surface_t *tmp_s = cairo_image_surface_create(CAIRO_FORMAT_ARGB32, 1, 1);
    cairo_t *tmp_cr = cairo_create(tmp_s);
    cairo_select_font_face(tmp_cr, "Sans", CAIRO_FONT_SLANT_NORMAL, CAIRO_FONT_WEIGHT_NORMAL);
    cairo_set_font_size(tmp_cr, 13.0);
    for (int i = 0; i < app->menu_count; i++) {
        cairo_text_extents_t ext;
        cairo_text_extents(tmp_cr, app->menu_items[i].label, &ext);
        int tw = (int)ceil(ext.x_advance);
        if (tw > max_text_w) max_text_w = tw;
    }
    cairo_destroy(tmp_cr);
    cairo_surface_destroy(tmp_s);

    int mw = max_text_w + 62;
    if (mw < 194) mw = 194;
    if (mw > 340) mw = 340;

    int item_h = 34;
    int pad_top = 7;
    int pad_bot = 6;
    int max_mh = h - 24;
    if (max_mh > MENU_MAX_HEIGHT) max_mh = MENU_MAX_HEIGHT;
    if (max_mh < 160) max_mh = 160;

    int pinned_count = (app->menu_models && app->menu_count > 1) ? 1 : 0;
    int pinned_h = 0;
    for (int i = 0; i < pinned_count; i++) {
        app->menu_items[i].h = item_h;
        pinned_h += item_h + 2;
    }
    int divider_h = (pinned_count > 0) ? 7 : 0;

    int scroll_content_h = 0;
    for (int i = pinned_count; i < app->menu_count; i++) {
        if (i > pinned_count && app->menu_items[i].destructive && !app->menu_items[i - 1].destructive) {
            scroll_content_h += 7;
        } else if (i > pinned_count && app->menu_items[i].action == ACT_HEADER) {
            scroll_content_h += 7;
        }
        int row_h = (app->menu_items[i].action == ACT_HEADER) ? 24 : item_h;
        app->menu_items[i].h = row_h;
        scroll_content_h += row_h + 2;
    }

    int full_mh = pad_top + pinned_h + divider_h + scroll_content_h + pad_bot;
    bool scrollable = (full_mh > max_mh && scroll_content_h > 0);
    int mh = scrollable ? max_mh : full_mh;
    if (scrollable) {
        mw += MENU_SCROLLBAR_W + MENU_SCROLLBAR_PAD * 2;
    }

    int mx = (int)lround(px) + 4;
    int my = (int)lround(py) + 4;
    if (mx + mw > w - 10) mx = (int)lround(px) - mw - 4;
    if (my + mh > h - 10) my = (int)lround(py) - mh - 4;
    if (mx < 10) mx = 10;
    if (my < 10) my = 10;

    app->menu_x = mx;
    app->menu_y = my;
    app->menu_w = mw;
    app->menu_h = mh;
    app->menu_pinned_count = pinned_count;
    app->menu_scroll_top = my + pad_top + pinned_h + divider_h;
    app->menu_scroll_h = mh - pad_top - pinned_h - divider_h - pad_bot;
    if (app->menu_scroll_h < item_h) app->menu_scroll_h = item_h;
    app->menu_max_scroll = scrollable ? (scroll_content_h - app->menu_scroll_h) : 0;
    if (app->menu_max_scroll < 0) app->menu_max_scroll = 0;
    app->menu_scroll_y = 0;

    int cur_y = my + pad_top;
    for (int i = 0; i < pinned_count; i++) {
        app->menu_items[i].y = cur_y;
        cur_y += item_h + 2;
    }
    cur_y = app->menu_scroll_top;
    for (int i = pinned_count; i < app->menu_count; i++) {
        if (i > pinned_count && app->menu_items[i].destructive && !app->menu_items[i - 1].destructive) {
            cur_y += 7;
        } else if (i > pinned_count && app->menu_items[i].action == ACT_HEADER) {
            cur_y += 7;
        }
        app->menu_items[i].y = cur_y;
        cur_y += app->menu_items[i].h + 2;
    }

    /* Center currently active model in viewport if scrollable */
    if (app->menu_models && app->menu_max_scroll > 0 && app->current_model_key[0]) {
        for (int i = pinned_count; i < app->menu_count; i++) {
            const MenuItem *it = &app->menu_items[i];
            if (it->action != ACT_SET_MODEL) continue;
            char key[160];
            if (it->provider[0])
                snprintf(key, sizeof(key), "%s/%s", it->provider, it->model);
            else
                snprintf(key, sizeof(key), "default");
            if (strcmp(key, app->current_model_key) == 0) {
                int item_center = it->y + it->h / 2;
                int desired = item_center - (app->menu_scroll_top + app->menu_scroll_h / 2);
                if (desired < 0) desired = 0;
                if (desired > app->menu_max_scroll) desired = app->menu_max_scroll;
                app->menu_scroll_y = desired;
                break;
            }
        }
    }

    app->menu_open = true;
    app->menu_hover = menu_item_at(app, px, py);

    /* Pause auto-clear TTL while user is interacting with the explanation */
    bump_explain_clear_gen(app);
    notify_control_async(app, "{\"op\":\"draw\",\"action\":\"pause_ttl\"}");

    render_frame(app);
}

static void execute_action(App *app, MenuAction act, const MenuItem *chosen) {
    const char *target_group = chosen ? chosen->target_group : NULL;

    if (act == ACT_MODELS_MENU) {
        app->menu_models = true;
        open_context_menu(app, app->menu_origin_x, app->menu_origin_y);
        return;
    }
    if (act == ACT_MENU_BACK) {
        app->menu_models = false;
        open_context_menu(app, app->menu_origin_x, app->menu_origin_y);
        return;
    }

    app->menu_open = false;
    app->menu_hover = -1;
    app->menu_models = false;

    if (act == ACT_SET_MODEL) {
        char prov[96], model[160];
        json_escape(chosen && chosen->provider[0] ? chosen->provider : "", prov, sizeof(prov));
        json_escape(chosen && chosen->model[0] ? chosen->model : "", model, sizeof(model));
        char payload[360];
        snprintf(payload, sizeof(payload),
                 "{\"op\":\"set_model\",\"provider\":\"%s\",\"model\":\"%s\"}",
                 prov, model);
        notify_control_async(app, payload);
        render_frame(app);
        return;
    }

    if (act == ACT_HIDE) {
        app->hidden_by_user = true;
        app->pill_hover = 0;
        bump_explain_clear_gen(app);
        notify_control_async(app, "{\"op\":\"draw\",\"action\":\"hide\",\"from_overlay\":true}");
        render_frame(app);
        return;
    }

    if (act == ACT_SHOW) {
        app->hidden_by_user = false;
        app->pill_hover = 0;
        notify_control_async(app, "{\"op\":\"draw\",\"action\":\"show\",\"from_overlay\":true}");
        render_frame(app);
        return;
    }

    if (act == ACT_DELETE_GROUP && target_group && *target_group) {
        bump_explain_clear_gen(app);
        char esc[140];
        json_escape(target_group, esc, sizeof(esc));
        char payload[256];
        snprintf(payload, sizeof(payload),
                 "{\"op\":\"draw\",\"action\":\"remove_group\",\"group\":\"%s\"}", esc);
        notify_control_async(app, payload);
        render_frame(app);
        return;
    }

    if (act == ACT_DELETE_ALL) {
        app->hidden_by_user = false;
        app->src_kind = SRC_NONE;
        app->src_path[0] = '\0';
        app->src_dirty = false;
        app->group_count = 0;
        free_base_cache(app);
        bump_explain_clear_gen(app);
        stop_active_explain_sequence(app);
        unmap_surface(app);
        hide_speech_bubbles(app);
        notify_control_async(app, "{\"op\":\"draw\",\"action\":\"clear\",\"from_overlay\":true}");
        return;
    }
}

/* ── Wayland Pointer & Seat Listeners ──────────────────────────────────── */

static void pointer_enter(void *data, struct wl_pointer *ptr, uint32_t serial,
                          struct wl_surface *surface, wl_fixed_t sx, wl_fixed_t sy) {
    (void)ptr;
    App *app = (App *)data;
    app->pointer_in = (surface != NULL && surface == app->surface);
    app->pointer_enter_serial = serial;
    app->pointer_x = wl_fixed_to_double(sx);
    app->pointer_y = wl_fixed_to_double(sy);
    app->active_cursor = -1;
    if (!app->pointer_in) return;

    if (app->menu_open) {
        int h = menu_item_at(app, app->pointer_x, app->pointer_y);
        update_cursor(app, h >= 0 ? 1 : 0);
        if (h != app->menu_hover) {
            app->menu_hover = h;
            render_frame(app);
        }
    } else if (app->hidden_by_user) {
        int z = pill_zone_at(app, app->pointer_x, app->pointer_y);
        update_cursor(app, z > 0 ? 1 : 0);
        if (z != app->pill_hover) {
            app->pill_hover = z;
            render_frame(app);
        }
    } else {
        update_cursor(app, 0);
    }
}

static void pointer_leave(void *data, struct wl_pointer *ptr, uint32_t serial,
                          struct wl_surface *surface) {
    (void)ptr; (void)serial; (void)surface;
    App *app = (App *)data;
    app->pointer_in = false;
    app->active_cursor = -1;
    bool need_redraw = false;
    if (app->menu_hover != -1) {
        app->menu_hover = -1;
        need_redraw = true;
    }
    if (app->pill_hover != 0) {
        app->pill_hover = 0;
        need_redraw = true;
    }
    if (need_redraw) render_frame(app);
}

static void pointer_motion(void *data, struct wl_pointer *ptr, uint32_t time_ms,
                           wl_fixed_t sx, wl_fixed_t sy) {
    (void)ptr; (void)time_ms;
    App *app = (App *)data;
    app->pointer_x = wl_fixed_to_double(sx);
    app->pointer_y = wl_fixed_to_double(sy);
    if (!app->pointer_in) return;

    if (app->menu_open) {
        int h = menu_item_at(app, app->pointer_x, app->pointer_y);
        update_cursor(app, h >= 0 ? 1 : 0);
        if (h != app->menu_hover) {
            app->menu_hover = h;
            render_frame(app);
        }
    } else if (app->hidden_by_user) {
        int z = pill_zone_at(app, app->pointer_x, app->pointer_y);
        update_cursor(app, z > 0 ? 1 : 0);
        if (z != app->pill_hover) {
            app->pill_hover = z;
            render_frame(app);
        }
    } else {
        update_cursor(app, 0);
    }
}

static void pointer_button(void *data, struct wl_pointer *ptr, uint32_t serial,
                           uint32_t time_ms, uint32_t button, uint32_t state) {
    (void)ptr; (void)serial; (void)time_ms;
    App *app = (App *)data;
    if (state != WL_POINTER_BUTTON_STATE_PRESSED || !app->pointer_in) return;

    if (button == BTN_RIGHT) {
        if (app->menu_open) {
            /* Right-click outside closes menu; right-click inside triggers or re-opens */
            int idx = menu_item_at(app, app->pointer_x, app->pointer_y);
            if (idx >= 0) {
                MenuItem chosen = app->menu_items[idx];
                execute_action(app, chosen.action, &chosen);
            } else {
                app->menu_open = false;
                app->menu_hover = -1;
                app->menu_models = false;
                render_frame(app);
            }
            return;
        }
        app->menu_models = false;
        open_context_menu(app, app->pointer_x, app->pointer_y);
        return;
    }

    if (button == BTN_LEFT) {
        if (app->menu_open) {
            int idx = menu_item_at(app, app->pointer_x, app->pointer_y);
            if (idx >= 0) {
                MenuItem chosen = app->menu_items[idx];
                execute_action(app, chosen.action, &chosen);
            } else {
                app->menu_open = false;
                app->menu_hover = -1;
                app->menu_models = false;
                render_frame(app);
            }
            return;
        }
        if (app->hidden_by_user) {
            int z = pill_zone_at(app, app->pointer_x, app->pointer_y);
            if (z == 1) {
                execute_action(app, ACT_SHOW, NULL);
            } else if (z == 2) {
                execute_action(app, ACT_DELETE_ALL, NULL);
            }
            return;
        }
    }
}

static void pointer_axis(void *data, struct wl_pointer *ptr, uint32_t t, uint32_t a, wl_fixed_t v) {
    (void)ptr; (void)t;
    App *app = (App *)data;
    if (a != WL_POINTER_AXIS_VERTICAL_SCROLL) return;
    if (!app->menu_open || app->menu_max_scroll <= 0) {
        app->axis_discrete = 0;
        return;
    }
    int delta = 0;
    if (app->axis_discrete != 0) {
        delta = app->axis_discrete * 72;
        app->axis_discrete = 0;
    } else {
        double dv = wl_fixed_to_double(v);
        if (dv != 0.0) delta = (int)lround(dv * 4.5);
    }
    if (delta == 0) return;

    int next = app->menu_scroll_y + delta;
    if (next < 0) next = 0;
    if (next > app->menu_max_scroll) next = app->menu_max_scroll;
    if (next != app->menu_scroll_y) {
        app->menu_scroll_y = next;
        app->menu_hover = menu_item_at(app, app->pointer_x, app->pointer_y);
        update_cursor(app, app->menu_hover >= 0 ? 1 : 0);
        render_frame(app);
    }
}
static void pointer_frame(void *data, struct wl_pointer *ptr) { (void)data; (void)ptr; }
static void pointer_axis_source(void *data, struct wl_pointer *ptr, uint32_t s) { (void)data; (void)ptr; (void)s; }
static void pointer_axis_stop(void *data, struct wl_pointer *ptr, uint32_t t, uint32_t a) { (void)data; (void)ptr; (void)t; (void)a; }
static void pointer_axis_discrete(void *data, struct wl_pointer *ptr, uint32_t a, int32_t d) {
    (void)ptr;
    App *app = (App *)data;
    if (a == WL_POINTER_AXIS_VERTICAL_SCROLL) {
        app->axis_discrete = d;
    }
}

static const struct wl_pointer_listener pointer_listener = {
    .enter = pointer_enter,
    .leave = pointer_leave,
    .motion = pointer_motion,
    .button = pointer_button,
    .axis = pointer_axis,
    .frame = pointer_frame,
    .axis_source = pointer_axis_source,
    .axis_stop = pointer_axis_stop,
    .axis_discrete = pointer_axis_discrete,
};

static void seat_capabilities(void *data, struct wl_seat *seat, uint32_t caps) {
    App *app = (App *)data;
    bool has_ptr = (caps & WL_SEAT_CAPABILITY_POINTER) != 0;
    if (has_ptr && !app->pointer) {
        app->pointer = wl_seat_get_pointer(seat);
        wl_pointer_add_listener(app->pointer, &pointer_listener, app);
    } else if (!has_ptr && app->pointer) {
        wl_pointer_destroy(app->pointer);
        app->pointer = NULL;
    }
}

static void seat_name(void *data, struct wl_seat *seat, const char *name) {
    (void)data; (void)seat; (void)name;
}

static const struct wl_seat_listener seat_listener = {
    .capabilities = seat_capabilities,
    .name = seat_name,
};

/* ── Layer Surface Listener ────────────────────────────────────────────── */

static void layer_configure(void *data, struct zwlr_layer_surface_v1 *ls,
                            uint32_t serial, uint32_t width, uint32_t height) {
    App *app = (App *)data;
    zwlr_layer_surface_v1_ack_configure(ls, serial);
    if (width > 0) app->width = (int)width;
    if (height > 0) app->height = (int)height;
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
    if (!app->surface) {
        app->surface = wl_compositor_create_surface(app->compositor);
        struct wl_region *empty = wl_compositor_create_region(app->compositor);
        wl_surface_set_input_region(app->surface, empty);
        wl_region_destroy(empty);

        app->layer_surface = zwlr_layer_shell_v1_get_layer_surface(
            app->layer_shell, app->surface, NULL,
            ZWLR_LAYER_SHELL_V1_LAYER_OVERLAY, "t3-chan-draw");
        zwlr_layer_surface_v1_set_anchor(
            app->layer_surface,
            ZWLR_LAYER_SURFACE_V1_ANCHOR_TOP |
            ZWLR_LAYER_SURFACE_V1_ANCHOR_BOTTOM |
            ZWLR_LAYER_SURFACE_V1_ANCHOR_LEFT |
            ZWLR_LAYER_SURFACE_V1_ANCHOR_RIGHT);
        zwlr_layer_surface_v1_set_margin(app->layer_surface, 0, 0, 0, 0);
        zwlr_layer_surface_v1_set_keyboard_interactivity(
            app->layer_surface, ZWLR_LAYER_SURFACE_V1_KEYBOARD_INTERACTIVITY_NONE);
        zwlr_layer_surface_v1_set_exclusive_zone(app->layer_surface, -1);
        zwlr_layer_surface_v1_set_size(app->layer_surface, 0, 0);
        zwlr_layer_surface_v1_add_listener(app->layer_surface, &layer_listener, app);

        app->visible = true;
        app->configured = false;
        wl_surface_commit(app->surface);
        wl_display_flush(app->display);
    } else if (app->configured) {
        render_frame(app);
    }
}

/* ── Socket Command Protocol ───────────────────────────────────────────── */

static void parse_groups_command(App *app, const char *args) {
    app->group_count = 0;
    app->groups_ref_w = 0;
    app->groups_ref_h = 0;
    while (*args == ' ') args++;
    if (!*args) return;

    int cw = 0, ch = 0, consumed = 0;
    if (sscanf(args, "%d %d %n", &cw, &ch, &consumed) < 2 || cw <= 0 || ch <= 0) {
        return;
    }
    app->groups_ref_w = cw;
    app->groups_ref_h = ch;
    const char *p = args + consumed;
    while (*p == ' ') p++;
    if (!*p) return;

    char copy[MAX_CMD];
    snprintf(copy, sizeof(copy), "%s", p);
    char *saveptr = NULL;
    char *tok = strtok_r(copy, "|", &saveptr);
    while (tok && app->group_count < MAX_GROUPS) {
        int x1 = 0, y1 = 0, x2 = 0, y2 = 0;
        char name[64];
        name[0] = '\0';
        if (sscanf(tok, "%d,%d,%d,%d:%63[^\r\n|]", &x1, &y1, &x2, &y2, name) == 5 && name[0]) {
            GroupRegion *g = &app->groups[app->group_count++];
            g->x1 = x1;
            g->y1 = y1;
            g->x2 = x2;
            g->y2 = y2;
            snprintf(g->name, sizeof(g->name), "%s", name);
        }
        tok = strtok_r(NULL, "|", &saveptr);
    }
}

static const char *handle_command(App *app, const char *line, char *reply_buf, size_t reply_sz) {
    if (strncmp(line, "PING", 4) == 0) {
        return "OK\n";
    }
    if (strncmp(line, "STATUS", 6) == 0) {
        snprintf(reply_buf, reply_sz, "OK visible=%d hidden=%d menu=%d groups=%d\n",
                 app->visible ? 1 : 0,
                 app->hidden_by_user ? 1 : 0,
                 app->menu_open ? 1 : 0,
                 app->group_count);
        return reply_buf;
    }
    if (strncmp(line, "CLEAR", 5) == 0) {
        app->src_kind = SRC_NONE;
        app->src_path[0] = '\0';
        app->src_dirty = false;
        app->hidden_by_user = false;
        app->menu_open = false;
        app->menu_models = false;
        app->group_count = 0;
        free_base_cache(app);
        unmap_surface(app);
        return "OK\n";
    }
    if (strncmp(line, "HIDE_PILL", 9) == 0) {
        if (app->has_base || app->src_kind != SRC_NONE) {
            app->hidden_by_user = true;
            app->menu_open = false;
            ensure_surface(app);
        }
        return "OK\n";
    }
    if (strncmp(line, "HIDE", 4) == 0) {
        app->src_kind = SRC_NONE;
        app->src_path[0] = '\0';
        app->src_dirty = false;
        app->hidden_by_user = false;
        app->menu_open = false;
        app->menu_models = false;
        free_base_cache(app);
        unmap_surface(app);
        return "OK\n";
    }
    if (strncmp(line, "SHOW", 4) == 0) {
        app->hidden_by_user = false;
        app->menu_open = false;
        app->menu_models = false;
        if (app->has_base || app->src_kind != SRC_NONE) {
            ensure_surface(app);
        }
        return "OK\n";
    }
    if (strncmp(line, "GROUPS", 6) == 0) {
        parse_groups_command(app, line + 6);
        return "OK\n";
    }
    if (strncmp(line, "QUIT", 4) == 0) {
        g_quit = 1;
        return "OK\n";
    }
    if (strncmp(line, "PNG ", 4) == 0) {
        const char *p = line + 4;
        while (*p == ' ') p++;
        snprintf(app->src_path, sizeof(app->src_path), "%s", p);
        size_t len = strlen(app->src_path);
        while (len > 0 && (app->src_path[len - 1] == '\n' || app->src_path[len - 1] == '\r'))
            app->src_path[--len] = '\0';
        app->src_kind = SRC_PNG;
        app->src_dirty = true;
        ensure_surface(app);
        return "OK\n";
    }
    if (strncmp(line, "RAW ", 4) == 0) {
        int rw = 0, rh = 0;
        char path[1024];
        path[0] = '\0';
        if (sscanf(line + 4, "%d %d %1023[^\r\n]", &rw, &rh, path) == 3 && rw > 0 && rh > 0) {
            app->raw_w = rw;
            app->raw_h = rh;
            snprintf(app->src_path, sizeof(app->src_path), "%s", path);
            app->src_kind = SRC_RAW_BGRA;
            app->src_dirty = true;
            ensure_surface(app);
            return "OK\n";
        }
        return "ERR bad RAW args\n";
    }
    return "ERR unknown command\n";
}

/* ── Output & Registry Listeners ───────────────────────────────────────── */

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
    if ((flags & WL_OUTPUT_MODE_CURRENT) && width > 0 && height > 0) {
        app->out_w = width;
        app->out_h = height;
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
    } else if (strcmp(iface, wl_seat_interface.name) == 0 && !app->seat) {
        app->seat = wl_registry_bind(reg, name, &wl_seat_interface, version < 5 ? version : 5);
        wl_seat_add_listener(app->seat, &seat_listener, app);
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
            printf("Usage: t3-chan-draw\nWayland wlr-layer-shell screen annotation overlay for t3-chan (with right-click Talk model / Hide / Delete menu).\n");
            return 0;
        }
        if (strcmp(argv[i], "-v") == 0 || strcmp(argv[i], "--version") == 0) {
            printf("t3-chan-draw 1.2.0\n");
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
    app.menu_hover = -1;
    app.active_cursor = -1;

    const char *runtime = getenv("XDG_RUNTIME_DIR");
    const char *rt = (runtime && *runtime) ? runtime : "/tmp";
    snprintf(app.runtime_dir, sizeof(app.runtime_dir), "%s", rt);

    const char *env_ctl = getenv("T3_CHAN_CONTROL_SOCK");
    if (env_ctl && *env_ctl) {
        snprintf(app.control_sock, sizeof(app.control_sock), "%s", env_ctl);
    } else {
        snprintf(app.control_sock, sizeof(app.control_sock), "%s/t3-chan-control.sock", rt);
    }

    app.display = wl_display_connect(NULL);
    if (!app.display) {
        fprintf(stderr, "[t3-chan-draw] Cannot connect to Wayland display\n");
        return 1;
    }

    app.registry = wl_display_get_registry(app.display);
    wl_registry_add_listener(app.registry, &registry_listener, &app);
    wl_display_roundtrip(app.display);
    wl_display_roundtrip(app.display);

    if (!app.compositor || !app.shm || !app.layer_shell) {
        fprintf(stderr, "[t3-chan-draw] Missing required Wayland globals (compositor needs wlr-layer-shell)\n");
        return 1;
    }

    char sock_path[108];
    const char *env_sock = getenv("T3_CHAN_DRAW_SOCK");
    if (env_sock && *env_sock) {
        snprintf(sock_path, sizeof(sock_path), "%s", env_sock);
    } else {
        snprintf(sock_path, sizeof(sock_path), "%s/t3-chan-draw.sock", rt);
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
    chmod(sock_path, 0600);

    fprintf(stderr, "[t3-chan-draw] Listening on %s (output %dx%d scale %d, right-click menu enabled)\n",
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

        int ret = poll(fds, 2, -1);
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
        if (fds[0].revents & (POLLERR | POLLHUP)) break;

        if (fds[1].revents & POLLIN) {
            for (;;) {
                int cfd = accept4(srv, NULL, NULL, SOCK_CLOEXEC);
                if (cfd < 0) break;
                char buf[MAX_CMD];
                ssize_t n = 0;
                ssize_t r;
                while (n < (ssize_t)sizeof(buf) - 1 &&
                       (r = read(cfd, buf + n, sizeof(buf) - 1 - (size_t)n)) > 0) {
                    n += r;
                    if (memchr(buf, '\n', (size_t)n)) break;
                }
                if (n > 0) {
                    buf[n] = '\0';
                    char reply_buf[256];
                    const char *reply = "OK\n";
                    char *saveptr = NULL;
                    char *line = strtok_r(buf, "\n", &saveptr);
                    while (line) {
                        reply = handle_command(&app, line, reply_buf, sizeof(reply_buf));
                        line = strtok_r(NULL, "\n", &saveptr);
                    }
                    ssize_t wr = write(cfd, reply, strlen(reply));
                    (void)wr;
                }
                close(cfd);
            }
        }
    }

    unmap_surface(&app);
    free_base_cache(&app);
    if (app.cursor_surface) wl_surface_destroy(app.cursor_surface);
    if (app.cursor_theme) wl_cursor_theme_destroy(app.cursor_theme);
    if (app.pointer) wl_pointer_destroy(app.pointer);
    if (app.seat) wl_seat_destroy(app.seat);
    close(srv);
    unlink(sock_path);
    wl_display_disconnect(app.display);
    return 0;
}
