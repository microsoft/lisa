# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
# The caller defines exactly one instruction family with as --defsym. Start at
# the ELF entry point and exit via syscall so no libc startup code is exercised.
.global _start
.text
_start:
.ifdef AVX2
    # Broadcast 7 to all eight 32-bit lanes. Read back a lane from the upper
    # half so the check depends on the 256-bit result, not just the low XMM half.
    mov $7, %eax
    vmovd %eax, %xmm0
    vpbroadcastd %xmm0, %ymm0
    vpaddd %ymm0, %ymm0, %ymm0
    vextracti128 $1, %ymm0, %xmm1
    vmovd %xmm1, %eax
    cmp $14, %eax
.endif
.ifdef FMA
    # Use exactly representable floats: compare the raw bits of 2*2+2 with
    # 6.0. This checks instruction execution, not fused-rounding precision.
    mov $0x40000000, %eax      # float 2.0
    vmovd %eax, %xmm0
    vfmadd132ss %xmm0, %xmm0, %xmm0
    vmovd %xmm0, %eax
    cmp $0x40c00000, %eax      # 2 * 2 + 2 == 6.0
.endif
.ifdef BMI2
    # Deposit the two low bits of 0b11 into mask positions 1 and 3. Both
    # positions must be set in the result, giving 0b1010 (decimal 10).
    mov $3, %eax
    mov $10, %ecx
    pdep %ecx, %eax, %eax
    cmp $10, %eax
.endif
    # Each selected block ends in cmp. Return 0 on equality and 1 on a
    # wrong result; an unsupported instruction signals before reaching here.
    setne %dil
    movzbl %dil, %edi
    mov $60, %eax             # Linux x86-64 exit syscall
    syscall
