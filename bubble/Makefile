CC ?= cc
WAYLAND_SCANNER ?= wayland-scanner
PKG_CONFIG ?= pkg-config

PROTO_XML := protocol/wlr-layer-shell-unstable-v1.xml
PROTO_HDR := wlr-layer-shell-unstable-v1-client-protocol.h
PROTO_SRC := wlr-layer-shell-unstable-v1-protocol.c

# Locate xdg-shell.xml from system wayland-protocols if needed, or rely on wl_output/xdg_popup types
XDG_SHELL_XML := $(shell $(PKG_CONFIG) --variable=pkgdatadir wayland-protocols 2>/dev/null)/stable/xdg-shell/xdg-shell.xml
XDG_HDR := xdg-shell-client-protocol.h
XDG_SRC := xdg-shell-protocol.c

CFLAGS_EXTRA := $(shell $(PKG_CONFIG) --cflags wayland-client cairo pangocairo)
LDFLAGS_EXTRA := $(shell $(PKG_CONFIG) --libs wayland-client cairo pangocairo) -lm

CFLAGS ?= -O2 -Wall -Wextra
ALL_CFLAGS := $(CFLAGS) $(CFLAGS_EXTRA)

.PHONY: all clean install

all: t3-chan-bubble

$(XDG_HDR):
	@test -r "$(XDG_SHELL_XML)" || { echo "ERROR: wayland-protocols (xdg-shell.xml) not found via pkg-config"; exit 1; }
	$(WAYLAND_SCANNER) client-header "$(XDG_SHELL_XML)" $@

$(XDG_SRC):
	@test -r "$(XDG_SHELL_XML)" || { echo "ERROR: wayland-protocols (xdg-shell.xml) not found via pkg-config"; exit 1; }
	$(WAYLAND_SCANNER) private-code "$(XDG_SHELL_XML)" $@

$(PROTO_HDR): $(PROTO_XML) $(XDG_HDR)
	$(WAYLAND_SCANNER) client-header "$(PROTO_XML)" $@

$(PROTO_SRC): $(PROTO_XML) $(PROTO_HDR)
	$(WAYLAND_SCANNER) private-code "$(PROTO_XML)" $@

t3-chan-bubble: t3-chan-bubble.c $(PROTO_HDR) $(PROTO_SRC) $(XDG_HDR) $(XDG_SRC)
	$(CC) $(ALL_CFLAGS) -o $@ t3-chan-bubble.c $(PROTO_SRC) $(XDG_SRC) $(LDFLAGS_EXTRA)

install: t3-chan-bubble
	install -Dm755 t3-chan-bubble "$${PREFIX:-$(HOME)/.local}/bin/t3-chan-bubble"

clean:
	rm -f t3-chan-bubble $(PROTO_HDR) $(PROTO_SRC) $(XDG_HDR) $(XDG_SRC)
