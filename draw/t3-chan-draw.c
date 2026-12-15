#define _GNU_SOURCE
#include <cairo/cairo.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
#include <wayland-client.h>

#include "xdg-shell-client-protocol.h"
#include "wlr-layer-shell-unstable-v1-client-protocol.h"

#define MAX_CMD 2048

typedef enum {
    SRC_NONE = 0,
    SRC_PNG,
    SRC_RAW_BGRA,
} SourceKind;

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
    bool visible;
    bool configured;

    SourceKind src_kind;
    char src_path[1024];
    int raw_w;
    int raw_h;
} App;

static volatile sig_atomic_t g_quit = 0;

static void on_sig(int sig) {
    (void)sig;
    g_quit = 1;
}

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
    if (app->display) wl_display_flush(app->display);
}

static void render_frame(App *app) {
    if (!app->surface || !app->configured || app->src_kind == SRC_NONE) return;

    int w = app->width > 0 ? app->width : (app->out_w / (app->out_scale > 0 ? app->out_scale : 1));
    int h = app->height > 0 ? app->height : (app->out_h / (app->out_scale > 0 ? app->out_scale : 1));
    if (w <= 0) w = 1920;
    if (h <= 0) h = 1080;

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

    memset(data, 0, size);

    if (app->src_kind == SRC_RAW_BGRA && app->raw_w == w && app->raw_h == h) {
        int sfd = open(app->src_path, O_RDONLY | O_CLOEXEC);
        if (sfd >= 0) {
            size_t got = 0;
            while (got < size) {
                ssize_t r = read(sfd, (unsigned char *)data + got, size - got);
                if (r <= 0) break;
                got += (size_t)r;
            }
            close(sfd);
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
                        (unsigned char *)data, CAIRO_FORMAT_ARGB32, w, h, (int)stride);
                    cairo_t *cr = cairo_create(dst_cs);
                    cairo_set_operator(cr, CAIRO_OPERATOR_SOURCE);
                    cairo_scale(cr, (double)w / (double)app->raw_w, (double)h / (double)app->raw_h);
                    cairo_set_source_surface(cr, src_cs, 0, 0);
                    cairo_paint(cr);
                    cairo_destroy(cr);
                    cairo_surface_destroy(dst_cs);
                    cairo_surface_destroy(src_cs);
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
                    (unsigned char *)data, CAIRO_FORMAT_ARGB32, w, h, (int)stride);
                cairo_t *cr = cairo_create(dst_cs);
                cairo_set_operator(cr, CAIRO_OPERATOR_SOURCE);
                if (pw != w || ph != h) {
                    cairo_scale(cr, (double)w / (double)pw, (double)h / (double)ph);
                }
                cairo_set_source_surface(cr, png, 0, 0);
                cairo_paint(cr);
                cairo_destroy(cr);
                cairo_surface_destroy(dst_cs);
            }
        }
        if (png) cairo_surface_destroy(png);
    }

    destroy_buffer(app);
    app->buffer = buf;
    app->shm_data = data;
    app->shm_size = size;

    struct wl_region *empty = wl_compositor_create_region(app->compositor);
    wl_surface_set_input_region(app->surface, empty);
    wl_region_destroy(empty);

    wl_surface_attach(app->surface, app->buffer, 0, 0);
    wl_surface_damage_buffer(app->surface, 0, 0, w, h);
    wl_surface_commit(app->surface);
    wl_display_flush(app->display);
}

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

static const char *handle_command(App *app, const char *line) {
    if (strncmp(line, "PING", 4) == 0) {
        return "OK\n";
    }
    if (strncmp(line, "CLEAR", 5) == 0 || strncmp(line, "HIDE", 4) == 0) {
        app->src_kind = SRC_NONE;
        app->src_path[0] = '\0';
        unmap_surface(app);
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
            ensure_surface(app);
            return "OK\n";
        }
        return "ERR bad RAW args\n";
    }
    return "ERR unknown command\n";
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
            printf("Usage: t3-chan-draw\nWayland wlr-layer-shell click-through screen annotation overlay for t3-chan.\n");
            return 0;
        }
        if (strcmp(argv[i], "-v") == 0 || strcmp(argv[i], "--version") == 0) {
            printf("t3-chan-draw 1.0.0\n");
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

    const char *runtime = getenv("XDG_RUNTIME_DIR");
    const char *rt = (runtime && *runtime) ? runtime : "/tmp";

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

    fprintf(stderr, "[t3-chan-draw] Listening on %s (output %dx%d scale %d)\n",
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
                    const char *reply = "OK\n";
                    char *saveptr = NULL;
                    char *line = strtok_r(buf, "\n", &saveptr);
                    while (line) {
                        reply = handle_command(&app, line);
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
    close(srv);
    unlink(sock_path);
    wl_display_disconnect(app.display);
    return 0;
}
