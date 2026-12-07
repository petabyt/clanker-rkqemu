#include <stdint.h>

static void text(const char *s)
{
    while (*s) {
        register uint64_t x0 __asm__("x0") = 0xf0000000u;
        register uint64_t x1 __asm__("x1") = (uint8_t)*s++;
        __asm__ volatile("smc #0" : "+r"(x0), "+r"(x1) :: "memory");
    }
}

void rk3539_hdmi_el2_main(void)
{
    text("RK-MINIMAL-WAIT\n");
    uint64_t start, now, frequency;
    __asm__ volatile("mrs %0, cntfrq_el0; isb; mrs %1, cntpct_el0" : "=r"(frequency), "=r"(start));
    do {
        __asm__ volatile("isb; mrs %0, cntpct_el0" : "=r"(now));
    } while (now - start < frequency * 2);
    text("RK-MINIMAL-DONE\n");
    volatile uint32_t *record = (void *)(uintptr_t)0x03000000u;
    for (unsigned i = 0; i < 16; i++) record[i] = 0;
    record[0] = 0x524b4844;
}
