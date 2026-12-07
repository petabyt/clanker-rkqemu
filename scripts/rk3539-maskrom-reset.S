/* RAM-only RK3538/RK3539 CODE472 reset probe; does not access flash. */
.text
.global _start
_start:
    /* Let the final USB control transfer finish before resetting. */
    mov w2, #0x08000000
1:  subs w2, w2, #1
    b.ne 1b

.ifdef POWER_LEDS
    /* Stock DT: pwr-red = GPIO0_A5, pwr-green = GPIO0_B2, both high. */
    /* RK3538 PMUCRU: enable GPIO0 pclk/dbclk and PMUIO0 IOC pclk. */
    ldr w6, =0xfd070800
    mov w2, #0x60000000
    str w2, [x6]
    mov w2, #0x04000000
    str w2, [x6, #4]
    dsb sy
    ldr w2, [x6]
    tst w2, #0x6000
    b.ne 7f
    ldr w2, [x6, #4]
    tbnz w2, #10, 7f

    ldr w0, =0xfc300000
    mov w1, #0x420
    ldr w2, [x0, #0x78]
    ldr w3, =0x01000c2b
    cmp w2, w3
    b.eq 3f
    ldr w3, =0x0101157c
    cmp w2, w3
    b.eq 3f
    ldr w3, =0x010219c8
    cmp w2, w3
    b.eq 3f
    ldr w3, =0x010637a6
    cmp w2, w3
    b.eq 3f
    ldr w3, =0x01063f6e
    cmp w2, w3
    b.eq 3f
    ldr w3, =0x01064899
    cmp w2, w3
    b.eq 3f
    ldr w3, =0x01074d2e
    cmp w2, w3
    b.eq 3f
    cbnz w2, 7f          /* Do not guess the layout for an unknown ID. */

    /* Legacy GPIO: preserve other pins with read-modify-write. */
    ldr w2, [x0]
    orr w2, w2, w1
    str w2, [x0]
    ldr w2, [x0, #4]
    orr w2, w2, w1
    str w2, [x0, #4]
    mov w7, #4
    b 8f
3:  orr w1, w1, w1, lsl #16
    str w1, [x0]
    str w1, [x0, #8]
    mov w7, #8
8:  dsb sy
    mov w1, #0x420
    ldr w2, [x0]
    ldr w3, [x0, x7]
    and w2, w2, w3
    and w2, w2, w1
    cmp w2, w1
    b.ne 7f

    /* IOC GRF: A5 uses offset 4 bits [7:4], B2 offset 8 bits [11:8]. */
    ldr w6, =0xfd1b0000
    mov w2, #0x00f00000
    str w2, [x6, #4]
    mov w2, #0x0f000000
    str w2, [x6, #8]
    dsb sy
    ldr w2, [x6, #4]
    tst w2, #0xf0
    b.ne 7f
    ldr w2, [x6, #8]
    tst w2, #0xf00
    b.ne 7f

    /* Only hold for five seconds if the register readbacks passed. */
    mrs x2, cntfrq_el0
    add x2, x2, x2, lsl #2   /* Five seconds. */
    mrs x3, cntpct_el0
    mov w5, #0xc0000000      /* Bound the wait even if the counter stalls. */
6:  mrs x4, cntpct_el0
    sub x4, x4, x3
    cmp x4, x2
    b.hs 7f
    subs w5, w5, #1
    b.ne 6b
7:
.endif

    /* Boot-mode register and final reset writes from RK3538 usbplug v1.00. */
    ldr w0, =0xfd181000
    ldr w1, =0xef08a53c
    str w1, [x0]

    ldr w0, =0xfd070280
    mov w1, #0xc0000
    str w1, [x0]
    ldr w0, =0xfd310280
    mov w1, #0x30000
    str w1, [x0]
    dsb sy

    ldr w0, =0xfd000c08
    mov w1, #0xfdb9
    str w1, [x0]
    dsb sy
2:  b 2b
    .ltorg
