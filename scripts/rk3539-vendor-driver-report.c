#include <stdint.h>

static void put(char c)
{
    /* BL31 has already configured UART2; never wait indefinitely on it. */
    volatile uint32_t *uart = (void *)(uintptr_t)0xfdc50000u;
    for (unsigned i = 0; i < 0x10000; i++) {
        if (uart[5] & (1u << 5)) {
            uart[0] = (uint8_t)c;
            break;
        }
    }
    register uint64_t x0 __asm__("x0") = 0xf0000000u;
    register uint64_t x1 __asm__("x1") = (uint8_t)c;
    __asm__ volatile("smc #0" : "+r"(x0), "+r"(x1) :: "memory");
}

static void word(uint32_t v)
{
    static const char digits[] = "0123456789abcdef";
    for (int n = 28; n >= 0; n -= 4) put(digits[(v >> n) & 15]);
}

static void recovery(void)
{
    register uint64_t x0 __asm__("x0") = 0xf0000001u;
    __asm__ volatile("dsb sy; smc #0" : "+r"(x0) :: "memory");
    for (;;) __asm__ volatile("wfe");
}

void vendor_driver_entered(void)
{
    const char *s = "RK-BL33-ENTER\n";
    while (*s) put(*s++);
}

void vendor_driver_checkpoint(uint32_t stage)
{
    const char *s = "RK-STAGE ";
    while (*s) put(*s++);
    word(stage);
    put('\n');
}

void vendor_driver_fault(uint64_t esr, uint64_t elr, uint64_t far)
{
    const char *s = "RK-BL33-FAULT ";
    while (*s) put(*s++);
    word((uint32_t)esr); put(' '); word((uint32_t)elr); put(' ');
    word((uint32_t)far); put('\n');
    recovery();
}

void vendor_driver_report(void)
{
    const char *s = "RK-BL33-RESULT ";
    while (*s) put(*s++);
    volatile uint32_t *record = (void *)(uintptr_t)0x03000000u;
    for (unsigned i = 0; i < 16; i++) {
        uint32_t v = record[i];
        word(v);
        put(i == 15 ? '\n' : ' ');
    }
    *(volatile uint32_t *)(uintptr_t)0x3de40000 = 0x3539;
    recovery();
}
