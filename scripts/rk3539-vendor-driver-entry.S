.section .text.boot, "ax"
.global _start
_start:
    mov x9, #0x300000
    mov sp, x9
    adr x9, vectors
    msr vbar_el2, x9
    isb
    bl vendor_driver_entered
    bl rk3539_hdmi_el2_main
    b vendor_driver_report

.balign 2048
vectors:
    .rept 16
    b fault
    .balign 128
    .endr
fault:
    mrs x0, esr_el2
    mrs x1, elr_el2
    mrs x2, far_el2
    b vendor_driver_fault
