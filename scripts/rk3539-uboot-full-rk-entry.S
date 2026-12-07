/* U-Boot go handoff: run the actual rk EL3 display diagnostic, then report. */
.section .text.boot, "ax"
.global _start
_start:
    dsb sy
    mrs x9, sctlr_el3
    bic x9, x9, #1
    msr sctlr_el3, x9
    isb
    mov x9, #0x210000
    mov sp, x9
    mov x0, #0
    bl rk3539_hdmi_el3_main
    b snapshot_main
