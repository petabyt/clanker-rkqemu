/* Standalone ARM32 init helper: exercise ordinary DRM EDID-based modesetting. */
#include <drm/drm.h>
#include <drm/drm_mode.h>

void *memset(void *dst, int value, unsigned long n)
{
    unsigned char *p = dst;
    while (n--) *p++ = value;
    return dst;
}
void *memcpy(void *dst, const void *src, unsigned long n)
{
    unsigned char *d = dst;
    const unsigned char *s = src;
    while (n--) *d++ = *s++;
    return dst;
}
static long call6(long nr, long a, long b, long c, long d, long e, long f)
{
    register long r0 __asm__("r0") = a, r1 __asm__("r1") = b;
    register long r2 __asm__("r2") = c, r3 __asm__("r3") = d;
    register long r4 __asm__("r4") = e, r5 __asm__("r5") = f;
    register long r7 __asm__("r7") = nr;
    __asm__ volatile("svc 0" : "+r"(r0) : "r"(r1), "r"(r2), "r"(r3),
                     "r"(r4), "r"(r5), "r"(r7) : "memory", "cc");
    return r0;
}
#define CALL(n,a,b,c) call6(n,(long)(a),(long)(b),(long)(c),0,0,0)
#define PTR(p) ((unsigned long long)(unsigned long)(p))
static int logfd;
static void logmsg(const char *s)
{
    unsigned n = 0;
    while (s[n]) n++;
    CALL(4, logfd, s, n);
}
static void stop(const char *s)
{
    static const long delay[] = {1, 0};
    logmsg(s);
    for (;;) CALL(162, delay, 0, 0);
}
static int ctl(int fd, unsigned long op, void *arg)
{
    return CALL(54, fd, op, arg);
}
static unsigned crtcs[16], connectors[16], encoders[16], framebuffers[16], properties[128];
static unsigned long long property_values[128];
static struct drm_mode_modeinfo modes[64];
void _start(void)
{
    int fd, i, mi = 0;
    struct drm_mode_card_res res = {0};
    struct drm_mode_get_connector con = {0};
    struct drm_mode_create_dumb dumb = {0};
    struct drm_mode_map_dumb map = {0};
    struct drm_mode_fb_cmd fb = {0};
    struct drm_mode_crtc crtc = {0};
    unsigned *pixels, x, y;
    logfd = CALL(5, "/dev/kmsg", 1, 0);
    CALL(39, "/dev/dri", 0755, 0);
    CALL(14, "/dev/dri/card0", 0020000 | 0666, (226 << 8));
    fd = CALL(5, "/dev/dri/card0", 2, 0);
    if (fd < 0) stop("RK3539-KMS-FAIL open card\n");
    if (ctl(fd, DRM_IOCTL_MODE_GETRESOURCES, &res) < 0 ||
        !res.count_crtcs || !res.count_connectors ||
        res.count_crtcs > 16 || res.count_connectors > 16 ||
        res.count_encoders > 16 || res.count_fbs > 16)
        stop("RK3539-KMS-FAIL resources\n");
    res.crtc_id_ptr = PTR(crtcs);
    res.connector_id_ptr = PTR(connectors);
    res.encoder_id_ptr = PTR(encoders);
    res.fb_id_ptr = PTR(framebuffers);
    if (ctl(fd, DRM_IOCTL_MODE_GETRESOURCES, &res) < 0)
        stop("RK3539-KMS-FAIL resource list\n");
    for (i = 0; i < (int)res.count_connectors; i++) {
        con.connector_id = connectors[i];
        con.count_modes = 0;
        if (ctl(fd, DRM_IOCTL_MODE_GETCONNECTOR, &con) == 0 &&
            con.connector_type == DRM_MODE_CONNECTOR_HDMIA &&
            con.connection == 1 && con.count_modes && con.count_modes <= 64 &&
            con.count_encoders <= 16 && con.count_props <= 128)
            break;
    }
    if (i == (int)res.count_connectors) stop("RK3539-KMS-FAIL HDMI connector\n");
    con.modes_ptr = PTR(modes);
    con.encoders_ptr = PTR(encoders);
    con.props_ptr = PTR(properties);
    con.prop_values_ptr = PTR(property_values);
    if (ctl(fd, DRM_IOCTL_MODE_GETCONNECTOR, &con) < 0 || !con.count_modes)
        stop("RK3539-KMS-FAIL modes\n");
    for (i = 0; i < (int)con.count_modes; i++)
        if (modes[i].type & DRM_MODE_TYPE_PREFERRED) { mi = i; break; }
    dumb.width = modes[mi].hdisplay;
    dumb.height = modes[mi].vdisplay;
    dumb.bpp = 32;
    if (ctl(fd, DRM_IOCTL_MODE_CREATE_DUMB, &dumb) < 0)
        stop("RK3539-KMS-FAIL create dumb\n");
    fb.width = dumb.width; fb.height = dumb.height; fb.pitch = dumb.pitch;
    fb.bpp = 32; fb.depth = 24; fb.handle = dumb.handle;
    if (ctl(fd, DRM_IOCTL_MODE_ADDFB, &fb) < 0)
        stop("RK3539-KMS-FAIL addfb\n");
    map.handle = dumb.handle;
    if (ctl(fd, DRM_IOCTL_MODE_MAP_DUMB, &map) < 0)
        stop("RK3539-KMS-FAIL map dumb\n");
    pixels = (void *)call6(192, 0, dumb.size, 3, 1, fd, map.offset >> 12);
    if ((unsigned long)pixels >= 0xfffff000UL)
        stop("RK3539-KMS-FAIL mmap\n");
    for (y = 0; y < dumb.height; y++)
        for (x = 0; x < dumb.width; x++)
            pixels[y * (dumb.pitch / 4) + x] = x < dumb.width / 2 ? 0x001e6fb3 : 0x00ffffff;
    crtc.set_connectors_ptr = PTR(&con.connector_id);
    crtc.count_connectors = 1; crtc.crtc_id = crtcs[0]; crtc.fb_id = fb.fb_id;
    crtc.mode_valid = 1; crtc.mode = modes[mi];
    if (ctl(fd, DRM_IOCTL_MODE_SETCRTC, &crtc) < 0)
        stop("RK3539-KMS-FAIL setcrtc\n");
    stop("RK3539-KMS-OK\n");
}
