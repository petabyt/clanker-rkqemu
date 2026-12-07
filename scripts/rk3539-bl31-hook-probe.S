/* QEMU-only trampoline in unused S13 BL31 vector padding. */
.section .text
.global _start
_start:
    stp x9, x10, [sp, #-16]!
    mrs x9, nzcv
    mov x10, #0xf0000000
    cmp x0, x10
    b.ne forward
    tbz x7, #0, forward
    .if USE_RK
    stp x6, x30, [sp, #-16]!
    mov x0, x1
    movz x16, #:abs_g0_nc:rk_log_put
    movk x16, #:abs_g1:rk_log_put
    blr x16
    ldp x6, x30, [sp], #16
    .endif
    /* Diagnostic return only: no USB service is called yet. */
    mov x10, #0x3539
    str x10, [x6]
    ldp x9, x10, [sp], #16
    b bl31_exit
forward:
    msr nzcv, x9
    ldp x9, x10, [sp], #16
    tbz w0, #31, standard_call
    b bl31_fast
standard_call:
    b bl31_standard
