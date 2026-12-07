/* Diagnostic adaptation of rk/src/rk3539/hdmi.c's original PHY sequence.
 * Included after U-Boot's inno_read/inno_write/inno_update_bits definitions.
 * Deliberately limited to the two RGB modes supported by that rk diagnostic.
 */
static int rk_diag_phy_wait(struct inno_hdmi_phy *inno, unsigned int reg)
{
	for (unsigned int i = 0; i < 10; i++) {
		if (inno_read(inno, reg) & 1)
			return 0;
		udelay(1000);
	}
	return -ETIMEDOUT;
}

static int rk_diag_phy_start(struct inno_hdmi_phy *inno,
			     const struct pre_pll_config *cfg)
{
	bool mode_720p = cfg->pixclock == 74250000 && cfg->tmdsclock == 74250000;
	if (!mode_720p && !(cfg->pixclock == 148500000 && cfg->tmdsclock == 148500000))
		return -EINVAL;
	inno_write(inno, 0x02, 0x81);
	inno_write(inno, 0xb2, 0);
	inno_write(inno, 0xbe, 0);
	inno_update_bits(inno, 0xb0, 4, 4);
	inno_write(inno, 0xcc, 0x0f);
	inno_update_bits(inno, 0xa0, 3, 0);
	inno_write(inno, 0xa1, 1);
	inno_write(inno, 0xa2, 0xf0);
	inno_write(inno, 0xa3, 99);
	inno_write(inno, 0xa4, mode_720p ? 0x1a : 0x15);
	inno_write(inno, 0xa5, 0x41);
	inno_write(inno, 0xa6, mode_720p ? 0x64 : 0x42);
	inno_write(inno, 0xd1, 0);
	inno_write(inno, 0xd2, 0);
	inno_write(inno, 0xd3, 0);
	return rk_diag_phy_wait(inno, 0xa9);
}

static int rk_diag_phy_power_on(struct inno_hdmi_phy *inno)
{
	bool mode_720p = inno->pixclock == 74250000;
	if (!mode_720p && inno->pixclock != 148500000)
		return -EINVAL;
	inno_write(inno, 0xab, 1);
	inno_write(inno, 0xad, mode_720p ? 1 : 0);
	inno_write(inno, 0xaa, 0x0e);
	inno_write(inno, 0xac, mode_720p ? 20 : 10);
	inno_write(inno, 0xbf, 0x24);
	inno_write(inno, 0xc0, 0x44);
	for (unsigned i = 0xb5; i <= 0xb8; i++) inno_write(inno, i, 0x0f);
	for (unsigned i = 0xbb; i <= 0xbd; i++) inno_write(inno, i, 0);
	inno_write(inno, 0xb4, 7);
	inno_write(inno, 0xbe, 0x70);
	inno_write(inno, 0xb2, 0x0f);
	if (rk_diag_phy_wait(inno, 0xaf))
		return -ETIMEDOUT;
	inno_write(inno, 0xc7, 0x76);
	inno_write(inno, 0xc5, 0x83);
	for (unsigned i = 0xc8; i <= 0xcb; i++) inno_write(inno, i, 0x0a);
	inno_write(inno, 0xd8, mode_720p ? 2 : 1);
	inno_write(inno, 0xd9, mode_720p ? 0x80 : 0x40);
	inno_write(inno, 0x02, 0x80);
	inno_write(inno, 0x02, 0x81);
	return 0;
}
