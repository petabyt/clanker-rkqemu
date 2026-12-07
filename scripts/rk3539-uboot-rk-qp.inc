/* RGB TMDS link/packet sequence from rk/src/rk3539/hdmi.c, adapted to
 * U-Boot's existing QP and PHY interfaces. Keep native U-Boot HPD/EDID.
 */
static int rk_diag_qp_setup(struct dw_hdmi_qp *hdmi,
			    struct rockchip_connector *conn,
			    struct drm_display_mode *mode,
			    struct display_state *state)
{
	bool hdmi_sink = hdmi->sink_is_hdmi;
	bool mode_720p = mode->clock == 74250;
	int ret;
	if (!mode_720p && mode->clock != 148500)
		return -EINVAL;
	if (!hdmi_bus_fmt_is_rgb(hdmi->hdmi_data.enc_out_bus_format))
		return -EINVAL;
	hdmi->phy.ops->set_pll(conn, hdmi->rk_hdmi, state, mode->clock * 1000);
	dw_hdmi_qp_set_grf_cfg(hdmi->rk_hdmi);
#ifdef RK_DIAG_QP_HDCP
	hdmi_modb(hdmi, 1, 1, 0x8e0);
	if (hdmi_sink)
		hdmi_modb(hdmi, 0x200, 0x300, 0x864);
#endif
#ifdef RK_DIAG_QP_FLT_RESET
	if (hdmi_sink)
		hdmi_writel(hdmi, 0, FLT_CONFIG0);
#endif
	hdmi_writel(hdmi, 0, 0x960); /* no scrambling */
	hdmi_modb(hdmi, hdmi_sink ? 0 : 0x10, 0x111, 0x968);
	hdmi_writel(hdmi, 0, 0xaa8);
#ifdef RK_DIAG_QP_EARLY_AVI
	if (hdmi_sink)
		hdmi_config_AVI(hdmi, mode);
#ifdef RK_DIAG_QP_UBOOT_PACKETS
	if (hdmi_sink) {
		hdmi_config_vendor_specific_infoframe(hdmi, mode);
		hdmi_config_CVTEM(hdmi, dw_hdmi_rockchip_get_link_cfg(hdmi->rk_hdmi));
	}
#endif
#endif
	/* rk enables AVP before powering the PHY; late AVI follows PHY. */
	hdmi_modb(hdmi, 0, 1 << 6, 0x44);
	ret = hdmi->phy.ops->init(conn, hdmi->rk_hdmi, state);
	if (ret)
		return ret;
	hdmi->phy.enabled = true;
	if (hdmi_sink) {
#ifdef RK_DIAG_QP_AVMUTE_DELAY
		/* Match dw_hdmi_setup(): wait after PHY initialization. */
		mdelay(50);
#endif
		hdmi_writel(hdmi, 2, 0xaac);
		hdmi_modb(hdmi, 1 << 3, 1 << 3, 0xaa8);
#ifndef RK_DIAG_QP_EARLY_AVI
		hdmi_writel(hdmi, 0x000d0200, 0xbe0);
		hdmi_writel(hdmi, mode_720p ? 0x08200043 : 0x00281027, 0xbe4);
		hdmi_writel(hdmi, mode_720p ? 4 : 16, 0xbe8);
		hdmi_writel(hdmi, 0, 0xbec);
		hdmi_writel(hdmi, 0, 0xbf0);
		hdmi_modb(hdmi, 1 << 13, 1 << 13, 0xaa8);
#endif
	}
	return 0;
}
