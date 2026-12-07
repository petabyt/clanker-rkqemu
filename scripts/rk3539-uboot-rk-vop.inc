/* Replace the HDMI VP0 register programming, not the clock framework or
 * the logo loader. This variant only accepts the control's EDID mode. */
#include "rk3539-rk-display.h"

static bool rk_diag_vop_selected(struct display_state *state)
{
	struct crtc_state *cstate = &state->crtc_state;
	const struct vop2_data *data = cstate->crtc->data;

	return data->version == VOP_VERSION_RK3538 && cstate->crtc_id == 0 &&
	       state->conn_state.type == DRM_MODE_CONNECTOR_HDMIA;
}

static bool rk_diag_vop_mode_ok(struct display_state *state)
{
	struct crtc_state *cstate = &state->crtc_state;
	struct connector_state *conn = &state->conn_state;
	const struct drm_display_mode *mode = &conn->mode;
	return !(conn->output_if != VOP_OUTPUT_IF_HDMI0 || cstate->dsc_enable ||
	    conn->bus_format != MEDIA_BUS_FMT_RGB888_1X24 ||
	    mode->crtc_clock != 148500 || mode->crtc_hdisplay != 1920 ||
	    mode->crtc_hsync_start != 2008 || mode->crtc_hsync_end != 2052 ||
	    mode->crtc_htotal != 2200 || mode->crtc_vdisplay != 1080 ||
	    mode->crtc_vsync_start != 1084 || mode->crtc_vsync_end != 1089 ||
	    mode->crtc_vtotal != 1125 ||
	    (mode->flags & (DRM_MODE_FLAG_PHSYNC | DRM_MODE_FLAG_PVSYNC |
	                    DRM_MODE_FLAG_INTERLACE | DRM_MODE_FLAG_DBLCLK)) !=
	        (DRM_MODE_FLAG_PHSYNC | DRM_MODE_FLAG_PVSYNC));
}

#ifndef RK_DIAG_VOP_PLANE_ONLY
static int rk_diag_vop_clock(struct display_state *state)
{
	struct crtc_state *cstate = &state->crtc_state;
	const struct drm_display_mode *mode = &state->conn_state.mode;
	struct clk pll = {0};
	struct ofnode_phandle_args args;
	int ret;

	if (!rk_diag_vop_mode_ok(state))
		return -EINVAL;

	ret = clk_get_by_name(cstate->dev, "dclk_vp0", &cstate->dclk);
	if (ret)
		return ret;
	ret = dev_read_phandle_with_args(cstate->dev, "assigned-clock-parents",
					"#clock-cells", 0, 0, &args);
	if (ret)
		return ret;
	ret = uclass_find_device_by_ofnode(UCLASS_CLK, args.node, &pll.dev);
	if (ret)
		return ret;
	vop2_clk_set_parent(&cstate->dclk, &pll);
	return vop2_clk_set_rate(&pll, mode->crtc_clock * 1000UL) == 148500000 ? 0 : -EIO;
}
#endif

static int rk_diag_vop_check_plane(struct display_state *state)
{
	struct crtc_state *c = &state->crtc_state;

	if (c->format != ROCKCHIP_FMT_ARGB8888 || !c->dma_addr ||
	    c->xvir != 640 || c->ymirror || c->rb_swap ||
	    c->src_rect.w != 640 || c->src_rect.h != 360 ||
	    c->src_rect.x || c->src_rect.y || c->crtc_rect.x || c->crtc_rect.y ||
	    c->crtc_rect.w != 1920 || c->crtc_rect.h != 1080)
		return -EINVAL;
	return 0;
}
