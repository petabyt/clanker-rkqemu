/* Diagnostic hooks for the pinned Rockchip source build only. */
#ifndef RK3539_UBOOT_DISPLAY_TRACE_H
#define RK3539_UBOOT_DISPLAY_TRACE_H

#define RK3539_TRACE_BASE 0x13000000UL
#define RK3539_TRACE_MAGIC 0x35395452U
#define RK3539_TRACE_CAPACITY 4096U

static inline void rk3539_trace_init(void)
{
	volatile unsigned int *p = (void *)RK3539_TRACE_BASE;
	p[0] = RK3539_TRACE_MAGIC;
	p[1] = 0; /* stored records */
	p[2] = 0; /* dropped records */
	p[3] = 0;
}

static inline void rk3539_trace_write(unsigned long address, unsigned int value)
{
	volatile unsigned int *p = (void *)RK3539_TRACE_BASE;
	unsigned int count = p[1];
	if (p[0] != RK3539_TRACE_MAGIC)
		return;
	if (count >= RK3539_TRACE_CAPACITY) {
		p[2]++;
		return;
	}
	p[4 + 2 * count] = address;
	p[5 + 2 * count] = value;
	p[1] = count + 1;
}

#endif
