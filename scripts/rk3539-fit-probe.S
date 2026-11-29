/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Standalone eMMC FIT test payload; SPL has already initialized the UART. */
.global _start
_start:
    adr x0, message
    mov x1, #0xfdc50000
1:  ldrb w2, [x0], #1
    cbz w2, 3f
2:  ldr w3, [x1, #0x14]
    tbz w3, #5, 2b
    str w2, [x1]
    b 1b
3:  wfi
    b 3b
message:
    .asciz "RK3539 FIT probe\r\n"
