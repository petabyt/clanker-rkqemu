/* Native HDMI test: legacy KMS ioctls exercise Rockchip's atomic driver. */
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>
#include <drm.h>
#include <drm_mode.h>
#include <drm_fourcc.h>

#ifdef RK3539_KMS_XBGR
#define TEST_FORMAT DRM_FORMAT_XBGR8888
#define TEST_RED 0x000000ff
#else
#define TEST_FORMAT DRM_FORMAT_XRGB8888
#define TEST_RED 0x00ff0000
#endif

static void check(int ok, const char *what)
{
    if (!ok) {
        fprintf(stderr, "KMS: %s: %s\n", what, strerror(errno));
        exit(1);
    }
}

static uint32_t make_fb(int fd, unsigned w, unsigned h, uint32_t color)
{
    struct drm_mode_create_dumb dumb = { .width = w, .height = h, .bpp = 32 };
    struct drm_mode_map_dumb mapping = {};
    struct drm_mode_fb_cmd2 fb = {
        .width = w, .height = h, .pixel_format = TEST_FORMAT,
    };
    void *pixels;

    check(ioctl(fd, DRM_IOCTL_MODE_CREATE_DUMB, &dumb) == 0, "CREATE_DUMB");
    mapping.handle = dumb.handle;
    check(ioctl(fd, DRM_IOCTL_MODE_MAP_DUMB, &mapping) == 0, "MAP_DUMB");
    pixels = mmap(NULL, dumb.size, PROT_READ | PROT_WRITE, MAP_SHARED, fd,
                  mapping.offset);
    check(pixels != MAP_FAILED, "mmap");
    for (unsigned y = 0; y < h; y++) {
        uint32_t *row = (void *)((char *)pixels + y * dumb.pitch);
        for (unsigned x = 0; x < w; x++) {
            row[x] = color;
        }
    }
    munmap(pixels, dumb.size);
    fb.handles[0] = dumb.handle;
    fb.pitches[0] = dumb.pitch;
    check(ioctl(fd, DRM_IOCTL_MODE_ADDFB2, &fb) == 0, "ADDFB2");
    return fb.fb_id;
}

int main(void)
{
    uint32_t crtcs[16], connectors[16], encoders[16];
    struct drm_mode_modeinfo modes[64];
    struct drm_mode_card_res res = {
        .crtc_id_ptr = (uintptr_t)crtcs, .count_crtcs = 16,
        .connector_id_ptr = (uintptr_t)connectors, .count_connectors = 16,
    };
    struct drm_mode_get_connector conn;
    struct drm_mode_crtc crtc = { .mode_valid = 1, .count_connectors = 1 };
    struct drm_mode_crtc_page_flip flip = {
        .flags = DRM_MODE_PAGE_FLIP_EVENT, .user_data = 0x3539,
    };
    struct drm_event_vblank event;
    int fd = open("/dev/dri/card0", O_RDWR | O_CLOEXEC);
    struct pollfd pollfd = { .fd = fd, .events = POLLIN };

    check(fd >= 0, "open DRM card");
    check(ioctl(fd, DRM_IOCTL_MODE_GETRESOURCES, &res) == 0, "GETRESOURCES");
    errno = ENODEV;
    check(res.count_connectors <= 16 && res.count_crtcs == 1, "DRM resources");
    for (unsigned i = 0; i < res.count_connectors; i++) {
        /* A zero mode count on the first call triggers connector detection. */
        conn = (struct drm_mode_get_connector) { .connector_id = connectors[i] };
        check(ioctl(fd, DRM_IOCTL_MODE_GETCONNECTOR, &conn) == 0, "detect");
        if (conn.connector_type != DRM_MODE_CONNECTOR_HDMIA || conn.connection != 1) {
            continue;
        }
        conn = (struct drm_mode_get_connector) {
            .connector_id = connectors[i], .count_modes = 64,
            .modes_ptr = (uintptr_t)modes, .count_encoders = 16,
            .encoders_ptr = (uintptr_t)encoders,
        };
        check(ioctl(fd, DRM_IOCTL_MODE_GETCONNECTOR, &conn) == 0, "get HDMI modes");
        errno = ENODEV;
        check(conn.count_modes <= 64, "mode count");
        for (unsigned j = 0; j < conn.count_modes; j++) {
            if (modes[j].hdisplay == 1920 && modes[j].vdisplay == 1080 &&
                (modes[j].type & DRM_MODE_TYPE_PREFERRED)) {
                crtc.mode = modes[j];
                crtc.set_connectors_ptr = (uintptr_t)&connectors[i];
                break;
            }
        }
        break;
    }
    errno = ENODEV;
    check(crtc.set_connectors_ptr != 0, "preferred 1080p HDMI mode");
    crtc.crtc_id = flip.crtc_id = crtcs[0];
    crtc.fb_id = make_fb(fd, 1920, 1080, TEST_RED);
    flip.fb_id = make_fb(fd, 1920, 1080, 0x0000ff00);
    check(ioctl(fd, DRM_IOCTL_MODE_SETCRTC, &crtc) == 0, "SETCRTC");
    puts("RK3539_KMS_RED");
    fflush(stdout);
    check(getchar() == '\n', "wait for red capture");
    check(ioctl(fd, DRM_IOCTL_MODE_PAGE_FLIP, &flip) == 0, "PAGE_FLIP");
    errno = ETIMEDOUT;
    check(poll(&pollfd, 1, 3000) == 1, "wait for page-flip event");
    check(read(fd, &event, sizeof(event)) == sizeof(event) &&
          event.base.type == DRM_EVENT_FLIP_COMPLETE && event.user_data == flip.user_data,
          "validate page-flip event");
    puts("RK3539_KMS_GREEN");
    fflush(stdout);
    check(getchar() == '\n', "wait for green capture");
    close(fd);
    return 0;
}
