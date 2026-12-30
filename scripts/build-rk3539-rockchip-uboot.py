#!/usr/bin/env python3
"""Build the RAM-only RK3538 source U-Boot display diagnostic bundle."""
import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
PIN = '18e35f2e75dd2c97c704c8a52ee9bffeef239165'
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--source', type=Path, required=True, help='Rockchip v5 git checkout')
parser.add_argument('--output', type=Path, required=True, help='new bundle directory')
parser.add_argument('--rig-elf', type=Path, required=True)
parser.add_argument('--trace-display', action='store_true', help='instrument selected display-driver writes into RAM')
parser.add_argument('--skip-soc-id', action='store_true', help='diagnostic: skip rk3538.c OTP-based SoC identification')
parser.add_argument('--rk-phy', action='store_true', help='replace RK3528 PHY operations with original rk diagnostic sequence')
parser.add_argument('--rk-vop', action='store_true', help='replace VOP programming in the working rk QP/PHY hybrid')
parser.add_argument('--rk-vop-plane', action='store_true', help='replace only ESmart0 plane programming in the working rk QP/PHY hybrid')
parser.add_argument('--rk-vop-plane-enable-last', action='store_true', help='plane-only variant with final geometry before enabling ESmart0')
parser.add_argument('--rk-vop-plane-ctrl0-native', action='store_true', help='match native ESmart0 CTRL0 in the enable-last variant')
parser.add_argument('--rk-vop-plane-geometry', action='store_true', help='keep native ESmart0 setup and use rk only for the framebuffer geometry writes')
parser.add_argument('--rk-vop-plane-native-port', action='store_true', help='use rk port of native ESmart0 window setup')
parser.add_argument('--snapshot-esmart0', action='store_true', help='include ESmart0 pitch and scaler in the USB snapshot')
parser.add_argument('--rk-qp-clock', action='store_true', help='use rk QP and display-specific clock/reset sequences')
parser.add_argument('--rk-qp', action='store_true', help='use rk QP sequence with unmodified U-Boot display clocks/resets')
parser.add_argument('--rk-qp-avmute-delay', action='store_true', help='add U-Boot 50 ms PHY-to-AVMUTE delay to rk QP')
parser.add_argument('--rk-qp-early-avi', action='store_true', help='use U-Boot AVI setup before PHY with the AVMUTE delay')
parser.add_argument('--rk-qp-uboot-packets', action='store_true', help='restore U-Boot vendor and CVTEM packet initialization')
parser.add_argument('--rk-qp-flt-reset', action='store_true', help='restore U-Boot FRL training configuration reset')
parser.add_argument('--omit-qp-hdcp-writes', action='store_true', help='omit QP HDCP bypass and rekey accesses from stock U-Boot setup')
parser.add_argument('--rk-qp-hdcp', action='store_true', help='include HDCP bypass and rekey accesses in rk QP transplant')
parser.add_argument('--full-rk-display', action='store_true', help='disable U-Boot display and invoke actual rk display diagnostic')
parser.add_argument('--full-resolution-logo', action='store_true', help='use a native 1920x1080 RAM logo with stock U-Boot display')
parser.add_argument('--linux-fit', action='store_true', help='experimental BL33: display logo from RAM, then boot the RAM Linux FIT')
parser.add_argument('--usb-console', action='store_true', help='mirror BL33 console characters through the retained EL3 USB service')
parser.add_argument('--emmc-probe', action='store_true', help='run a read-only eMMC/GPT probe instead of booting Linux')
parser.add_argument('--emmc-tiny-boot', action='store_true', help='read tiny-fit from eMMC and boot it after probing')
parser.add_argument('--emmc-fhs-boot', action='store_true', help='read fhs-fit from eMMC and boot the FHS root filesystem')
parser.add_argument('--fhs-otg-kernel', action='store_true', help='boot an OTG-staged kernel FIT with the eMMC FHS ramdisk')
parser.add_argument('--fhs-ram-diagnostic', action='store_true', help='use the OTG FIT ramdisk and mask the graphical server')
parser.add_argument('--fhs-diagnostic-graphics', action='store_true', help='allow Fiat Lux during the RAM diagnostic')
parser.add_argument('--fhs-keyboard-delay', action='store_true', help='wait before Linux so OTG can be replaced by a keyboard')
parser.add_argument('--fhs-ram-firmware', action='store_true', help='load diagnostic firmware from /run/firmware')
parser.add_argument('--full-rk-vop-coherency', action='store_true', help='group U-Boot-derived rk VOP mixer, matching pattern and framebuffer cache clean')
parser.add_argument('--full-rk-hybrid-sequence', action='store_true', help='use the working hybrid PHY routines and VP0/PLL sequencing in rk')
parser.add_argument('--full-rk-native-plane', action='store_true', help='use the hybrid-validated native ESmart0 port in full rk')
parser.add_argument('--full-rk-native-global', action='store_true', help='test grouped native VOP2 global setup and framebuffer CRC')
args = parser.parse_args()
if args.rk_vop_plane_ctrl0_native and not args.rk_vop_plane_enable_last:
    parser.error('--rk-vop-plane-ctrl0-native requires --rk-vop-plane-enable-last')
if args.rk_vop_plane_enable_last:
    args.rk_vop_plane = True
if args.usb_console and not args.linux_fit:
    parser.error('--usb-console requires --linux-fit and its BL31 EL3 service')
if args.emmc_probe and not args.usb_console:
    parser.error('--emmc-probe requires --usb-console and --linux-fit')
if args.emmc_tiny_boot and not args.emmc_probe:
    parser.error('--emmc-tiny-boot requires --emmc-probe')
if args.emmc_fhs_boot and (not args.emmc_probe or args.emmc_tiny_boot):
    parser.error('--emmc-fhs-boot requires --emmc-probe and excludes --emmc-tiny-boot')
if args.fhs_otg_kernel and not args.emmc_fhs_boot:
    parser.error('--fhs-otg-kernel requires --emmc-fhs-boot')
if args.fhs_ram_diagnostic and not args.fhs_otg_kernel:
    parser.error('--fhs-ram-diagnostic requires --fhs-otg-kernel')
if args.fhs_diagnostic_graphics and not args.fhs_ram_diagnostic:
    parser.error('--fhs-diagnostic-graphics requires --fhs-ram-diagnostic')
if args.fhs_keyboard_delay and not args.fhs_ram_diagnostic:
    parser.error('--fhs-keyboard-delay requires --fhs-ram-diagnostic')
if args.fhs_ram_firmware and not args.fhs_ram_diagnostic:
    parser.error('--fhs-ram-firmware requires --fhs-ram-diagnostic')
if args.linux_fit and (args.full_rk_display or args.rk_phy or args.rk_qp or args.rk_qp_clock or args.skip_soc_id or args.omit_qp_hdcp_writes or args.rk_vop or args.full_resolution_logo):
    parser.error('--linux-fit requires the unmodified 640x360 source U-Boot display path')
if sum((args.rk_vop, args.rk_vop_plane, args.rk_vop_plane_geometry, args.rk_vop_plane_native_port)) > 1:
    parser.error('rk VOP substitution variants are mutually exclusive')
if (args.rk_vop or args.rk_vop_plane or args.rk_vop_plane_geometry or args.rk_vop_plane_native_port) and not (args.rk_phy and args.rk_qp and args.rk_qp_hdcp and
                        not (args.full_resolution_logo or args.skip_soc_id)):
    parser.error('rk VOP options require the working QP/PHY hybrid and its 640x360 logo')
if args.full_rk_hybrid_sequence and not args.full_rk_display:
    parser.error('--full-rk-hybrid-sequence requires --full-rk-display')
if args.full_rk_native_plane and not args.full_rk_hybrid_sequence:
    parser.error('--full-rk-native-plane requires --full-rk-hybrid-sequence')
if args.full_rk_native_global and not args.full_rk_native_plane:
    parser.error('--full-rk-native-global requires --full-rk-native-plane')
if args.full_rk_vop_coherency and not args.full_rk_display:
    parser.error('--full-rk-vop-coherency requires --full-rk-display')
if args.full_resolution_logo and (args.full_rk_display or args.rk_qp or args.rk_qp_clock or args.rk_phy or args.skip_soc_id or args.omit_qp_hdcp_writes):
    parser.error('--full-resolution-logo requires the stock U-Boot display baseline')
if args.full_rk_display and (args.rk_qp or args.rk_qp_clock or args.rk_phy or args.skip_soc_id or args.omit_qp_hdcp_writes):
    parser.error('--full-rk-display excludes U-Boot display substitution variants')
if args.rk_qp_hdcp and not args.rk_qp_flt_reset:
    parser.error('--rk-qp-hdcp requires --rk-qp-flt-reset')
if args.omit_qp_hdcp_writes and (args.rk_qp or args.rk_qp_clock or args.rk_phy or args.skip_soc_id):
    parser.error('--omit-qp-hdcp-writes requires the otherwise unmodified U-Boot display baseline')
if args.rk_qp_flt_reset and not args.rk_qp_uboot_packets:
    parser.error('--rk-qp-flt-reset requires --rk-qp-uboot-packets')
if args.rk_qp_uboot_packets and not args.rk_qp_early_avi:
    parser.error('--rk-qp-uboot-packets requires --rk-qp-early-avi')
if args.rk_qp_early_avi and not (args.rk_qp and args.rk_qp_avmute_delay):
    parser.error('--rk-qp-early-avi requires --rk-qp and --rk-qp-avmute-delay')
if args.rk_qp_avmute_delay and not args.rk_qp:
    parser.error('--rk-qp-avmute-delay requires --rk-qp')
if args.rk_qp and args.rk_qp_clock:
    parser.error('--rk-qp and --rk-qp-clock are mutually exclusive')
source = args.source.resolve()
if args.output.exists():
    parser.error('output already exists')
revision = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip()
if revision != PIN:
    raise SystemExit(f'expected source revision {PIN}, got {revision}')

def run(*cmd, **kwargs):
    subprocess.run(list(map(str, cmd)), check=True, **kwargs)

def replace(path, old, new):
    text = path.read_text()
    if text.count(old) != 1:
        raise ValueError(f'unexpected source structure: {path}')
    path.write_text(text.replace(old, new))

with tempfile.TemporaryDirectory(prefix='rk3539-source-uboot-') as directory:
    tmp = Path(directory)
    src, out = tmp / 'src', tmp / 'out'
    src.mkdir(); out.mkdir()
    archive = subprocess.Popen(['git', '-C', str(source), 'archive', PIN], stdout=subprocess.PIPE)
    try:
        run('tar', '-x', '-C', src, stdin=archive.stdout)
    finally:
        archive.stdout.close()
    if archive.wait() != 0:
        raise RuntimeError('git archive failed')
    if args.full_rk_display:
        display = src / 'drivers/video/drm/rockchip_display.c'
        replace(display, 'static int rockchip_display_probe(struct udevice *dev)\n{',
                'static int rockchip_display_probe(struct udevice *dev)\n{\n\treturn -ENODEV; /* rk owns display initialization */')
        replace(display, 'int rockchip_show_logo(void)\n{',
                'int rockchip_show_logo(void)\n{\n\treturn 0; /* no U-Boot display setup */')
    if args.linux_fit:
        replace(src / 'boot/bootm.c',
                '\tif (!strcmp(env_get("devtype"), "usb"))',
                '\tif (env_get("devtype") && !strcmp(env_get("devtype"), "usb"))')
        # The Rockchip board wrapper redirects FITs to boot_fit and asks its
        # resource reader for a separate DTB. Our standard RAM FIT contains
        # its own FDT and must use the normal U-Boot bootm FIT implementation.
        replace(src / 'arch/arm/mach-rockchip/bootm.c',
                '#ifdef CONFIG_FIT\n\tif (format == IMAGE_FORMAT_FIT) {',
                '#if defined(CONFIG_FIT) && !defined(CONFIG_RK3539_RAM_LOGO_DIAG)\n\tif (format == IMAGE_FORMAT_FIT) {')
        replace(src / 'arch/arm/mach-rockchip/bootm.c',
                'static int bootm_image_populate_dtb(void *img)',
                'static __maybe_unused int bootm_image_populate_dtb(void *img)')
        replace(src / 'boot/image-fit.c',
                '\tret = fit_image_get_load(fit, noffset, &load);\n\tif (ret < 0)\n\t\treturn ret;',
                '\tret = fit_image_get_load(fit, noffset, &load);\n\tif (ret < 0)\n\t\tload = 0; /* optional load addresses are handled below */')
    if args.usb_console:
        console = src / 'common/console.c'
        replace(console, 'void putc(const char c)\n{', '''static void rk3539_usb_putchar(unsigned char c)
{
	register unsigned long x0 asm("x0") = 0xf0000000UL;
	register unsigned long x1 asm("x1") = c;

	asm volatile("smc #0" : "+r" (x0), "+r" (x1) : :
		     "x2", "x3", "x4", "x5", "x6", "x7", "x8", "x9", "x10",
		     "x11", "x12", "x13", "x14", "x15", "x16", "x17", "memory", "cc");
}

void putc(const char c)
{
	rk3539_usb_putchar(c);''')
        replace(console, '#else\nvoid puts(const char *s)\n{', '''#else
void puts(const char *s)
{
	const char *p;

	for (p = s; *p; p++)
		rk3539_usb_putchar(*p);''')
    if args.omit_qp_hdcp_writes:
        qp_source = src / 'drivers/video/drm/dw_hdmi_qp.c'
        replace(qp_source, '\thdmi_modb(hdmi, HDCP2_BYPASS, HDCP2_BYPASS, HDCP2LOGIC_CONFIG0);',
                '\t/* Diagnostic: omit previously faulting HDCP2 access. */')
        replace(qp_source, '\t\thdmi_modb(hdmi, KEEPOUT_REKEY_ALWAYS, KEEPOUT_REKEY_CFG, FRAME_COMPOSER_CONFIG9);',
                '\t\t/* Diagnostic: omit previously faulting rekey access. */')
    if args.rk_qp_clock:
        drm = src / 'drivers/video/drm'
        (drm / 'rk3539-uboot-rk-clock.inc').write_bytes(
            (ROOT / 'scripts/rk3539-uboot-rk-clock.inc').read_bytes())
        replace(drm / 'rockchip_display.c', '#define DRIVER_VERSION\t"v1.0.1"',
                '#include "rk3539-uboot-rk-clock.inc"\n\n#define DRIVER_VERSION\t"v1.0.1"')
        replace(drm / 'rockchip_display.c', '\tif (crtc_funcs->preinit) {',
                '\tif (conn_state->type == DRM_MODE_CONNECTOR_HDMIA)\n\t\trk_diag_display_clock_reset();\n\n\tif (crtc_funcs->preinit) {')
        replace(drm / 'rockchip_vop2.c', '/* System registers definition */',
                '#include "rk3539-uboot-rk-clock.inc"\n\n/* System registers definition */')
        replace(drm / 'rockchip_vop2.c', '\tdclk_rate = vop2_ops->setup_interface(state);',
                '\tdclk_rate = vop2_ops->setup_interface(state);\n\tif (cstate->crtc_id == 0 && conn_state->type == DRM_MODE_CONNECTOR_HDMIA)\n\t\trk_diag_display_pixel_reset();')
    if args.rk_qp or args.rk_qp_clock:
        drm = src / 'drivers/video/drm'
        qp = (ROOT / 'scripts/rk3539-uboot-rk-qp.inc').read_bytes()
        if args.rk_qp_avmute_delay:
            qp = b'#define RK_DIAG_QP_AVMUTE_DELAY 1\n' + qp
        if args.rk_qp_early_avi:
            qp = b'#define RK_DIAG_QP_EARLY_AVI 1\n' + qp
        if args.rk_qp_uboot_packets:
            qp = b'#define RK_DIAG_QP_UBOOT_PACKETS 1\n' + qp
        if args.rk_qp_flt_reset:
            qp = b'#define RK_DIAG_QP_FLT_RESET 1\n' + qp
        if args.rk_qp_hdcp:
            qp = b'#define RK_DIAG_QP_HDCP 1\n' + qp
        (drm / 'rk3539-uboot-rk-qp.inc').write_bytes(qp)
        replace(drm / 'dw_hdmi_qp.c', 'static int dw_hdmi_setup(struct dw_hdmi_qp *hdmi,',
                '#include "rk3539-uboot-rk-qp.inc"\n\nstatic int dw_hdmi_setup(struct dw_hdmi_qp *hdmi,')
        replace(drm / 'dw_hdmi_qp.c',
                'struct display_state *state)\n{\n\tint ret;\n\tvoid *data = hdmi->plat_data->phy_data;',
                'struct display_state *state)\n{\n\treturn rk_diag_qp_setup(hdmi, conn, mode, state);\n\tint ret;\n\tvoid *data = hdmi->plat_data->phy_data;')
    if args.rk_phy:
        path = src / 'drivers/video/drm/rockchip-inno-hdmi-phy.c'
        (src / 'drivers/video/drm/rk3539-uboot-rk-phy.inc').write_bytes(
            (ROOT / 'scripts/rk3539-uboot-rk-phy.inc').read_bytes())
        replace(path, 'static int\ninno_hdmi_phy_rk3528_power_on(',
                '#include "rk3539-uboot-rk-phy.inc"\n\nstatic int\ninno_hdmi_phy_rk3528_power_on(')
        replace(path,
                'inno_hdmi_phy_rk3528_power_on(struct inno_hdmi_phy *inno,\n\t\t\t      const struct post_pll_config *cfg,\n\t\t\t      const struct phy_config *phy_cfg)\n{',
                'inno_hdmi_phy_rk3528_power_on(struct inno_hdmi_phy *inno,\n\t\t\t      const struct post_pll_config *cfg,\n\t\t\t      const struct phy_config *phy_cfg)\n{\n\treturn rk_diag_phy_power_on(inno);')
        replace(path,
                'inno_hdmi_phy_rk3528_pre_pll_update(struct inno_hdmi_phy *inno,\n\t\t\t\t    const struct pre_pll_config *cfg)\n{',
                'inno_hdmi_phy_rk3528_pre_pll_update(struct inno_hdmi_phy *inno,\n\t\t\t\t    const struct pre_pll_config *cfg)\n{\n\treturn rk_diag_phy_start(inno, cfg);')
    if args.rk_vop or args.rk_vop_plane or args.rk_vop_plane_geometry or args.rk_vop_plane_native_port:
        drm = src / 'drivers/video/drm'
        rk = ROOT / 'futo-bootloader/rk/src'
        path = drm / 'rockchip_vop2.c'
        (drm / 'rk3539-uboot-rk-vop.inc').write_bytes((ROOT / 'scripts/rk3539-uboot-rk-vop.inc').read_bytes())
        (drm / 'rk3539-rk-display.h').write_text((rk / 'rk3539/display.h').read_text().replace(
            '#include <stdbool.h>\n#include <stdint.h>', '#include <linux/types.h>'))
        vop = (rk / 'rk3588/vop2.c').read_text()
        vop = vop[vop.index('struct __attribute__'):vop.index('/* Hardware diagnostic: show VP0')]
        vop = vop.replace('static void set_layer_port(', 'static __maybe_unused void set_layer_port(')
        (drm / 'rk3539-rk-vop.c').write_text('''#include <common.h>
#include "rk3539-rk-display.h"
#define RK3539_HDMI_STOCK_DITHER
#define RK3539_HDMI_STOCK_FB
#define RK3539_HDMI_VOP_SCALE
#define RK3539_HDMI_HYBRID_SEQUENCE
''' + ('#define RK3539_HDMI_NATIVE_PLANE_PORT\n' if args.rk_vop_plane_native_port else '') + (f'#define RK3539_HDMI_VOP_ENABLE_LAST\n#define RK3539_HDMI_PLANE_CTRL0 {0 if args.rk_vop_plane_ctrl0_native else 4}\n'
       if args.rk_vop_plane_enable_last else '') + vop)
        scaler = (rk / 'rk3539/vop2-scale.c').read_text().replace('#include "early.h"',
            '#include <common.h>\n#include <asm/io.h>\n#define rk3539_write32(addr, val) writel((val), (void *)(addr))')
        (drm / 'rk3539-rk-scale.c').write_text(scaler)
        with (drm / 'Makefile').open('a') as makefile:
            makefile.write('\nobj-y += rk3539-rk-vop.o rk3539-rk-scale.o\n')
    if args.rk_vop_plane or args.rk_vop_plane_geometry or args.rk_vop_plane_native_port:
        replace(path, 'static int vop2_set_smart_win(struct display_state *state, struct vop2_win_data *win)',
                '#define RK_DIAG_VOP_PLANE_ONLY\n#include "rk3539-uboot-rk-vop.inc"\n\n'
                'static int vop2_set_smart_win(struct display_state *state, struct vop2_win_data *win)')
    if args.rk_vop_plane_native_port:
        replace(path, '#define RK_DIAG_VOP_PLANE_ONLY\n#include "rk3539-uboot-rk-vop.inc"',
                '#define RK_DIAG_VOP_PLANE_ONLY\n#define RK3539_HDMI_NATIVE_PLANE_PORT\n#include "rk3539-uboot-rk-vop.inc"')
        replace(path, '\tif (vop2_is_mirror_win(win)) {', '''\tif (rk_diag_vop_selected(state) && win->phys_id == ROCKCHIP_VOP2_ESMART0) {
		if (cstate->splice_mode || !rk_diag_vop_mode_ok(state) || rk_diag_vop_check_plane(state))
			return -EINVAL;
		rk3539_vop2_native_plane((uintptr_t)vop2->regs, vop2->regsbak, cstate->dma_addr, true);
		printf("rk ESmart0 plane programmed (native port)\\n");
		return 0;
	}
	if (vop2_is_mirror_win(win)) {''')
    if args.rk_vop_plane_geometry:
        replace(path, '''\tvop2_writel(vop2, RK3568_ESMART0_REGION0_VIR + win_offset, xvir);
	vop2_writel(vop2, RK3568_ESMART0_REGION0_YRGB_MST + win_offset,
		    cstate->dma_addr + splice_yrgb_offset);

	vop2_writel(vop2, RK3568_ESMART0_REGION0_ACT_INFO + win_offset,
		    act_info);
	vop2_writel(vop2, RK3568_ESMART0_REGION0_DSP_INFO + win_offset,
		    dsp_info);
	vop2_writel(vop2, RK3568_ESMART0_REGION0_DSP_ST + win_offset, dsp_st);''', '''\tif (rk_diag_vop_selected(state) && win->phys_id == ROCKCHIP_VOP2_ESMART0) {
		if (cstate->splice_mode || !rk_diag_vop_mode_ok(state) ||
		    rk_diag_vop_check_plane(state))
			return -EINVAL;
		rk3539_vop2_primary_geometry((uintptr_t)vop2->regs, cstate->dma_addr,
					     xvir, act_info, dsp_info, dsp_st);
		printf("rk ESmart0 plane programmed (geometry only)\\n");
	} else {
		vop2_writel(vop2, RK3568_ESMART0_REGION0_VIR + win_offset, xvir);
		vop2_writel(vop2, RK3568_ESMART0_REGION0_YRGB_MST + win_offset,
			    cstate->dma_addr + splice_yrgb_offset);
		vop2_writel(vop2, RK3568_ESMART0_REGION0_ACT_INFO + win_offset, act_info);
		vop2_writel(vop2, RK3568_ESMART0_REGION0_DSP_INFO + win_offset, dsp_info);
		vop2_writel(vop2, RK3568_ESMART0_REGION0_DSP_ST + win_offset, dsp_st);
	}''')
    if args.rk_vop_plane:
        replace(path, '\tif (vop2_is_mirror_win(win)) {', '''\tif (rk_diag_vop_selected(state) && win->phys_id == ROCKCHIP_VOP2_ESMART0) {
		if (cstate->splice_mode || !rk_diag_vop_mode_ok(state) ||
		    rk_diag_vop_check_plane(state))
			return -EINVAL;
		rk3539_vop2_primary((uintptr_t)vop2->regs, cstate->dma_addr, crtc_w, crtc_h);
		printf("rk ESmart0 plane programmed%s\\n", "''' +
                (' (enable last)' if args.rk_vop_plane_enable_last else '') +
                (' (native CTRL0)' if args.rk_vop_plane_ctrl0_native else '') + '''");
		return 0;
	}

	if (vop2_is_mirror_win(win)) {''')
    if args.rk_vop:
        replace(path, 'static int rockchip_vop2_preinit(struct display_state *state)',
                'static bool rk_diag_vop_selected(struct display_state *state);\n\nstatic int rockchip_vop2_preinit(struct display_state *state)')
        replace(path, '\tvop2_global_initial(rockchip_vop2, state);',
                '\tif (!rk_diag_vop_selected(state))\n\t\tvop2_global_initial(rockchip_vop2, state);')
        replace(path, 'static int rockchip_vop2_init(struct display_state *state)',
                '#include "rk3539-uboot-rk-vop.inc"\n\nstatic int rockchip_vop2_init(struct display_state *state)')
        for signature, code in (
            ('init(struct display_state *state)', 'return rk_diag_vop_clock(state);'),
            ('plane_check(struct display_state *state)', 'return rk_diag_vop_check_plane(state);'),
            ('set_plane(struct display_state *state, bool reserved_plane)', 'return reserved_plane ? 0 : rk_diag_vop_check_plane(state);'),
            ('prepare(struct display_state *state)', 'return 0;'),
            ('enable(struct display_state *state)', '''{
		struct crtc_state *c = &state->crtc_state;
		struct vop2 *v = c->private;

		rk3539_vop2_hdmi((uintptr_t)v->regs, c->dma_addr, false);
		asm volatile("dsb sy" ::: "memory");
		v->active_vp_mask |= BIT(0);
		return 0;
	}'''),
        ):
            marker = f'static int rockchip_vop2_{signature}\n{{'
            replace(path, marker, marker + '\n\tif (rk_diag_vop_selected(state))\n\t\t' + code)
    if args.skip_soc_id:
        replace(src / 'arch/arm/mach-rockchip/rk3538/rk3538.c',
                'int soc_id_init(void)\n{',
                'int soc_id_init(void)\n{\n\treturn 0; /* diagnostic: skip OTP-based identification */')
    if args.trace_display:
        (src / 'include/rk3539-display-trace.h').write_bytes(
            (ROOT / 'scripts/rk3539-uboot-display-trace.h').read_bytes())
        for name in ('drivers/video/drm/rockchip_vop2.c',
                     'drivers/video/drm/dw_hdmi_qp.c',
                     'drivers/video/drm/rockchip-inno-hdmi-phy.c',
                     'common/board_f.c', 'cmd/boot.c'):
            path = src / name
            path.write_text('#include <rk3539-display-trace.h>\n' + path.read_text())
        path = src / 'drivers/video/drm/rockchip_vop2.c'
        text = path.read_text()
        needle = '\twritel(v, vop2->regs + offset);'
        if text.count(needle) != 2:
            raise ValueError('unexpected VOP write wrappers')
        path.write_text(text.replace(needle, '\trk3539_trace_write((ulong)vop2->regs + offset, v);\n' + needle))
        replace(src / 'drivers/video/drm/dw_hdmi_qp.c',
                '\twritel(val, hdmi->regs + offset);',
                '\trk3539_trace_write((ulong)hdmi->regs + offset, val);\n\twritel(val, hdmi->regs + offset);')
        replace(src / 'drivers/video/drm/rockchip-inno-hdmi-phy.c',
                '\twritel(val, inno->regs + (reg * 4));',
                '\trk3539_trace_write((ulong)inno->regs + reg * 4, val);\n\twritel(val, inno->regs + (reg * 4));')
        replace(src / 'common/board_f.c', 'void board_init_f(ulong boot_flags)\n{',
                'void board_init_f(ulong boot_flags)\n{\n\trk3539_trace_init();')
        path = src / 'cmd/boot.c'
        text = path.read_text().replace('#include <command.h>', '#include <command.h>\n#include <cpu_func.h>')
        needle = '\trc = do_go_exec ((void *)addr, argc - 1, argv + 1);'
        if text.count(needle) != 1:
            raise ValueError('unexpected go handoff')
        path.write_text(text.replace(needle,
            '\tflush_dcache_range(RK3539_TRACE_BASE, RK3539_TRACE_BASE + 0x8040);\n' + needle))
    logo_address = '0x14000000UL' if args.linux_fit else '0x10000000UL'
    replace(src / 'arch/arm/mach-rockchip/resource.c',
            'int resource_read_file(void *buf, const char *name, int blk_offset, int len)\n{',
            '''int resource_read_file(void *buf, const char *name, int blk_offset, int len)
{
#ifdef CONFIG_RK3539_RAM_LOGO_DIAG
    const unsigned long size = RK3539_RAM_LOGO_SIZE;
    unsigned long offset;
    if (!buf || !name || blk_offset < 0 || len <= 0)
        return -EINVAL;
    offset = (unsigned long)blk_offset * 512;
    if (offset >= size)
        return 0;
    if ((unsigned long)len > size - offset)
        len = size - offset;
    memcpy(buf, (const void *)(RK3539_RAM_LOGO_ADDRESS + offset), len);
    return len;
#endif''')
    replace(src / 'arch/arm/mach-rockchip/board.c', '#if !defined(CONFIG_DM_USB_GADGET)',
            '#if !defined(CONFIG_DM_USB_GADGET) && !defined(CONFIG_RK3539_RAM_LOGO_DIAG)')
    replace(src / 'arch/arm/mach-rockchip/bootdev.c', 'struct blk_desc *plat_bootdev(void)\n{',
            'struct blk_desc *plat_bootdev(void)\n{\n#ifdef CONFIG_RK3539_RAM_LOGO_DIAG\n\treturn NULL;\n#endif')
    bootcmd = ('setenv devtype; setenv bootargs rdinit=/init initramfs_async=0 maxcpus=1 cpuidle.off=1 clk_ignore_unused earlycon=uart8250,mmio32,0xfdc50000 console=ttyS0,115200 mem=1008M; bootm 10000000'
               if args.linux_fit else 'go 11000000')
    if args.emmc_probe:
        bootcmd = 'echo EMMC_PROBE_BEGIN; mmc list; mmc dev 0; mmc info; part list mmc 0; echo EMMC_PROBE_END'
    if args.emmc_tiny_boot:
        bootcmd = ('echo EMMC_TINY_BEGIN; mmc list; mmc dev 0 && part start mmc 0 tiny-fit l && '
                   'part size mmc 0 tiny-fit n && mmc read 10000000 ${l} ${n} && '
                   'echo EMMC_TINY_LOADED && setenv devtype && '
                   'setenv bootargs rdinit=/init initramfs_async=0 maxcpus=1 cpuidle.off=1 clk_ignore_unused earlycon=uart8250,mmio32,0xfdc50000 console=ttyS0,115200 mem=1008M && '
                   'bootm 10000000; echo EMMC_TINY_FAILED')
    if args.emmc_fhs_boot:
        # The exact diagnostic FIT is 118,613,092 bytes. The caller must stage
        # a trusted, aligned DTB with resident-service reservations at
        # 0x1e000000. Its FDT must not be expanded in-place inside the FIT.
        bootcmd = ('echo EMMC_FHS_BEGIN; mmc list; mmc dev 0 && part start mmc 0 fhs-fit l && '
                   'mmc read 10000000 ${l} 40000 && '
                   'echo EMMC_FHS_LOADED && setenv devtype && '
                   'setenv bootargs root=LABEL=fhs-root rootwait rw console=tty0 console=ttyS0,115200 earlycon=uart8250,mmio32,0xfdc50000 maxcpus=1 cpuidle.off=1 clk_ignore_unused mem=1008M systemd.mask=bootloader-update.service && '
                   'bootm 10000000 10000000:ramdisk 1e000000; echo EMMC_FHS_FAILED')
        if args.fhs_otg_kernel:
            bootcmd = bootcmd.replace('bootm 10000000 10000000:ramdisk',
                                      'bootm 24000000:kernel 10000000:ramdisk')
        if args.fhs_ram_diagnostic:
            if not args.fhs_diagnostic_graphics:
                bootcmd = bootcmd.replace('systemd.mask=bootloader-update.service',
                                          'systemd.mask=bootloader-update.service systemd.mask=fiatlux-server.service')
            bootcmd = bootcmd.replace('24000000:kernel 10000000:ramdisk',
                                      '24000000:kernel 24000000:ramdisk')
        if args.fhs_keyboard_delay:
            bootcmd = bootcmd.replace('&& bootm 24000000:kernel',
                                      '&& echo CONNECT_KEYBOARD_NOW && sleep 90 && bootm 24000000:kernel')
        if args.fhs_ram_firmware:
            bootcmd = bootcmd.replace('systemd.mask=bootloader-update.service',
                                      'firmware_class.path=/run/firmware systemd.mask=bootloader-update.service')
    replace(src / 'include/configs/rockchip-common.h', '#endif /* _ROCKCHIP_COMMON_H_ */',
            '#ifdef CONFIG_RK3539_RAM_LOGO_DIAG\n#undef CONFIG_BOOTCOMMAND\n#define CONFIG_BOOTCOMMAND "' + bootcmd + '"\n#endif\n\n#endif /* _ROCKCHIP_COMMON_H_ */')
    make = ['make', '-C', src, f'O={out}', 'CROSS_COMPILE=aarch64-linux-gnu-']
    run(*make, 'rk3538_defconfig')
    disable = ('CLK_SCMI', 'SCMI_FIRMWARE', 'OPTEE', 'ROCKCHIP_OPTEE_V3', 'FASTBOOT',
               'USB_FUNCTION_FASTBOOT', 'CMD_FASTBOOT', 'USB', 'NET', 'CMD_MMC', 'MMC',
               'DM_MMC', 'SCSI', 'MTD', 'CMD_SF', 'SPI_FLASH', 'BOOTSTD', 'TEE',
               'OPTEE_LIB', 'AVB_VERIFY', 'LIBAVB', 'LIBAVB_AB', 'LIBAVB_ATX',
               'LIBAVB_USER', 'ANDROID_AB', 'ANDROID_BOOT_IMAGE', 'ANDROID_DTBO_SUPPORT',
               'ANDROID_BOOT_IMAGE_HASH', 'CMD_BOOT_ANDROID')
    if args.emmc_probe:
        disable = tuple(x for x in disable if x not in ('CMD_MMC', 'MMC', 'DM_MMC'))
    config = [src / 'scripts/config', '--file', out / '.config']
    for option in disable:
        config += ['--disable', option]
    if args.emmc_probe:
        for option in ('MMC', 'DM_MMC', 'CMD_MMC', 'MMC_SDHCI', 'MMC_SDHCI_ROCKCHIP', 'EFI_PARTITION', 'CMD_PART'):
            config += ['--enable', option]
    config += ['--enable', 'ENV_IS_NOWHERE', '--set-val', 'BOOTDELAY', '0',
               '--enable', 'USE_BOOTCOMMAND', '--set-str', 'BOOTCOMMAND', bootcmd]
    run(*config)
    run(*make, 'olddefconfig')
    logo_size = 6220854 if args.full_resolution_logo else 691254
    run(*make, f'KCFLAGS=-DCONFIG_RK3539_RAM_LOGO_DIAG -DRK3539_RAM_LOGO_SIZE={logo_size} -DRK3539_RAM_LOGO_ADDRESS={logo_address}', f'-j{min(os.cpu_count() or 1, 8)}', 'u-boot.bin')
    dtb = tmp / 'control.dtb'
    run('dtc', '-q', '-I', 'dts', '-O', 'dtb', '-o', dtb, ROOT / 'tv_rk3539_stick_stock.dts')
    for node in ('/soc/mmc@fde10000', '/soc/mmc@fde00000', '/soc/mmc@fdd00000',
                 '/soc/mmc@fdd10000', '/soc/spi@fde20000', '/soc/nand-controller@fde30000',
                 '/soc/usb@fc000000', '/firmware/scmi', '/firmware/optee'):
        if args.emmc_probe and node == '/soc/mmc@fde10000':
            continue
        run('fdtput', '-t', 's', dtb, node, 'status', 'disabled')
    run('python3', ROOT / 'scripts/build-rk3539-vendor-display-bundle.py',
        '--direct-el3-stock-security', '--rig-elf', args.rig_elf, '--output', args.output,
         *(['--full-resolution-logo'] if args.full_resolution_logo else []),
         *(['--snapshot-esmart0'] if args.snapshot_esmart0 or args.rk_vop_plane_enable_last or args.rk_vop_plane_geometry or args.rk_vop_plane_native_port else []))
    if args.full_rk_display:
        rk = ROOT / 'futo-bootloader/rk'
        flags = ['-Os', '-ffreestanding', '-fno-stack-protector', '-fno-pie',
                 '-mgeneral-regs-only', '-ffunction-sections', '-fdata-sections', '-I' + str(rk / 'src')]
        sources = [
            (ROOT / 'scripts/rk3539-uboot-full-rk-entry.S', []),
            (ROOT / 'scripts/rk3539-vendor-snapshot.c', ['-DDIRECT_EL3']),
            (rk / 'src/rk3539/hdmi-el2.c', ['-DRK3539_HDMI_DIRECT', '-DRK3539_HDMI_QUIET',
             '-DRK3539_HDMI_CLOCK_PROBE', '-DRK3539_HDMI_AVI_READBACK', '-DRK3539_HDMI_STOCK_DITHER',
             '-DRK3539_HDMI_STOCK_FB', '-DRK3539_HDMI_STOCK_FIREWALL', '-DRK3539_HDMI_COMPARE_SNAPSHOT']),
            (rk / 'src/rk3539/hdmi.c', ['-DRK3539_HDMI_STOCK_AVI', '-DRK3539_HDMI_VOP_FIRST',
             '-DRK3539_HDMI_QP_PORT', '-DRK3539_HDMI_HYBRID_SEQUENCE' if args.full_rk_hybrid_sequence
             else '-DRK3539_HDMI_INNO_PORT']),
            (rk / 'src/rk3539/inno-hdmi-phy.c', []),
            (rk / 'src/rk3539/dw-hdmi-qp.c', ['-DRK3539_QP_DIAG_HDCP_ACCESS']),
            (rk / 'src/rk3588/vop2.c', ['-DRK3539_HDMI_STOCK_DITHER', '-DRK3539_HDMI_STOCK_FB']),
        ]
        if args.full_rk_hybrid_sequence:
            sources[6][1].append('-DRK3539_HDMI_HYBRID_SEQUENCE')
        if args.full_rk_native_plane:
            sources[6][1].append('-DRK3539_HDMI_NATIVE_PLANE_PORT')
        if args.full_rk_native_global:
            sources[1][1].append('-DSNAPSHOT_FB_CRC')
            sources[2][1].extend(['-DRK3539_HDMI_FB_CRC', '-DRK3539_HDMI_FB_CRC_RESTORE'])
            sources[6][1].append('-DRK3539_HDMI_NATIVE_GLOBAL_DIAG')
        if args.full_rk_vop_coherency:
            sources[2][1].extend(['-DRK3539_HDMI_COMPARE_GREEN_RED', '-DRK3539_HDMI_CLEAN_FRAMEBUFFER'])
            sources[6][1].append('-DRK3539_HDMI_VOP_MIXER')
            sources += [(rk / 'src/rk3539/vop2-mixer.c', []),
                        (rk / 'src/rk3539/vop2-alpha.c', [])]
        objects = []
        for i, (path, defines) in enumerate(sources):
            obj = tmp / f'full-rk-display-{i}.o'
            run('aarch64-linux-gnu-gcc', *flags, *defines, '-c', path, '-o', obj)
            objects.append(obj)
        names = subprocess.check_output(['aarch64-linux-gnu-nm', '-n', str(args.rig_elf)], text=True)
        symbols = {p[2]: int(p[0], 16) for line in names.splitlines() if len(p := line.split()) == 3}
        elf = tmp / 'full-rk-display.elf'
        run('aarch64-linux-gnu-ld', '--gc-sections', '-Ttext', '0x11000000', '-e', '_start',
            f'--defsym=rk3539_rig_usb_service={symbols["rk3539_rig_usb_service"]}',
            f'--defsym=rk3539_usb_log_put={symbols["rk3539_usb_log_put"]}', *objects, '-o', elf)
        run('aarch64-linux-gnu-objcopy', '-O', 'binary', elf, args.output / 'recovery.bin')
    binary = (out / 'u-boot-nodtb.bin').read_bytes()
    (args.output / 'u-boot.elf').write_bytes((out / 'u-boot').read_bytes())
    (args.output / 'u-boot.map').write_bytes((out / 'u-boot.map').read_bytes())
    binary += bytes(-len(binary) % 8) + dtb.read_bytes()
    (args.output / 'uboot.bin').write_bytes(binary)
    print(f'Rockchip source {PIN}; uboot.bin: {len(binary)} bytes sha256={hashlib.sha256(binary).hexdigest()}', flush=True)
    print('Experimental RAM-only variant: QEMU gate required before hardware.', flush=True)
