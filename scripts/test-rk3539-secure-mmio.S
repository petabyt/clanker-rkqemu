/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Loaded directly at EL3; no vendor firmware or disk is needed. */
.text
.global _start
_start:
    mov x10, #0xfd940000
    mov x11, #0xfd920000
    mov x12, #0xfd9c0000

    /* Reset the symmetric context only; the hash mask must survive. */
    mov w1, #1
    str w1, [x10, #0x210]
    str w1, [x10, #0x230]
    mov w1, #0x10001
    str w1, [x10, #4]
    ldr w0, [x10, #4]
    cbnz w0, fail
    ldr w0, [x10, #0x210]
    cbnz w0, fail
    ldr w0, [x10, #0x230]
    cmp w0, #1
    b.ne fail

    /* A masked DRNG request produces a fresh batch and latches ready. */
    ldr w0, [x11, #0x14]
    cbnz w0, fail
    mov w1, #0x80008
    str w1, [x11, #0x10]
    ldr w0, [x11, #0x14]
    cmp w0, #8
    b.ne fail
    ldr w13, [x11, #0x70]
    ldr w14, [x11, #0x74]
    ldr w15, [x11, #0x78]
    ldr w16, [x11, #0x7c]
    str w0, [x11, #0x14]
    ldr w0, [x11, #0x14]
    cbnz w0, fail
    str w1, [x11, #0x10]
    ldr w2, [x11, #0x70]
    ldr w3, [x11, #0x74]
    ldr w4, [x11, #0x78]
    ldr w5, [x11, #0x7c]
    eor x2, x2, x13
    eor x3, x3, x14
    eor x4, x4, x15
    eor x5, x5, x16
    orr x2, x2, x3
    orr x4, x4, x5
    orr x2, x2, x4
    cbz x2, fail

    /* Secure OTP reset command completes; status is clearable. */
    mov w1, #0xffff0001
    str w1, [x12, #0x2c]
    mov w1, #0xbf
    str w1, [x12, #0x1000]
    mov w1, #0x10001
    str w1, [x12, #0x17c]
    ldr w0, [x12, #0x2b8]
    cmp w0, #2
    b.ne fail
    mov w1, #0xffff0002
    str w1, [x12, #0x2b8]
    ldr w0, [x12, #0x2b8]
    cbnz w0, fail

    /* SARADC: channel 1 completes and leaves other channels untouched. */
    mov x9, #0xfdda0000
    mov w1, #0x10001
    str w1, [x9, #0x104]
    mov w1, #0x31
    movk w1, #0x3f, lsl #16
    str w1, [x9]
    ldr w0, [x9]
    cmp w0, #0x21
    b.ne fail
    ldr w0, [x9, #0x110]
    cmp w0, #1
    b.ne fail
    str w0, [x9, #0x110]
    ldr w0, [x9, #0x110]
    cbnz w0, fail
    ldr w0, [x9, #0x120]
    cbnz w0, fail
    ldr w0, [x9, #0x124]
    mov w1, #0x1fff
    cmp w0, w1
    b.ne fail

.ifdef SYNTHETIC_KEYLAD
    mov x17, #0xfd930000
    ldr w0, [x10, #0x270]
    cbz w0, fail
    str w0, [x17, #0x454]
    mov w1, #0x1234
    str w1, [x17, #0x458]
    mov w1, #1
    str w1, [x17, #0x450]
    ldr w0, [x17, #0x450]
    cbnz w0, fail
    mov x18, #0xfd980000
    str w1, [x18]
    mov w2, #32
    str w2, [x17, #0x648]
    mov w2, #0x0110
    movk w2, #0x0011, lsl #16
    str w2, [x17, #0x640]
    ldr w0, [x17, #0x640]
    bic w2, w2, #0x100
    cmp w0, w2
    b.ne fail
    str w1, [x17, #0x644]
    ldr w0, [x17, #0x644]
    cbnz w0, fail

    /* AES-128 ECB: zero block under the cleared synthetic slot. */
    adr x0, aes_td
    adr x1, aes_src
    adr x2, aes_dst
    mov w3, #16
    str w3, [x0, #0x20]
    str w1, [x0, #0x28]
    str w3, [x0, #0x2c]
    str w2, [x0, #0x34]
    mov w4, #0xc000
    movk w4, #1, lsl #16
    str w4, [x0, #4]
    str w0, [x10, #0x200]
    mov w5, #0x10001
    str w5, [x10, #0x204]
    ldr w6, [x10, #0x214]
    cmp w6, #1
    b.ne fail
    str w6, [x10, #0x214]
    adr x7, aes_expected
    ldp x3, x4, [x2]
    ldp x7, x8, [x7]
    cmp x3, x7
    ccmp x4, x8, #0, eq
    b.ne fail

    /* A non-block size must error rather than report completion. */
    mov w3, #15
    str w3, [x0, #0x20]
    str w3, [x0, #0x2c]
    str w5, [x10, #0x204]
    ldr w6, [x10, #0x214]
    cmp w6, #8
    b.ne fail

    /* KLCE has the same register map but independent task state. */
    ldr w6, [x17, #0x6f0]
    ldr w7, [x10, #0x6f0]
    cmp w6, w7
    b.ne fail
    ldr w6, [x17, #0x214]
    cbnz w6, fail
    mov w3, #16
    str w3, [x0, #0x20]
    str w3, [x0, #0x2c]
    stp xzr, xzr, [x2]
    str w0, [x17, #0x200]
    str w5, [x17, #0x204]
    ldr w6, [x17, #0x214]
    cmp w6, #1
    b.ne fail
    ldr w6, [x10, #0x214]
    cmp w6, #8
    b.ne fail
    adr x7, aes_expected
    ldp x3, x4, [x2]
    ldp x7, x8, [x7]
    cmp x3, x7
    ccmp x4, x8, #0, eq
    b.ne fail
.endif

    /* Route SGI 5 to the nonsecure group. */
    mov x20, #0xfdf10000
    add x20, x20, #0x1000     /* GICD */
    add x21, x20, #0x1000     /* GICC */
    mov w0, #(1 << 5)
    str w0, [x20, #0x80]
    mov w0, #0xff
    str w0, [x21, #4]         /* Open the secure priority mask first. */

    /* Enter nonsecure EL1 and handle its synchronous external aborts. */
    adr x0, vectors
    msr vbar_el3, x0
    msr vbar_el1, x0
    mov x0, #(1 << 31)          /* HCR_EL2.RW: select AArch64 EL1. */
    msr hcr_el2, x0
    mov x0, #0x401              /* SCR_EL3: RW | NS */
    msr scr_el3, x0
    adr x0, normal_world
    msr elr_el3, x0
    mov x0, #0x3c5             /* Mask DAIF, EL1h. */
    msr spsr_el3, x0
    mov x9, #0
    eret

normal_world:
    ldr w0, [x10, #0x6f0]
    ldr w0, [x11, #0x14]
    ldr w0, [x12, #0x2b8]
.ifdef SYNTHETIC_KEYLAD
    ldr w0, [x17, #0x450]
    mov w0, #1
    str w0, [x18]
    cmp x9, #5
.else
    cmp x9, #3
.endif
    b.ne fail

    /* Use the banked target register, like the vendor SMP kernel does. */
    ldrb w0, [x20, #0x800]
    cmp w0, #1
    b.ne fail
    strb wzr, [x20, #0x405]    /* SGI 5 priority in the nonsecure view. */
    str w0, [x21]              /* Enable Group 1 (nonsecure view). */
    str w0, [x20]
    mov w0, #5
    movk w0, #1, lsl #16
    mov w22, #0
    str w0, [x20, #0xf00]      /* GICD_SGIR: list target, CPU0, SGI 5. */
    dsb sy
    msr daifclr, #2
1:  cbz w22, 1b
    mov x2, #0
    b exit

current_irq:
    ldr w0, [x21, #0xc]        /* GICC_IAR */
    and w1, w0, #0x3ff
    cmp w1, #5
    b.ne fail
    str w0, [x21, #0x10]       /* GICC_EOIR */
    mov w22, #1
    eret

current_sync:
    mrs x0, CurrentEL
    cmp x0, #4
    b.ne fail
    mrs x0, esr_el1
    lsr x1, x0, #26
    cmp x1, #0x25              /* Data abort at current EL. */
    b.ne fail
    and x0, x0, #0x3f
    cmp x0, #0x10              /* Synchronous external abort. */
    b.ne fail
    add x9, x9, #1
    mrs x0, elr_el1
    add x0, x0, #4
    msr elr_el1, x0
    eret

fail:
    mov x2, #1
exit:
    adr x1, result
    str x2, [x1, #8]
    mov x0, #0x20              /* SYS_EXIT_EXTENDED. */
    hlt #0xf000
    b .

.balign 16
result:
    .quad 0x20026, 1           /* ADP_Stopped_ApplicationExit, status. */

.ifdef SYNTHETIC_KEYLAD
.balign 16
aes_td:
    .space 256
aes_src:
    .space 16
aes_dst:
    .space 16
aes_expected:
    .byte 0x66,0xe9,0x4b,0xd4,0xef,0x8a,0x2c,0x3b
    .byte 0x88,0x4c,0xfa,0x59,0xca,0x34,0x2b,0x2e
.endif

.balign 2048
vectors:
    b fail
    .org vectors + 0x200
    b current_sync
    .org vectors + 0x280
    b current_irq
