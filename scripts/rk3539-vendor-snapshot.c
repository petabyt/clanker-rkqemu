/* Called from vendor U-Boot at EL2; read known display registers, then recover. */
#include <stdint.h>
#include "../futo-bootloader/rk/src/rk3539/hdmi-snapshot.h"
#ifdef DIRECT_EL3
extern char rk3539_rig_usb_service, rk3539_usb_log_put;
#define USB_SERVICE ((void (*)(void))(uintptr_t)&rk3539_rig_usb_service)
#define USB_PUT ((void (*)(uint8_t))(uintptr_t)&rk3539_usb_log_put)
#endif

static void put(char c)
{
#ifdef DIRECT_EL3
    USB_SERVICE();
    USB_PUT((uint8_t)c);
    USB_SERVICE();
#else
    register uint64_t x0 __asm__("x0") = 0xf0000000u;
    register uint64_t x1 __asm__("x1") = (uint8_t)c;
    __asm__ volatile("smc #0" : "+r"(x0), "+r"(x1) :: "memory");
#endif
}

static void text(const char *s)
{
    while (*s) {
        put(*s++);
    }
}

static void hex(uint32_t value)
{
    const char digits[] = "0123456789abcdef";
    for (int n = 28; n >= 0; n -= 4) {
        put(digits[(value >> n) & 15]);
    }
}

void snapshot_main(void)
{
    static const uint32_t regs[] = {
        RK3539_HDMI_SNAPSHOT_REGS,
#ifdef SNAPSHOT_ESMART0
        0xfdbe1800, 0xfdbe1804, 0xfdbe1808, 0xfdbe181c,
        0xfdbe1828, 0xfdbe1830, 0xfdbe1834, 0xfdbe183c,
        0xfdbe18f4,
#endif
    };
    text("VENDOR-SNAPSHOT-BEGIN\n");
    for (unsigned i = 0; i < sizeof(regs) / sizeof(regs[0]); i++) {
        uint32_t value = *(volatile uint32_t *)(uintptr_t)regs[i];
        hex(regs[i]);
        put('=');
        hex(value);
        put('\n');
    }
#ifdef SNAPSHOT_FB_CRC
    const volatile uint32_t *check = (void *)(uintptr_t)0x03000000u;
    const unsigned slots[] = { 3, 5, 6 };
    for (unsigned i = 0; i < 3; i++) {
        text("fbcrc"); put('0' + i); put('='); hex(check[slots[i]]); put('\n');
    }
    text("hdmi-mon0="); hex(*(volatile uint32_t *)(uintptr_t)0xfdb00884u); put('\n');
    text("hdmi-mon1="); hex(*(volatile uint32_t *)(uintptr_t)0xfdb00888u); put('\n');
#endif
    text("VENDOR-SNAPSHOT-END\n");
#ifdef DIRECT_EL3_CONSOLE
    const volatile uint32_t *length = (void *)(uintptr_t)0x12000000u;
    const volatile uint8_t *buffer = (void *)(uintptr_t)0x12000004u;
    uint32_t count = *length;
    if (count > 4096) count = 4096;
    text("UBOOT-CONSOLE-BEGIN\n");
    for (uint32_t i = 0; i < count; i++) put(buffer[i]);
    text("\nUBOOT-CONSOLE-END\n");
#endif
    *(volatile uint32_t *)(uintptr_t)0x3de40000 = 0x3539;
#ifdef DIRECT_EL3
    for (;;) USB_SERVICE();
#else
    register uint64_t x0 __asm__("x0") = 0xf0000001u;
    __asm__ volatile("dsb sy; smc #0" : "+r"(x0) :: "memory");
    for (;;) {
        __asm__ volatile("wfe");
    }
#endif
}
