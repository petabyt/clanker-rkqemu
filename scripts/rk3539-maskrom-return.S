/*
 * Experimental RK3538/RK3539 CODE471 return probe, not an SPL.
 * Preserve the incoming link register and stack; return zero to the caller.
 * The initial branch mirrors the entry shape of the vendor DDR binary.
 */
.section .text
.global _start
_start:
    b 1f
1:
    mov x0, #0
    ret
