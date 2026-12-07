/* Diagnostic adaptation of rk/src/rk3539/hdmi.c display clocks/resets.
 * Only display-related gates and resets; no GPIO, USB, DDR or thermal setup.
 */
static inline void rk_diag_display_clock_reset(void)
{
	writel(0x0fc00140, (void *)0xfd000350UL);
	writel(0x00400000, (void *)0xfd000808UL);
	writel(0x000c0000, (void *)0xfd000818UL);
	writel(0x40000000, (void *)0xfd060304UL);
	writel(0x78380000, (void *)0xfd060800UL);
	writel(0x04000000, (void *)0xfd070804UL);
	writel(0x3c183c18, (void *)0xfd060a00UL);
	writel(0x00200020, (void *)0xfd070a04UL);
	mdelay(1);
	writel(0x3c180000, (void *)0xfd060a00UL);
	writel(0x00200000, (void *)0xfd070a04UL);
	asm volatile("dsb sy" ::: "memory");
}

static inline void rk_diag_display_pixel_reset(void)
{
	writel(0xc0004000, (void *)0xfd060300UL);
	writel(0x00200020, (void *)0xfd060a00UL);
	mdelay(1);
	writel(0x00200000, (void *)0xfd060a00UL);
	asm volatile("dsb sy" ::: "memory");
}
