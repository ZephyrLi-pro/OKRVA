#include "ggml-impl.h"
#include "ggml.h"
#include "ime_kernels.h"
#include "rvv_kernels.h"
#include "../repack.h"

#include <algorithm>
#include <cmath>
#include <cstring>
#include <stdexcept>

#if !defined(__riscv_v) || !defined(__riscv_v_intrinsic)
#    error "riscv v extension or v_intrinsic not enabled"
#else
#    include <riscv_vector.h>
#endif

#if !defined(__riscv_zfh)
#    error "riscv zfh extension not enabled"
#endif

#if defined(RISCV64_SPACEMIT_IME1)
#else
#    error "RISCV64_SPACEMIT_IME1 not defined"
#endif

// clang-format off
#if defined(__GNUC__)
#pragma GCC diagnostic ignored "-Woverlength-strings"
#pragma GCC diagnostic ignored "-Wcast-qual"
#pragma GCC diagnostic ignored "-Wunused-parameter"
#endif
// clang-format on
namespace spacemit_kernels {

#define QUANTIZEM4ROW_KERNEL                           \
    "vmv.s.x            v16, zero                \n\t" \
    "vfabs.v            v8, v0                   \n\t" \
    "vfredmax.vs        v16, v8, v16             \n\t" \
    "vfmv.f.s           f10, v16                 \n\t" \
    "fmul.s             f10, f10, %[RMAXREC]     \n\t" \
    "fsw                f10, (a1)                \n\t" \
    "fdiv.s             f11, %[FONE], f10        \n\t" \
    "vfmul.vf           v16, v0, f11             \n\t" \
    "vfcvt.x.f.v        v16, v16                 \n\t" \
    "vsetvli            t0, zero, e16, mf2       \n\t" \
    "vnclip.wx          v16, v16, zero           \n\t" \
    "vnclip.wx          v17, v17, zero           \n\t" \
    "vnclip.wx          v18, v18, zero           \n\t" \
    "vnclip.wx          v19, v19, zero           \n\t" \
    "vnclip.wx          v20, v20, zero           \n\t" \
    "vnclip.wx          v21, v21, zero           \n\t" \
    "vnclip.wx          v22, v22, zero           \n\t" \
    "vnclip.wx          v23, v23, zero           \n\t" \
    "vsetvli            t0, zero, e8, mf4        \n\t" \
    "vnclip.wx          v24, v16, zero           \n\t" \
    "vnclip.wx          v25, v17, zero           \n\t" \
    "vnclip.wx          v26, v18, zero           \n\t" \
    "vnclip.wx          v27, v19, zero           \n\t" \
    "vnclip.wx          v28, v20, zero           \n\t" \
    "vnclip.wx          v29, v21, zero           \n\t" \
    "vnclip.wx          v30, v22, zero           \n\t" \
    "vnclip.wx          v31, v23, zero           \n\t"

#define QUANTIZEM4ROW_STORE                            \
    "addi               t1, %[BlkLen], 0         \n\t" \
    "vsetvli            t0, t1, e8, mf4          \n\t" \
    "vse8.v             v24, (s1)                \n\t" \
    "addi               s1, s1, 32               \n\t" \
    "sub                t1, t1, t0               \n\t" \
    "vsetvli            t0, t1, e8, mf4          \n\t" \
    "vse8.v             v25, (s1)                \n\t" \
    "addi               s1, s1, 32               \n\t" \
    "sub                t1, t1, t0               \n\t" \
    "vsetvli            t0, t1, e8, mf4          \n\t" \
    "vse8.v             v26, (s1)                \n\t" \
    "addi               s1, s1, 32               \n\t" \
    "sub                t1, t1, t0               \n\t" \
    "vsetvli            t0, t1, e8, mf4          \n\t" \
    "vse8.v             v27, (s1)                \n\t" \
    "addi               s1, s1, 32               \n\t" \
    "sub                t1, t1, t0               \n\t" \
    "vsetvli            t0, t1, e8, mf4          \n\t" \
    "vse8.v             v28, (s1)                \n\t" \
    "addi               s1, s1, 32               \n\t" \
    "sub                t1, t1, t0               \n\t" \
    "vsetvli            t0, t1, e8, mf4          \n\t" \
    "vse8.v             v29, (s1)                \n\t" \
    "addi               s1, s1, 32               \n\t" \
    "sub                t1, t1, t0               \n\t" \
    "vsetvli            t0, t1, e8, mf4          \n\t" \
    "vse8.v             v30, (s1)                \n\t" \
    "addi               s1, s1, 32               \n\t" \
    "sub                t1, t1, t0               \n\t" \
    "vsetvli            t0, t1, e8, mf4          \n\t" \
    "vse8.v             v31, (s1)                \n\t"

namespace ime1 {
void quantize_a_4row_i8(size_t BlkLen, const float * A, size_t CountK, uint8_t * QuantA) {
    constexpr float range_max_reciprocal = 1.0f / ((1 << 7) - 1);
    const float     fone                 = 1.0f;

    for (size_t row_index = 0; row_index < 4; ++row_index) {
        const float * SRC = A + row_index * CountK;
        uint8_t *     DST = QuantA + row_index * sizeof(float);

        const size_t offset = (4 - row_index) * 4 + row_index * 8;
        const size_t stride = 4 * (sizeof(float) + BlkLen);
        __asm__ volatile(
            "vsetvli            t0, zero, e32, m8        \n\t"
            "addi               t2, %[CountK], 0         \n\t"
            "addi               a1, %[DST], 0            \n\t"
            "blt                t2, %[BlkLen], TAIL%=    \n\t"

            "LOOP%=:                                     \n\t"
            "vsetvli            t0, %[BlkLen], e32, m8   \n\t"
            "vle32.v            v0, (%[SRC])             \n\t"
            "sub                t2, t2, t0               \n\t"
            "slli               t1, t0, 2                \n\t"
            "add                %[SRC], %[SRC], t1       \n\t"
            "add                s1, a1, %[OFFSET]        \n\t"

            QUANTIZEM4ROW_KERNEL QUANTIZEM4ROW_STORE

            "add                a1, a1, %[STRIDE]        \n\t"
            "bge                t2, %[BlkLen], LOOP%=    \n\t"

            "TAIL%=:                                     \n\t"
            "blez               t2, QUIT%=               \n\t"
            "vsetvli            t0, zero, e32, m8        \n\t"
            "vxor.vv            v16, v16, v16            \n\t"
            "vxor.vv            v24, v24, v24            \n\t"
            "vsetvli            t0, t2, e32, m8          \n\t"
            "vle32.v            v0, (%[SRC])             \n\t"
            "add                s1, a1, %[OFFSET]        \n\t"

            QUANTIZEM4ROW_KERNEL

            "addi               t3, %[BlkLen], 0         \n\t"
            "addi               s2, s1, 0                \n\t"
            "vsetvli            t0, zero, e8, mf4        \n\t"
            "vxor.vv            v8, v8, v8               \n\t"
            "SET_ZERO%=:                                 \n\t"
            "vse8.v             v8, (s2)                 \n\t"
            "addi               s2, s2, 32               \n\t"
            "addi               t3, t3, -8               \n\t"
            "bnez               t3, SET_ZERO%=           \n\t"

            QUANTIZEM4ROW_STORE

            "QUIT%=:                                     \n\t"
            : [SRC] "+r"(SRC)
            : [DST] "r"(DST), [BlkLen] "r"(BlkLen), [OFFSET] "r"(offset), [STRIDE] "r"(stride), [CountK] "r"(CountK),
              [FONE] "f"(fone), [RMAXREC] "f"(range_max_reciprocal)
            : "cc", "t0", "t1", "t2", "t3", "a1", "s1", "s2", "f10", "f11", "memory",
              "v0", "v1", "v2", "v3", "v4", "v5", "v6", "v7", "v8", "v9", "v10", "v11", "v12", "v13",
              "v14", "v15", "v16", "v17", "v18", "v19", "v20", "v21", "v22", "v23", "v24", "v25",
              "v26", "v27", "v28", "v29", "v30", "v31");
    }
}

// The decode path writes its sum directly alongside already-quantized bytes.
// Avoid a separate expansion/copy pass for each single-token activation row.
#define Q4_K_CACHE_M1_SUM(VREG, PTR)                  \
    ".if %[CACHE_SUM]                         \n\t" \
    "vsetvli t0, zero, e16, m2                 \n\t" \
    "vsext.vf2 v0, " VREG "                   \n\t" \
    "vmv.v.i v2, 0                            \n\t" \
    "vredsum.vs v2, v0, v2                    \n\t" \
    "vmv.x.s t0, v2                           \n\t" \
    "fcvt.s.w f14, t0                         \n\t" \
    "flw f15, -4(" PTR ")                    \n\t" \
    "fmul.s f14, f14, f15                     \n\t" \
    "fsw f14, 32(" PTR ")                    \n\t" \
    "vsetvli t0, zero, e8, m1                  \n\t" \
    ".endif                                   \n\t"

template <bool CacheSum>
static void quantize_a_row_i8_impl(size_t BlkLen, const float * A, size_t CountK, uint8_t * QuantA) {
    constexpr size_t stride = CacheSum ? q4_k_activation_block_size : sizeof(float) + 32;
    const float *   SRC                  = A;
    uint8_t *       DST                  = QuantA;
    constexpr float range_max_reciprocal = 1.0f / ((1 << 7) - 1);
    const float     fone                 = 1.0f;
    uint8_t *       QuantA_offset        = QuantA + CountK + 4 * ((CountK + BlkLen - 1) / BlkLen);
    size_t          offset               = (CountK + BlkLen - 1) / BlkLen * BlkLen - CountK;

    __asm__ volatile(
        "addi         t3, zero, 32*4          \n\t"
        "addi         t2, zero, 32            \n\t"

        "addi         a1, %[SRC], 0           \n\t"
        "addi         a2, %[SRC], 128         \n\t"
        "addi         a3, %[SRC], 256         \n\t"
        "addi         a4, %[SRC], 384         \n\t"

        "addi         s1, %[DST], 0           \n\t"
        "addi         s2, %[DST], %[ASTRIDE]   \n\t"
        "addi         s3, %[DST], %[ASTRIDE2]  \n\t"
        "addi         s4, %[DST], %[ASTRIDE3]  \n\t"
        "blt          %[K], t3, LOOP_K%=      \n\t"
        "blt          %[K], t2, TAIL%=        \n\t"

        "LOOP_MAIN%=:                         \n\t"
        "vsetvli      t1, zero, e32, m4       \n\t"
        "addi         %[K], %[K], -128        \n\t"
        "vle32.v      v0, (a1)                \n\t"
        "addi         a1, a1, 512             \n\t"
        "vle32.v      v4, (a2)                \n\t"
        "addi         a2, a2, 512             \n\t"
        "vle32.v      v8, (a3)                \n\t"
        "addi         a3, a3, 512             \n\t"
        "vle32.v      v12, (a4)               \n\t"
        "addi         a4, a4, 512             \n\t"
        "vfabs.v      v16, v0                 \n\t"
        "vfabs.v      v20, v4                 \n\t"
        "vfabs.v      v24, v8                 \n\t"
        "vfabs.v      v28, v12                \n\t"
        "vsetvli      t0, zero, e32, m2       \n\t"
        "vfmax.vv     v16, v16, v18           \n\t"
        "vfmax.vv     v20, v20, v22           \n\t"
        "vfmax.vv     v24, v24, v26           \n\t"
        "vfmax.vv     v28, v28, v30           \n\t"
        "vsetvli      t0, zero, e32, m1       \n\t"
        "vfmax.vv     v16, v16, v17           \n\t"
        "vfmax.vv     v20, v20, v21           \n\t"
        "vfmax.vv     v24, v24, v25           \n\t"
        "vfmax.vv     v28, v28, v29           \n\t"

        "vfredmax.vs  v17, v16, v17           \n\t"
        "vfredmax.vs  v21, v20, v21           \n\t"
        "vfredmax.vs  v25, v24, v25           \n\t"
        "vfredmax.vs  v29, v28, v29           \n\t"
        "vfmv.f.s     f10,  v17               \n\t"
        "vfmv.f.s     f11,  v21               \n\t"
        "vfmv.f.s     f12,  v25               \n\t"
        "vfmv.f.s     f13,  v29               \n\t"

        "fmul.s       f10, f10, %[RMAXREC]    \n\t"
        "fmul.s       f11, f11, %[RMAXREC]    \n\t"
        "fmul.s       f12, f12, %[RMAXREC]    \n\t"
        "fmul.s       f13, f13, %[RMAXREC]    \n\t"
        "fsw          f10, (s1)               \n\t"
        "addi         s1, s1, 4               \n\t"

        "fsw          f11, (s2)               \n\t"
        "addi         s2, s2, 4               \n\t"
        "fsw          f12, (s3)               \n\t"
        "addi         s3, s3, 4               \n\t"
        "fsw          f13, (s4)               \n\t"
        "addi         s4, s4, 4               \n\t"
        "fdiv.s       f10, %[FONE], f10       \n\t"
        "fdiv.s       f11, %[FONE], f11       \n\t"
        "fdiv.s       f12, %[FONE], f12       \n\t"
        "fdiv.s       f13, %[FONE], f13       \n\t"
        "vsetvli      t0, zero, e32, m4       \n\t"
        "vfmul.vf     v16, v0, f10            \n\t"
        "vfmul.vf     v20, v4, f11            \n\t"
        "vfmul.vf     v24, v8, f12            \n\t"
        "vfmul.vf     v28, v12, f13           \n\t"
        "vfcvt.x.f.v  v16, v16                \n\t"
        "vfcvt.x.f.v  v20, v20                \n\t"
        "vfcvt.x.f.v  v24, v24                \n\t"
        "vfcvt.x.f.v  v28, v28                \n\t"
        "vsetvli      t0, zero, e16, m2       \n\t"
        "vnclip.wx    v16, v16, zero          \n\t"
        "vnclip.wx    v20, v20, zero          \n\t"
        "vnclip.wx    v24, v24, zero          \n\t"
        "vnclip.wx    v28, v28, zero          \n\t"
        "vsetvli      t0, t1, e8, m1          \n\t"
        "vnclip.wx    v16, v16, zero          \n\t"
        "vnclip.wx    v20, v20, zero          \n\t"
        "vnclip.wx    v24, v24, zero          \n\t"
        "vnclip.wx    v28, v28, zero          \n\t"
        "vse8.v       v16, (s1)               \n\t"
        Q4_K_CACHE_M1_SUM("v16", "s1")
        "addi         s1, s1, %[AMAIN]        \n\t"
        "vse8.v       v20, (s2)               \n\t"
        Q4_K_CACHE_M1_SUM("v20", "s2")
        "addi         s2, s2, %[AMAIN]        \n\t"
        "vse8.v       v24, (s3)               \n\t"
        Q4_K_CACHE_M1_SUM("v24", "s3")
        "addi         s3, s3, %[AMAIN]        \n\t"
        "vse8.v       v28, (s4)               \n\t"
        Q4_K_CACHE_M1_SUM("v28", "s4")
        "addi         s4, s4, %[AMAIN]        \n\t"
        "bge          %[K], t3, LOOP_MAIN%=   \n\t"
        "blt          %[K], t2, TAIL%=        \n\t"
        "LOOP_K%=:                            \n\t"
        "vsetvli      t1, %[K], e32, m4       \n\t"
        "vle32.v      v0, (a1)                \n\t"
        "addi         a1, a1, 128             \n\t"
        "sub          %[K], %[K], t1          \n\t"
        "vfabs.v      v16, v0                 \n\t"
        "vsetvli      t0, zero, e32, m2       \n\t"
        "vfmax.vv     v16, v16, v18           \n\t"
        "vsetvli      t0, zero, e32, m1       \n\t"
        "vfmax.vv     v16, v16, v17           \n\t"
        "vfredmax.vs  v17, v16, v17           \n\t"
        "vfmv.f.s     f10,  v17               \n\t"

        "fmul.s       f10, f10, %[RMAXREC]    \n\t"
        "fsw          f10, (s1)               \n\t"
        "addi         s1, s1, 4               \n\t"
        "fdiv.s       f11, %[FONE], f10       \n\t"
        "vsetvli      t0, zero, e32, m4       \n\t"
        "vfmul.vf     v16, v0, f11            \n\t"
        "vfcvt.x.f.v  v16, v16                \n\t"
        "vsetvli      t0, zero, e16, m2       \n\t"
        "vnclip.wx    v16, v16, zero          \n\t"
        "vsetvli      t0, zero, e8, m1        \n\t"
        "vnclip.wx    v16, v16, zero          \n\t"
        "vse8.v       v16, (s1)               \n\t"
        Q4_K_CACHE_M1_SUM("v16", "s1")
        "addi         s1, s1, %[ANEXT]        \n\t"
        "bge          %[K], t2, LOOP_K%=      \n\t"
        "TAIL%=:                              \n\t"
        "blez         %[K], END%=             \n\t"
        "vsetvli      t0, t3, e32, m4         \n\t"
        "vxor.vv      v0, v0, v0              \n\t"
        "vxor.vv      v16, v16, v16           \n\t"
        "jal          x0, LOOP_K%=            \n\t"
        "END%=:                               \n\t"
        : [K] "+r"(CountK)
        : [FONE] "f"(fone), [RMAXREC] "f"(range_max_reciprocal), [SRC] "r"(SRC), [DST] "r"(DST),
          [CACHE_SUM] "i"(CacheSum), [ASTRIDE] "i"(stride), [ASTRIDE2] "i"(stride * 2), [ASTRIDE3] "i"(stride * 3),
          [AMAIN] "i"(stride * 4 - sizeof(float)), [ANEXT] "i"(stride - sizeof(float))
        : "cc", "t3", "t2", "t1", "t0", "a1", "a2", "a3", "a4", "s1", "s2", "s3", "s4", "f10", "f11", "f12", "f13", "f14", "f15", "memory",
          "v0", "v1", "v2", "v3", "v4", "v5", "v6", "v7", "v8", "v9", "v10", "v11", "v12", "v13",
          "v14", "v15", "v16", "v17", "v18", "v19", "v20", "v21", "v22", "v23", "v24", "v25",
          "v26", "v27", "v28", "v29", "v30", "v31");
}

void quantize_a_row_i8(size_t blk_len, const float * a, size_t count_k, uint8_t * quant_a) {
    quantize_a_row_i8_impl<false>(blk_len, a, count_k, quant_a);
}

// Expand backwards in the caller's operation-local scratch buffer. The
// vendor quantizers (and thus all int8 values/scales) remain unchanged.
// Cached sums are never reused across operations, tokens or model layers.
static void cache_q4_k_activation_sums(uint8_t * quant_a, size_t count_k, size_t rows) {
    const size_t blocks = count_k / 32;
    const size_t old_stride = rows * (sizeof(float) + 32);
    const size_t new_stride = rows * q4_k_activation_block_size;
    for (size_t block = blocks; block-- > 0;) {
        uint8_t * src = quant_a + block * old_stride;
        uint8_t * dst = quant_a + block * new_stride;
        float sums[4];
        for (size_t row = 0; row < rows; row++) {
            float scale;
            std::memcpy(&scale, src + row * sizeof(float), sizeof(float));
            int32_t sum = 0;
            for (size_t p = 0; p < 32; p++) {
                const size_t index = rows == 4 ? (p / 8) * 32 + row * 8 + p % 8 : p;
                sum += static_cast<int8_t>(src[rows * sizeof(float) + index]);
            }
            sums[row] = scale * static_cast<float>(sum);
        }
        std::memmove(dst, src, old_stride);
        std::memcpy(dst + old_stride, sums, rows * sizeof(float));
    }
}

void quantize_a_row_i8q4_k(size_t blk_len, const float * a, size_t count_k, uint8_t * quant_a) {
    GGML_ASSERT(blk_len == 32 && count_k % 32 == 0);
    quantize_a_row_i8_impl<true>(blk_len, a, count_k, quant_a);
}

void quantize_a_4row_i8q4_k(size_t blk_len, const float * a, size_t count_k, uint8_t * quant_a) {
    GGML_ASSERT(blk_len == 32 && count_k % 32 == 0);
    quantize_a_4row_i8(blk_len, a, count_k, quant_a);
    cache_q4_k_activation_sums(quant_a, count_k, 4);
}

}  // namespace ime1

namespace {

// Keep the previously validated decode reduction. Caching pays off in
// prefill here, but the measured single-token path did not benefit from it.
#define Q4_K_SUM_M1_ROW                            \
    "vsetvli t0, zero, e8, m1              \n\t" \
    "vle8.v v0, (s5)                      \n\t" \
    "vsetvli t0, zero, e16, m2             \n\t" \
    "vsext.vf2 v2, v0                     \n\t" \
    "vmv.v.i v4, 0                        \n\t" \
    "vredsum.vs v4, v2, v4                \n\t" \
    "vmv.x.s t0, v4                       \n\t" \
    "fcvt.s.w f2, t0                      \n\t" \
    "fmul.s f2, f2, f1                    \n\t"

#define SQ4BIT_KERNEL_COMP_1x8x2_4X8X4          \
    "vmadot       v16, v14, v0            \n\t" \
    "vmadot       v18, v14, v1            \n\t" \
    "vmadot       v20, v14, v2            \n\t" \
    "vmadot       v22, v14, v3            \n\t" \
    "vmadot       v16, v15, v4            \n\t" \
    "vmadot       v18, v15, v5            \n\t" \
    "vmadot       v20, v15, v6            \n\t" \
    "vmadot       v22, v15, v7            \n\t"

#define SQ4BIT_KERNEL_ACC_1X4X4                 \
    "vfcvt.f.x.v  v16,  v16               \n\t" \
    "vfcvt.f.x.v  v18,  v18               \n\t" \
    "vfcvt.f.x.v  v20,  v20               \n\t" \
    "vfcvt.f.x.v  v22,  v22               \n\t" \
    "addi         s2, s1, 16              \n\t" \
    "addi         s3, s1, 32              \n\t" \
    "addi         s4, s1, 48              \n\t" \
    "addi         s6, s5, 12              \n\t" \
    "vfmacc.vv    v28, v16, v24           \n\t" \
    "vfmacc.vv    v29, v18, v25           \n\t" \
    "vfmacc.vv    v30, v20, v26           \n\t" \
    "vfmacc.vv    v31, v22, v27           \n\t"

#define SQ4BIT_KERNEL_ACC_F16_1X4X4             \
    "vfcvt.f.x.v  v16,  v16               \n\t" \
    "vfcvt.f.x.v  v18,  v18               \n\t" \
    "vfcvt.f.x.v  v20,  v20               \n\t" \
    "vfcvt.f.x.v  v22,  v22               \n\t" \
    "addi         s2, s1, 8               \n\t" \
    "addi         s3, s1, 16              \n\t" \
    "addi         s4, s1, 24              \n\t" \
    "addi         s6, s5, 12              \n\t" \
    "vfmacc.vv    v28, v16, v24           \n\t" \
    "vfmacc.vv    v29, v18, v25           \n\t" \
    "vfmacc.vv    v30, v20, v26           \n\t" \
    "vfmacc.vv    v31, v22, v27           \n\t"

#define SQ4BIT_KERNEL_LOAD_1x8x2_4X8X4          \
    "vle8.v       v4, (s1)                \n\t" \
    "addi         s1, s1, 128             \n\t" \
    "vle8.v       v5, (s2)                \n\t" \
    "addi         s2, s2, 128             \n\t" \
    "vle8.v       v6, (s3)                \n\t" \
    "addi         s3, s3, 128             \n\t" \
    "vle8.v       v7, (s4)                \n\t" \
    "addi         s4, s4, 128             \n\t" \
    "vsetvli      t0, zero, e8, mf4       \n\t" \
    "vle8.v       v14, (s5)               \n\t" \
    "addi         s5, s5, 16              \n\t" \
    "vle8.v       v15, (s6)               \n\t" \
    "addi         s6, s6, 16              \n\t" \
    "addi         t5, t5, -1              \n\t" \
    "vsetvli      t0, zero, e8, m1        \n\t" \
    "vand.vi      v0, v4, 15              \n\t" \
    "vand.vi      v1, v5, 15              \n\t" \
    "vand.vi      v2, v6, 15              \n\t" \
    "vand.vi      v3, v7, 15              \n\t" \
    "vsrl.vi      v4, v4, 4               \n\t" \
    "vsrl.vi      v5, v5, 4               \n\t" \
    "vsrl.vi      v6, v6, 4               \n\t" \
    "vsrl.vi      v7, v7, 4               \n\t"

#define SQ4BIT_KERNEL_LOAD_ZP_16X1              \
    "vsetvli      t0, zero, e8, mf2       \n\t" \
    "vle8.v       v1, (s7)                \n\t" \
    "vsetvli      t0, zero, e8, m1        \n\t" \
    "vrgather.vv  v8, v1, v13             \n\t" \
    "vadd.vi      v13, v13, 4             \n\t" \
    "vrgather.vv  v9, v1, v13             \n\t" \
    "vadd.vi      v13, v13, 4             \n\t" \
    "vrgather.vv  v10, v1, v13            \n\t" \
    "vadd.vi      v13, v13, 4             \n\t" \
    "vrgather.vv  v11, v1, v13            \n\t" \
    "vadd.vi      v13, v13, -12           \n\t"

// using for M4Kernel
#define LOAD_B_16x8x2                           \
    "vsetvli      t0, zero, e8, m1        \n\t" \
    "vle8.v       v6, (s1)                \n\t" \
    "addi         s1, s1, 32*4            \n\t" \
    "vle8.v       v7, (s2)                \n\t" \
    "addi         s2, s2, 32*4            \n\t" \
    "vle8.v       v8, (s3)                \n\t" \
    "addi         s3, s3, 32*4            \n\t" \
    "vle8.v       v9, (s4)                \n\t" \
    "addi         s4, s4, 32*4            \n\t" \
                                                \
    "vand.vi      v2, v6, 15              \n\t" \
    "vand.vi      v3, v7, 15              \n\t" \
    "vand.vi      v4, v8, 15              \n\t" \
    "vand.vi      v5, v9, 15              \n\t" \
                                                \
    "vsrl.vi      v6, v6, 4               \n\t" \
    "vsrl.vi      v7, v7, 4               \n\t" \
    "vsrl.vi      v8, v8, 4               \n\t" \
    "vsrl.vi      v9, v9, 4               \n\t"

// [s2|s5, s3, s4, s6]
#define LOAD_SCALE_4x16_FP16                    \
    "addi         s2, s5, -8              \n\t" \
    "addi         s3, s5, 8               \n\t" \
    "addi         s4, s5, 16              \n\t" \
    "addi         s6, s5, 24              \n\t" \
    "li           t1, 0xf0                \n\t" \
    "vmv.s.x      v0, t1                  \n\t" \
    "vsetvli      t0, zero, e16, mf4      \n\t" \
    "vle16.v      v9, (s5)                \n\t" \
    "vle16.v      v11, (s3)               \n\t" \
    "vle16.v      v13, (s4)               \n\t" \
    "vle16.v      v15, (s6)               \n\t" \
    "vsetvli      t0, zero, e16, mf2      \n\t" \
    "vle16.v      v9, (s2), v0.t          \n\t" \
    "vle16.v      v11, (s5), v0.t         \n\t" \
    "vle16.v      v13, (s3), v0.t         \n\t" \
    "vle16.v      v15, (s4), v0.t         \n\t" \
    "vfwcvt.f.f.v v8, v9                  \n\t" \
    "vfwcvt.f.f.v v10, v11                \n\t" \
    "vfwcvt.f.f.v v12, v13                \n\t" \
    "vfwcvt.f.f.v v14, v15                \n\t" \
    "vsetvli      t0, zero, e32, m1       \n\t" \
    "vmv.v.v      v9, v8                  \n\t" \
    "vmv.v.v      v11, v10                \n\t" \
    "vmv.v.v      v13, v12                \n\t" \
    "vmv.v.v      v15, v14                \n\t" \
    "li           t1, 0xf0                \n\t" \
    "vmv.s.x      v0, t1                  \n\t" \
    "vsetvli      t0, zero, e32, mf2      \n\t" \
    "vfmul.vf     v8, v8, f1              \n\t" \
    "vfmul.vf     v10, v10, f1            \n\t" \
    "vfmul.vf     v12, v12, f1            \n\t" \
    "vfmul.vf     v14, v14, f1            \n\t" \
    "vfmul.vf     v9, v9, f3              \n\t" \
    "vfmul.vf     v11, v11, f3            \n\t" \
    "vfmul.vf     v13, v13, f3            \n\t" \
    "vfmul.vf     v15, v15, f3            \n\t" \
    "vsetvli      t0, zero, e32, m1       \n\t" \
    "vfmul.vf     v8, v8, f2, v0.t        \n\t" \
    "vfmul.vf     v10, v10, f2, v0.t      \n\t" \
    "vfmul.vf     v12, v12, f2, v0.t      \n\t" \
    "vfmul.vf     v14, v14, f2, v0.t      \n\t" \
    "vfmul.vf     v9, v9, f4, v0.t        \n\t" \
    "vfmul.vf     v11, v11, f4, v0.t      \n\t" \
    "vfmul.vf     v13, v13, f4, v0.t      \n\t" \
    "vfmul.vf     v15, v15, f4, v0.t      \n\t"

// [s2|s5, s3, s4, s6]
#define LOAD_SCALE_4x16                         \
    "addi         s2, s5, -16             \n\t" \
    "addi         s3, s5, 16              \n\t" \
    "addi         s4, s5, 32              \n\t" \
    "addi         s6, s5, 48              \n\t" \
    "li           t1, 0xf0                \n\t" \
    "vmv.s.x      v0, t1                  \n\t" \
    "vsetvli      t0, zero, e32, mf2      \n\t" \
    "vle32.v      v8, (s5)                \n\t" \
    "vle32.v      v10, (s3)               \n\t" \
    "vle32.v      v12, (s4)               \n\t" \
    "vle32.v      v14, (s6)               \n\t" \
    "vsetvli      t0, zero, e32, m1       \n\t" \
    "vle32.v      v8, (s2), v0.t          \n\t" \
    "vle32.v      v10, (s5), v0.t         \n\t" \
    "vle32.v      v12, (s3), v0.t         \n\t" \
    "vle32.v      v14, (s4), v0.t         \n\t" \
    "vmv.v.v      v9, v8                  \n\t" \
    "vmv.v.v      v11, v10                \n\t" \
    "vmv.v.v      v13, v12                \n\t" \
    "vmv.v.v      v15, v14                \n\t" \
    "vsetvli      t0, zero, e32, mf2      \n\t" \
    "vfmul.vf     v8, v8, f1              \n\t" \
    "vfmul.vf     v10, v10, f1            \n\t" \
    "vfmul.vf     v12, v12, f1            \n\t" \
    "vfmul.vf     v14, v14, f1            \n\t" \
    "vfmul.vf     v9, v9, f3              \n\t" \
    "vfmul.vf     v11, v11, f3            \n\t" \
    "vfmul.vf     v13, v13, f3            \n\t" \
    "vfmul.vf     v15, v15, f3            \n\t" \
    "vsetvli      t0, zero, e32, m1       \n\t" \
    "vfmul.vf     v8, v8, f2, v0.t        \n\t" \
    "vfmul.vf     v10, v10, f2, v0.t      \n\t" \
    "vfmul.vf     v12, v12, f2, v0.t      \n\t" \
    "vfmul.vf     v14, v14, f2, v0.t      \n\t" \
    "vfmul.vf     v9, v9, f4, v0.t        \n\t" \
    "vfmul.vf     v11, v11, f4, v0.t      \n\t" \
    "vfmul.vf     v13, v13, f4, v0.t      \n\t" \
    "vfmul.vf     v15, v15, f4, v0.t      \n\t"

//[s1| BIAS, s2, s3, s4]
#define LOAD_BIAS                               \
    "vsetvli      t0, zero, e32, mf2      \n\t" \
    "li           t1, 0xf0                \n\t" \
    "vmv.s.x      v0, t1                  \n\t" \
    "addi         s1, %[BIAS], -16        \n\t" \
    "addi         s2, %[BIAS], 16         \n\t" \
    "addi         s3, %[BIAS], 32         \n\t" \
    "addi         s4, %[BIAS], 48         \n\t" \
                                                \
    "vle32.v      v24, (%[BIAS])          \n\t" \
    "vle32.v      v26, (s2)               \n\t" \
    "vle32.v      v28, (s3)               \n\t" \
    "vle32.v      v30, (s4)               \n\t" \
    "vsetvli      t0, zero, e32, m1       \n\t" \
    "vle32.v      v24, (s1), v0.t         \n\t" \
    "vle32.v      v26, (%[BIAS]), v0.t    \n\t" \
    "vle32.v      v28, (s2), v0.t         \n\t" \
    "vle32.v      v30, (s3), v0.t         \n\t" \
    "vmv.v.v      v25, v24                \n\t" \
    "vmv.v.v      v27, v26                \n\t" \
    "vmv.v.v      v29, v28                \n\t" \
    "vmv.v.v      v31, v30                \n\t"

#define SQ4BIT_KERNEL_COMP_4x16x16              \
    "vmadot       v16, v10, v2            \n\t" \
    "vmadot       v18, v10, v3            \n\t" \
    "vmadot       v20, v10, v4            \n\t" \
    "vmadot       v22, v10, v5            \n\t" \
    "vmadot       v16, v11, v6            \n\t" \
    "vmadot       v18, v11, v7            \n\t" \
    "vmadot       v20, v11, v8            \n\t" \
    "vmadot       v22, v11, v9            \n\t"

#define SAVE_RESULT_4x16                        \
    "addi         a1, %[C], 0             \n\t" \
    "add          a2, %[C], %[LDC]        \n\t" \
    "add          a3, a2, %[LDC]          \n\t" \
    "add          a4, a3, %[LDC]          \n\t" \
    "addi         a2, a2, -16             \n\t" \
    "addi         a4, a4, -16             \n\t" \
    "li           t1, 0xf0                \n\t" \
    "vmv.s.x      v0, t1                  \n\t" \
    "vsetvli      t0, zero, e32, mf2      \n\t" \
                                                \
    "vse32.v      v24, (a1)               \n\t" \
    "addi         a1, a1, 16              \n\t" \
    "vse32.v      v25, (a3)               \n\t" \
    "addi         a3, a3, 16              \n\t" \
                                                \
    "vse32.v      v26, (a1)               \n\t" \
    "addi         a1, a1, 16              \n\t" \
    "vse32.v      v27, (a3)               \n\t" \
    "addi         a3, a3, 16              \n\t" \
                                                \
    "vse32.v      v28, (a1)               \n\t" \
    "addi         a1, a1, 16              \n\t" \
    "vse32.v      v29, (a3)               \n\t" \
    "addi         a3, a3, 16              \n\t" \
                                                \
    "vse32.v      v30, (a1)               \n\t" \
    "vse32.v      v31, (a3)               \n\t" \
    "vsetvli      t0, zero, e32, m1       \n\t" \
                                                \
    "vse32.v      v24, (a2), v0.t         \n\t" \
    "addi         a2, a2, 16              \n\t" \
    "vse32.v      v25, (a4), v0.t         \n\t" \
    "addi         a4, a4, 16              \n\t" \
                                                \
    "vse32.v      v26, (a2), v0.t         \n\t" \
    "addi         a2, a2, 16              \n\t" \
    "vse32.v      v27, (a4), v0.t         \n\t" \
    "addi         a4, a4, 16              \n\t" \
                                                \
    "vse32.v      v28, (a2), v0.t         \n\t" \
    "addi         a2, a2, 16              \n\t" \
    "vse32.v      v29, (a4), v0.t         \n\t" \
    "addi         a4, a4, 16              \n\t" \
                                                \
    "vse32.v      v30, (a2), v0.t         \n\t" \
    "vse32.v      v31, (a4), v0.t         \n\t"

#define SQ4BIT_KERNEL_LOAD_ZP_16X1_v2           \
    "vsetvli      t0, zero, e8, mf2       \n\t" \
    "vle8.v       v11, (s6)               \n\t" \
    "vsetvli      t0, zero, e8, m1        \n\t" \
    "vrgather.vv  v12, v11, v1            \n\t" \
    "vadd.vi      v1, v1, 4               \n\t" \
    "vrgather.vv  v13, v11, v1            \n\t" \
    "vadd.vi      v1, v1, 4               \n\t" \
    "vrgather.vv  v14, v11, v1            \n\t" \
    "vadd.vi      v1, v1, 4               \n\t" \
    "vrgather.vv  v15, v11, v1            \n\t" \
    "vadd.vi      v1, v1, -12             \n\t"

template <bool HasZeroPoint, bool HasFloatOffset = false>
void SQ4BitGemmM4Kernel_CompInt8_ScaleFp16_Impl(size_t          BlkLen,
                                                const uint8_t * QuantA,
                                                const uint8_t * QuantBData,
                                                float *         C,
                                                size_t          CountN,
                                                size_t          BlockCountK,
                                                const size_t    ldc) {
    size_t       LDC   = ldc * sizeof(float);
    const size_t INNER = BlkLen / 16;
    float        tmp[4 * 16];

    if constexpr (HasZeroPoint) {
        for (size_t n = 0; n < CountN; n += 16) {
            size_t    NBLKS         = (CountN - n) > 16 ? 16 : CountN - n;
            uint8_t * QuantBDataPtr = (uint8_t *) QuantBData +             //
                                      n * BlockCountK * BlkLen / 2 +       // b data
                                      n * BlockCountK * sizeof(uint8_t) +  // zp
                                      n * BlockCountK * sizeof(_Float16);  // scale
            float * CPtr = C + n;
            if (NBLKS < 16) {
                CPtr = tmp;
                LDC  = 16 * sizeof(float);
            }

            __asm__ volatile(
                "vsetvli            t0, zero, e32, m8           \n\t"
                "vxor.vv            v24, v24, v24               \n\t"
                "addi               t3, %[BlockCountK], 0       \n\t"
                "vsetvli            t0, zero, e8, m1            \n\t"
                "li                 s1, 24                      \n\t"
                "vmv.v.i            v1, 3                       \n\t"
                "vsetvli            t0, s1, e8, m1              \n\t"
                "vmv.v.i            v1, 2                       \n\t"
                "vsetvli            t0, zero, e8, mf2           \n\t"
                "vmv.v.i            v1, 1                       \n\t"
                "vsetvli            t0, zero, e8, mf4           \n\t"
                "vmv.v.i            v1, 0                       \n\t"
                "addi               a1, %[A], 0                 \n\t"
                "addi               s1, %[B], 0                 \n\t"
                "BLOCK_COUNTK_LOOP%=:                           \n\t"
                // scale offset
                "addi               s5, s1, 0                   \n\t"
                // zp offset
                "addi               s6, s1, 32                  \n\t"
                "addi               s1, s6, 16                  \n\t"
                "addi               s2, s1, 32                  \n\t"
                "addi               s3, s1, 32*2                \n\t"
                "addi               s4, s1, 32*3                \n\t"

                "vsetvli            t0, zero, e32, m8           \n\t"
                "vxor.vv            v16, v16, v16               \n\t"
                // load a scale
                "flw                f1, (a1)                    \n\t"
                "flw                f2, 4(a1)                   \n\t"
                "flw                f3, 8(a1)                   \n\t"
                "flw                f4, 12(a1)                  \n\t"
                "addi               a1, a1, 16                  \n\t"
                "addi               t2, %[INNER], 0             \n\t"

                SQ4BIT_KERNEL_LOAD_ZP_16X1_v2

                "BLOCK_INNER_LOOP%=:                            \n\t"

                LOAD_B_16x8x2

                "vle8.v             v10, (a1)                   \n\t"
                "addi               a1, a1, 32                  \n\t"
                "vle8.v             v11, (a1)                   \n\t"
                "addi               a1, a1, 32                  \n\t"
                "vsub.vv            v2, v2, v12                 \n\t"
                "vsub.vv            v6, v6, v12                 \n\t"
                "vsub.vv            v3, v3, v13                 \n\t"
                "vsub.vv            v7, v7, v13                 \n\t"
                "vsub.vv            v4, v4, v14                 \n\t"
                "vsub.vv            v8, v8, v14                 \n\t"
                "vsub.vv            v5, v5, v15                 \n\t"
                "vsub.vv            v9, v9, v15                 \n\t"

                SQ4BIT_KERNEL_COMP_4x16x16

                "addi               t2, t2, -1                  \n\t"
                "bnez               t2, BLOCK_INNER_LOOP%=      \n\t"

                LOAD_SCALE_4x16_FP16

                "vsetvli            t0, zero, e32, m8           \n\t"
                "vfcvt.f.x.v        v16, v16                    \n\t"
                "vfmacc.vv          v24, v16, v8                \n\t"
                "addi               t3, t3, -1                  \n\t"
                "bnez               t3, BLOCK_COUNTK_LOOP%=     \n\t"

                "RESULT_SAVE%=:                                 \n\t"

                SAVE_RESULT_4x16

                :
                : [INNER] "r"(INNER), [A] "r"(QuantA), [B] "r"(QuantBDataPtr), [LDC] "r"(LDC),
                  [BlockCountK] "r"(BlockCountK), [C] "r"(CPtr)
                : "cc", "t0", "t1", "t2", "t3", "a1", "a2", "a3", "a4", "f1", "f2", "f3", "f4", "s1", "s2", "s3", "s4",
                  "s5", "s6");
        }
    } else {
        for (size_t n = 0; n < CountN; n += 16) {
            size_t    NBLKS         = (CountN - n) > 16 ? 16 : CountN - n;
            uint8_t * QuantBDataPtr = (uint8_t *) QuantBData +             //
                                      n * BlockCountK * BlkLen / 2 +       // b data
                                      n * BlockCountK * (HasFloatOffset ? 2 * sizeof(float) : sizeof(_Float16));
            float * CPtr = C + n;
            if (NBLKS < 16) {
                CPtr = tmp;
                LDC  = 16 * sizeof(float);
            }

            __asm__ volatile(
                "vsetvli            t0, zero, e32, m8           \n\t"
                "vxor.vv            v24, v24, v24               \n\t"
                "addi               t3, %[BlockCountK], 0       \n\t"
                "addi               a1, %[A], 0                 \n\t"
                "addi               s1, %[B], 0                 \n\t"
                "BLOCK_COUNTK_LOOP%=:                           \n\t"
                "addi               s5, s1, 0                   \n\t"
                ".if %[FP32]                                   \n\t"
                "addi               s1, s5, 128                \n\t"
                ".else                                         \n\t"
                "addi               s1, s5, 32                  \n\t"
                ".endif                                        \n\t"
                "addi               s2, s1, 32                  \n\t"
                "addi               s3, s1, 32*2                \n\t"
                "addi               s4, s1, 32*3                \n\t"
                "vsetvli            t0, zero, e32, m8           \n\t"
                "vxor.vv            v16, v16, v16               \n\t"
                // load a scale
                "flw                f1, (a1)                    \n\t"
                "flw                f2, 4(a1)                   \n\t"
                "flw                f3, 8(a1)                   \n\t"
                "flw                f4, 12(a1)                  \n\t"
                "addi               a1, a1, 16                  \n\t"
                ".if %[FP32]                                   \n\t"
                "flw f5, 128(a1)                               \n\t"
                "flw f6, 132(a1)                               \n\t"
                "flw f7, 136(a1)                               \n\t"
                "flw f8, 140(a1)                               \n\t"
                ".endif                                        \n\t"
                "addi               t2, %[INNER], 0             \n\t"
                "BLOCK_INNER_LOOP%=:                            \n\t"

                LOAD_B_16x8x2

                "vsetvli            t0, zero, e8, m1            \n\t"
                "vle8.v             v10, (a1)                   \n\t"
                "addi               a1, a1, 32                  \n\t"
                "vle8.v             v11, (a1)                   \n\t"
                "addi               a1, a1, 32                  \n\t"
                "vadd.vi            v2, v2, -8                  \n\t"
                "vadd.vi            v3, v3, -8                  \n\t"
                "vadd.vi            v4, v4, -8                  \n\t"
                "vadd.vi            v5, v5, -8                  \n\t"
                "vadd.vi            v6, v6, -8                  \n\t"
                "vadd.vi            v7, v7, -8                  \n\t"
                "vadd.vi            v8, v8, -8                  \n\t"
                "vadd.vi            v9, v9, -8                  \n\t"

                SQ4BIT_KERNEL_COMP_4x16x16

                "addi               t2, t2, -1                  \n\t"
                "bnez               t2, BLOCK_INNER_LOOP%=      \n\t"

                ".if %[FP32]                                   \n\t"
                "addi a1, a1, 16                               \n\t"
                LOAD_SCALE_4x16
                ".else                                         \n\t"
                LOAD_SCALE_4x16_FP16
                ".endif                                        \n\t"

                "vsetvli            t0, zero, e32, m8           \n\t"
                "vfcvt.f.x.v        v16, v16                    \n\t"
                "vfmacc.vv          v24, v16, v8                \n\t"
                ".if %[FP32]                                   \n\t"
                "addi s5, s5, 64                               \n\t"
                "fmv.s f1, f5                                  \n\t"
                "fmv.s f2, f6                                  \n\t"
                "fmv.s f3, f7                                  \n\t"
                "fmv.s f4, f8                                  \n\t"
                LOAD_SCALE_4x16
                "vsetvli t0, zero, e32, m8                     \n\t"
                "vfadd.vv v24, v24, v8                         \n\t"
                ".endif                                        \n\t"
                "addi               t3, t3, -1                  \n\t"
                "bnez               t3, BLOCK_COUNTK_LOOP%=     \n\t"
                "RESULT_SAVE%=:                                 \n\t"

                SAVE_RESULT_4x16

                :
                : [INNER] "r"(INNER), [A] "r"(QuantA), [B] "r"(QuantBDataPtr), [LDC] "r"(LDC),
                  [BlockCountK] "r"(BlockCountK), [C] "r"(CPtr), [FP32] "i"(HasFloatOffset)
                : "cc", "t0", "t1", "t2", "t3", "a1", "a2", "a3", "a4", "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "s1", "s2", "s3", "s4",
                  "s5", "s6", "memory", "v0", "v1", "v2", "v3", "v4", "v5", "v6", "v7",
                  "v8", "v9", "v10", "v11", "v12", "v13", "v14", "v15", "v16", "v17", "v18", "v19",
                  "v20", "v21", "v22", "v23", "v24", "v25", "v26", "v27", "v28", "v29", "v30", "v31");
            if constexpr (HasFloatOffset) {
                if (NBLKS < 16) {
                    for (size_t r = 0; r < 4; r++) {
                        std::memcpy(C + r * ldc + n, tmp + r * 16, NBLKS * sizeof(float));
                    }
                }
            }
        }
    }
}

template <bool HasZeroPoint, bool HasFloatOffset = false, bool CachedActivation = true>
void SQ4BitGemmM1Kernel_CompInt8_ScaleFp16_Impl(size_t          BlkLen,
                                                const uint8_t * QuantA,
                                                const uint8_t * QuantBData,
                                                float *         C,
                                                size_t          CountN,
                                                size_t          BlockCountK,
                                                const size_t    ldc) {
    GGML_UNUSED(ldc);
    size_t INNER = BlkLen / 16;

    if constexpr (HasZeroPoint) {
        for (size_t n = 0; n < CountN; n += 16) {
            size_t    nblks         = (CountN - n) > 16 ? 16 : CountN - n;
            uint8_t * QuantBDataPtr = (uint8_t *) QuantBData +             //
                                      n * BlockCountK * BlkLen / 2 +       // b data
                                      n * BlockCountK * sizeof(uint8_t) +  // zp
                                      n * BlockCountK * sizeof(_Float16);  // scale
            float * CPtr = C + n;
            size_t  cnt  = BlockCountK;

            __asm__ volatile(
                "vsetvli      t0, zero, e32, m4       \n\t"
                "vxor.vv      v28, v28, v28           \n\t"

                "vsetvli      t0, zero, e8, m1        \n\t"
                "vmv.v.i      v13, 3                  \n\t"
                "li           s1, 24                  \n\t"
                "vsetvli      t0, s1, e8, m1          \n\t"
                "vmv.v.i      v13, 2                  \n\t"
                "vsetvli      t0, zero, e8, mf2       \n\t"
                "vmv.v.i      v13, 1                  \n\t"
                "vsetvli      t0, zero, e8, mf4       \n\t"
                "vmv.v.i      v13, 0                  \n\t"

                "addi         s1, %[B], 0             \n\t"
                "addi         s2, %[B], 8             \n\t"
                "addi         s3, %[B], 16            \n\t"
                "addi         s4, %[B], 24            \n\t"

                "addi         s7, %[B], 32            \n\t"

                "addi         s5, %[A], 0             \n\t"
                "addi         s6, %[A], 12            \n\t"
                "LOOP_K%=:                            \n\t"
                "vsetvli      t0, zero, e16, mf4      \n\t"
                "vle16.v      v4, (s1)                \n\t"
                "addi         s1, s1, 48              \n\t"
                "vle16.v      v5, (s2)                \n\t"
                "addi         s2, s2, 72              \n\t"
                "vle16.v      v6, (s3)                \n\t"
                "addi         s3, s3, 96              \n\t"
                "vle16.v      v7, (s4)                \n\t"
                "addi         s4, s4, 120             \n\t"
                "flw          f1, (s5)                \n\t"
                "addi         s5, s5, 4               \n\t"

                "vfwcvt.f.f.v v8, v4                  \n\t"
                "vfwcvt.f.f.v v9, v5                  \n\t"
                "vfwcvt.f.f.v v10, v6                 \n\t"
                "vfwcvt.f.f.v v11, v7                 \n\t"
                "vsetvli      t0, zero, e32, mf2      \n\t"

                "addi         t5, %[INNER], 0         \n\t"
                "vxor.vv      v16, v16, v16           \n\t"
                "vxor.vv      v18, v18, v18           \n\t"
                "vxor.vv      v20, v20, v20           \n\t"
                "vxor.vv      v22, v22, v22           \n\t"
                "vfmul.vf     v24, v8, f1             \n\t"
                "vfmul.vf     v25, v9, f1             \n\t"
                "vfmul.vf     v26, v10, f1            \n\t"
                "vfmul.vf     v27, v11, f1            \n\t"
                "addi         %[CNT], %[CNT], -1      \n\t"

                SQ4BIT_KERNEL_LOAD_ZP_16X1

                "LOOP_INNER%=:                        \n\t"

                SQ4BIT_KERNEL_LOAD_1x8x2_4X8X4

                "vsub.vv      v0, v0, v8              \n\t"
                "vsub.vv      v4, v4, v8              \n\t"
                "vsub.vv      v1, v1, v9              \n\t"
                "vsub.vv      v5, v5, v9              \n\t"
                "vsub.vv      v2, v2, v10             \n\t"
                "vsub.vv      v6, v6, v10             \n\t"
                "vsub.vv      v3, v3, v11             \n\t"
                "vsub.vv      v7, v7, v11             \n\t"

                SQ4BIT_KERNEL_COMP_1x8x2_4X8X4

                "bnez         t5, LOOP_INNER%=        \n\t"
                "vsetvli      t0, zero, e32, mf2      \n\t"

                SQ4BIT_KERNEL_ACC_F16_1X4X4
                "addi         s7, s1, 32              \n\t"

                "bnez         %[CNT], LOOP_K%=        \n\t"
                "addi         t3, zero, 16            \n\t"
                "addi         s1, %[C], 16            \n\t"
                "addi         s2, %[C], 32            \n\t"
                "addi         s3, %[C], 48            \n\t"
                "blt          %[NBLKS], t3, ST_TAIL%= \n\t"
                "vse32.v      v28, (%[C])             \n\t"
                "vse32.v      v29, (s1)               \n\t"
                "vse32.v      v30, (s2)               \n\t"
                "vse32.v      v31, (s3)               \n\t"
                "jal          x0, END%=               \n\t"

                "ST_TAIL%=:                           \n\t"
                "vsetvli      t0, %[NBLKS], e32, mf2  \n\t"
                "sub          %[NBLKS], %[NBLKS], t0  \n\t"
                "vse32.v      v28, (%[C])             \n\t"
                "vsetvli      t0, %[NBLKS], e32, mf2  \n\t"
                "sub          %[NBLKS], %[NBLKS], t0  \n\t"
                "vse32.v      v29, (s1)               \n\t"
                "vsetvli      t0, %[NBLKS], e32, mf2  \n\t"
                "sub          %[NBLKS], %[NBLKS], t0  \n\t"
                "vse32.v      v30, (s2)               \n\t"
                "vsetvli      t0, %[NBLKS], e32, mf2  \n\t"
                "sub          %[NBLKS], %[NBLKS], t0  \n\t"
                "vse32.v      v31, (s3)               \n\t"
                "END%=:                               \n\t"

                : [CNT] "+r"(cnt), [NBLKS] "+r"(nblks)
                : [INNER] "r"(INNER), [A] "r"(QuantA), [B] "r"(QuantBDataPtr), [C] "r"(CPtr)
                : "cc", "t0", "t5", "t3", "f1", "s1", "s2", "s3", "s4", "s5", "s6", "s7");
        }
    } else {
        for (size_t n = 0; n < CountN; n += 16) {
            size_t    nblks         = (CountN - n) > 16 ? 16 : CountN - n;
            uint8_t * QuantBDataPtr = (uint8_t *) QuantBData +             //
                                      n * BlockCountK * BlkLen / 2 +       // b data
                                      n * BlockCountK * (HasFloatOffset ? 2 * sizeof(float) : sizeof(_Float16));
            float * CPtr = C + n;
            size_t  cnt  = BlockCountK;

            __asm__ volatile(
                "vsetvli      t0, zero, e32, m4       \n\t"
                "vxor.vv      v28, v28, v28           \n\t"
                "addi         s1, %[B], 0             \n\t"
                ".if %[FP32]                                   \n\t"
                "addi         s2, %[B], 16                     \n\t"
                "addi         s3, %[B], 32                     \n\t"
                "addi         s4, %[B], 48                     \n\t"
                ".else                                         \n\t"
                "addi         s2, %[B], 8             \n\t"
                "addi         s3, %[B], 16            \n\t"
                "addi         s4, %[B], 24            \n\t"
                ".endif                                        \n\t"

                "addi         s5, %[A], 0             \n\t"
                "addi         s6, %[A], 12            \n\t"
                "LOOP_K%=:                            \n\t"
                ".if %[FP32]                                   \n\t"
                "vsetvli      t0, zero, e32, mf2               \n\t"
                "vle32.v      v8, (s1)                         \n\t"
                "addi         s1, s1, 128                      \n\t"
                "vle32.v      v9, (s2)                         \n\t"
                "addi         s2, s2, 144                      \n\t"
                "vle32.v      v10, (s3)                        \n\t"
                "addi         s3, s3, 160                      \n\t"
                "vle32.v      v11, (s4)                        \n\t"
                "addi         s4, s4, 176                      \n\t"
                "flw          f1, (s5)                         \n\t"
                "addi         s5, s5, 4                        \n\t"
                ".else                                         \n\t"
                "vsetvli      t0, zero, e16, mf4      \n\t"
                "vle16.v      v4, (s1)                \n\t"
                "addi         s1, s1, 32              \n\t"
                "vle16.v      v5, (s2)                \n\t"
                "addi         s2, s2, 56              \n\t"
                "vle16.v      v6, (s3)                \n\t"
                "addi         s3, s3, 80              \n\t"
                "vle16.v      v7, (s4)                \n\t"
                "addi         s4, s4, 104             \n\t"
                "flw          f1, (s5)                \n\t"
                "addi         s5, s5, 4               \n\t"

                "vfwcvt.f.f.v v8, v4                  \n\t"
                "vfwcvt.f.f.v v9, v5                  \n\t"
                "vfwcvt.f.f.v v10, v6                 \n\t"
                "vfwcvt.f.f.v v11, v7                 \n\t"
                "vsetvli      t0, zero, e32, mf2      \n\t"

                ".endif                                        \n\t"
                "addi         t5, %[INNER], 0         \n\t"
                "vxor.vv      v16, v16, v16           \n\t"
                "vxor.vv      v18, v18, v18           \n\t"
                "vxor.vv      v20, v20, v20           \n\t"
                "vxor.vv      v22, v22, v22           \n\t"
                "vfmul.vf     v24, v8, f1             \n\t"
                "vfmul.vf     v25, v9, f1             \n\t"
                "vfmul.vf     v26, v10, f1            \n\t"
                "vfmul.vf     v27, v11, f1            \n\t"
                "addi         %[CNT], %[CNT], -1      \n\t"
                ".if %[FP32]                                   \n\t"
                ".if %[CACHED_A]                               \n\t"
                "flw f2, 32(s5)                                \n\t"
                ".else                                         \n\t"
                Q4_K_SUM_M1_ROW
                ".endif                                        \n\t"
                ".endif                                        \n\t"
                "vsetvli      t0, zero, e8, m1        \n\t"
                "LOOP_INNER%=:                        \n\t"

                SQ4BIT_KERNEL_LOAD_1x8x2_4X8X4

                "vadd.vi      v0, v0, -8              \n\t"
                "vadd.vi      v1, v1, -8              \n\t"
                "vadd.vi      v2, v2, -8              \n\t"
                "vadd.vi      v3, v3, -8              \n\t"
                "vadd.vi      v4, v4, -8              \n\t"
                "vadd.vi      v5, v5, -8              \n\t"
                "vadd.vi      v6, v6, -8              \n\t"
                "vadd.vi      v7, v7, -8              \n\t"

                SQ4BIT_KERNEL_COMP_1x8x2_4X8X4

                "bnez         t5, LOOP_INNER%=        \n\t"
                "vsetvli      t0, zero, e32, mf2      \n\t"

                ".if %[FP32]                                   \n\t"
                ".if %[CACHED_A]                               \n\t"
                "addi s5, s5, 4                                \n\t"
                ".endif                                        \n\t"
                SQ4BIT_KERNEL_ACC_1X4X4
                "addi s7, s1, -320                             \n\t"
                "vle32.v v8, (s7)                              \n\t"
                "addi s7, s7, 16                               \n\t"
                "vle32.v v9, (s7)                              \n\t"
                "addi s7, s7, 16                               \n\t"
                "vle32.v v10, (s7)                             \n\t"
                "addi s7, s7, 16                               \n\t"
                "vle32.v v11, (s7)                             \n\t"
                "vfmacc.vf v28, f2, v8                         \n\t"
                "vfmacc.vf v29, f2, v9                         \n\t"
                "vfmacc.vf v30, f2, v10                        \n\t"
                "vfmacc.vf v31, f2, v11                        \n\t"
                ".else                                         \n\t"
                SQ4BIT_KERNEL_ACC_F16_1X4X4
                ".endif                                        \n\t"

                "bnez         %[CNT], LOOP_K%=        \n\t"
                "addi         t3, zero, 16            \n\t"
                "addi         s1, %[C], 16            \n\t"
                "addi         s2, %[C], 32            \n\t"
                "addi         s3, %[C], 48            \n\t"
                "blt          %[NBLKS], t3, ST_TAIL%= \n\t"
                "vse32.v      v28, (%[C])             \n\t"
                "vse32.v      v29, (s1)               \n\t"
                "vse32.v      v30, (s2)               \n\t"
                "vse32.v      v31, (s3)               \n\t"
                "jal          x0, END%=               \n\t"

                "ST_TAIL%=:                           \n\t"
                "vsetvli      t0, %[NBLKS], e32, mf2  \n\t"
                "sub          %[NBLKS], %[NBLKS], t0  \n\t"
                "vse32.v      v28, (%[C])             \n\t"
                "vsetvli      t0, %[NBLKS], e32, mf2  \n\t"
                "sub          %[NBLKS], %[NBLKS], t0  \n\t"
                "vse32.v      v29, (s1)               \n\t"
                "vsetvli      t0, %[NBLKS], e32, mf2  \n\t"
                "sub          %[NBLKS], %[NBLKS], t0  \n\t"
                "vse32.v      v30, (s2)               \n\t"
                "vsetvli      t0, %[NBLKS], e32, mf2  \n\t"
                "sub          %[NBLKS], %[NBLKS], t0  \n\t"
                "vse32.v      v31, (s3)               \n\t"
                "END%=:                               \n\t"

                : [CNT] "+r"(cnt), [NBLKS] "+r"(nblks)
                : [INNER] "r"(INNER), [A] "r"(QuantA), [B] "r"(QuantBDataPtr), [C] "r"(CPtr), [FP32] "i"(HasFloatOffset),
                  [CACHED_A] "i"(CachedActivation)
                : "cc", "t0", "t5", "t3", "f1", "s1", "s2", "s3", "s4", "s5", "s6", "s7", "f2", "memory",
                  "v0", "v1", "v2", "v3", "v4", "v5", "v6", "v7", "v8", "v9", "v10", "v11", "v12", "v13",
                  "v14", "v15", "v16", "v17", "v18", "v19", "v20", "v21", "v22", "v23", "v24", "v25",
                  "v26", "v27", "v28", "v29", "v30", "v31");
        }
    }
}
}  // namespace

namespace ime1 {

// Expanded only in the opt-in Prefill buffer. A subblock has two
// K=8 tiles and four columns per vmadot. Duplicate the integer scales
// for the two output rows held in each vector register.
struct alignas(q6_k_ime1_alignment) q6_k_ime1_block {
    int8_t qs[16][2][16][8];
    int8_t scales[16][4][8];
    ggml_half d[16];
};
static_assert(sizeof(q6_k_ime1_block) == 4640);


size_t q6_k_ime1_packed_size(int64_t k, int64_t n) {
    return size_t(k / QK_K) * size_t(n / 16) * sizeof(q6_k_ime1_block);
}

// The Q6_K super-block is split into two 128-value halves. Within each
// half, four 32-value planes share the low nibbles and high bit fields.
static inline int8_t q6_k_ime1_quant(const block_q6_K & block, int pos) {
    const int half = pos / 128;
    const int plane = (pos % 128) / 32;
    const int lane = pos % 32;
    const int low = block.ql[64 * half + 32 * (plane % 2) + lane];
    const int high = block.qh[32 * half + lane];
    return (((low >> (4 * (plane / 2))) & 15) | (((high >> (2 * plane)) & 3) << 4)) - 32;
}

void repack_q6_k_ime1(const void * src, void * dst, int64_t k, int64_t n) {
    const auto * weights = static_cast<const block_q6_K *>(src);
    auto * packed = static_cast<q6_k_ime1_block *>(dst);
    const int64_t blocks = k / QK_K;

    for (int64_t col = 0; col < n; col += 16) {
        for (int64_t block_index = 0; block_index < blocks; ++block_index) {
            auto & out = *packed++;
            for (int c = 0; c < 16; ++c) {
                const auto & in = weights[(col + c) * blocks + block_index];
                out.d[c] = in.d;
                for (int g = 0; g < 16; ++g) {
                    int8_t * scale = out.scales[g][c / 4];
                    scale[c % 4]     = in.scales[g];
                    scale[c % 4 + 4] = in.scales[g];
                    for (int j = 0; j < 16; ++j) {
                        out.qs[g][j / 8][c][j % 8] = q6_k_ime1_quant(in, 16 * g + j);
                    }
                }
            }
        }
    }
}

void transpose_q8_k_4rows_ime1(void * data, int64_t k) {
    auto * blocks = static_cast<block_q8_Kx4 *>(data);
    constexpr size_t vl = 32;
    const auto lanes = __riscv_vid_v_u8m1(vl);
    const auto indices = __riscv_vor_vv_u8m1(
        __riscv_vsll_vx_u8m1(__riscv_vand_vx_u8m1(lanes, 7, vl), 2, vl),
        __riscv_vsrl_vx_u8m1(lanes, 3, vl), vl);
    for (int64_t b = 0; b < k / QK_K; ++b) {
        for (int i = 0; i < QK_K * 4; i += vl) {
            auto * qs = reinterpret_cast<uint8_t *>(blocks[b].qs + i);
            const auto x = __riscv_vle8_v_u8m1(qs, vl);
            __riscv_vse8_v_u8m1(qs, __riscv_vrgather_vv_u8m1(x, indices, vl), vl);
        }
    }
}

// 4 activation rows and 16 weight columns. Each Q6_K group has a distinct
// signed scale. Accumulate scaled group dots as int32 before applying the
// two super-block scales in FP32, in the same order as the RVV kernel.
void gemm_q6_k_q8_k_ime1(int64_t k, float * output, size_t stride, const void * weights,
                         const void * activations, int64_t m, int64_t n) {
    const int64_t blocks = k / QK_K;
    const size_t ldc = stride * sizeof(float);
    const auto * packed = static_cast<const q6_k_ime1_block *>(weights);
    const auto * input = static_cast<const block_q8_Kx4 *>(activations);

    // Reuse each weight tile across four M4 groups before advancing N.
    constexpr int64_t rows_per_tile = 16;
    for (int64_t start_row = 0; start_row < m; start_row += rows_per_tile) {
        const int64_t end_row = std::min(start_row + rows_per_tile, m);
        for (int64_t col = 0; col < n; col += 16) {
            const auto * b = packed + col / 16 * blocks;
            for (int64_t row = start_row; row < end_row; row += 4) {
                const auto * a = input + row / 4 * blocks;
                auto * c = output + row * stride + col;
                __asm__ volatile(
                    "vsetvli t0, zero, e32, m8             \n\t"
                    "vmv.v.i v24, 0                       \n\t"
                    "mv a1, %[A]                          \n\t"
                    "mv s1, %[B]                          \n\t"
                    "mv t3, %[K]                          \n\t"
                    "Q6_BLOCK%=:                          \n\t"
                    "flw f1, 0(a1)                        \n\t"
                    "flw f2, 4(a1)                        \n\t"
                    "flw f3, 8(a1)                        \n\t"
                    "flw f4, 12(a1)                       \n\t"
                    "addi a1, a1, 16                      \n\t"
                    "li t1, %[SCALES]                     \n\t"
                    "add s5, s1, t1                       \n\t"
                    "li t2, 16                            \n\t"
                    "vsetvli t0, zero, e32, m8             \n\t"
                    "vmv.v.i v8, 0                        \n\t"
                    "Q6_GROUP%=:                          \n\t"
                    "vsetvli t0, zero, e32, m8             \n\t"
                    "vmv.v.i v16, 0                       \n\t"
                    "vsetvli t0, zero, e8, m1              \n\t"
                    "vl2re8.v v4, (a1)                    \n\t"
                    "vl4re8.v v0, (s1)                    \n\t"
                    "addi s1, s1, 128                     \n\t"
                    "vmadot v16, v4, v0                   \n\t"
                    "vmadot v18, v4, v1                   \n\t"
                    "vmadot v20, v4, v2                   \n\t"
                    "vmadot v22, v4, v3                   \n\t"
                    "vl4re8.v v0, (s1)                    \n\t"
                    "addi s1, s1, 128                     \n\t"
                    "addi a1, a1, 64                      \n\t"
                    "vmadot v16, v5, v0                   \n\t"
                    "vmadot v18, v5, v1                   \n\t"
                    "vmadot v20, v5, v2                   \n\t"
                    "vmadot v22, v5, v3                   \n\t"
                    "addi s2, s5, 8                       \n\t"
                    "addi s3, s5, 16                      \n\t"
                    "addi s4, s5, 24                      \n\t"
                    "vsetvli t0, zero, e32, m1             \n\t"
                    "vle8.v v4, (s5)                      \n\t"
                    "vle8.v v5, (s2)                      \n\t"
                    "vle8.v v6, (s3)                      \n\t"
                    "vle8.v v7, (s4)                      \n\t"
                    "vsext.vf4 v0, v4                     \n\t"
                    "vsext.vf4 v1, v5                     \n\t"
                    "vsext.vf4 v2, v6                     \n\t"
                    "vsext.vf4 v3, v7                     \n\t"
                    "vmacc.vv v8,  v0, v16                \n\t"
                    "vmacc.vv v9,  v0, v17                \n\t"
                    "vmacc.vv v10, v1, v18                \n\t"
                    "vmacc.vv v11, v1, v19                \n\t"
                    "vmacc.vv v12, v2, v20                \n\t"
                    "vmacc.vv v13, v2, v21                \n\t"
                    "vmacc.vv v14, v3, v22                \n\t"
                    "vmacc.vv v15, v3, v23                \n\t"
                    "addi s5, s5, 32                      \n\t"
                    "addi t2, t2, -1                      \n\t"
                    "bnez t2, Q6_GROUP%=                  \n\t"
                    "vmv8r.v v16, v8                      \n\t"
                    LOAD_SCALE_4x16_FP16
                    "vsetvli t0, zero, e32, m8             \n\t"
                    "vfcvt.f.x.v v16, v16                 \n\t"
                    "vfmacc.vv v24, v16, v8                \n\t"
                    "addi s1, s5, 32                      \n\t"
                    "addi a1, a1, %[SUMS]                 \n\t"
                    "addi t3, t3, -1                      \n\t"
                    "bnez t3, Q6_BLOCK%=                  \n\t"
                    SAVE_RESULT_4x16
                    :
                    : [A] "r"(a), [B] "r"(b), [C] "r"(c), [K] "r"(blocks), [LDC] "r"(ldc),
                      [SCALES] "i"(offsetof(q6_k_ime1_block, scales)), [SUMS] "i"(sizeof(a->bsums))
                    : "cc", "memory", "t0", "t1", "t2", "t3", "a1", "a2", "a3", "a4", "s1", "s2",
                      "s3", "s4", "s5", "s6", "f1", "f2", "f3", "f4", "v0", "v1", "v2", "v3", "v4", "v5",
                      "v6", "v7", "v8", "v9", "v10", "v11", "v12", "v13", "v14", "v15", "v16", "v17",
                      "v18", "v19", "v20", "v21", "v22", "v23", "v24", "v25", "v26", "v27", "v28", "v29",
                      "v30", "v31");
            }
        }
    }
}


// Direct K=8 byte groups for vmadot. Segment loads fetch scales in the
// order of the four independent groups of output columns.
struct alignas(q6_k_ime1_alignment) q6_k_ime1_decode_block {
    int8_t qs[16][2][16][8];
    int8_t scales[16][4][4];
    ggml_half d[4][4];
};
static_assert(sizeof(q6_k_ime1_decode_block) == 4384);

size_t q6_k_ime1_decode_packed_size(int64_t k, int64_t n) {
    return size_t(k / QK_K) * size_t(n / 16) * sizeof(q6_k_ime1_decode_block);
}

void repack_q6_k_ime1_decode(const void * src, void * dst, int64_t k, int64_t n) {
    const auto * weights = static_cast<const block_q6_K *>(src);
    auto * packed = static_cast<q6_k_ime1_decode_block *>(dst);
    const int64_t blocks = k / QK_K;

    for (int64_t col = 0; col < n; col += 16) {
        for (int64_t b = 0; b < blocks; ++b) {
            auto & out = *packed++;
            for (int c = 0; c < 16; ++c) {
                const auto & in = weights[(col + c) * blocks + b];
                out.d[c % 4][c / 4] = in.d;
                for (int g = 0; g < 16; ++g) {
                    out.scales[g][c % 4][c / 4] = in.scales[g];
                    for (int j = 0; j < 16; ++j) {
                        out.qs[g][j / 8][c][j % 8] = q6_k_ime1_quant(in, 16 * g + j);
                    }
                }
            }
        }
    }
}

void gemv_q6_k_q8_k_ime1(int64_t k, float * output, const void * weights,
                        const void * activations, int64_t n) {
    GGML_ASSERT(k > 0 && k % QK_K == 0 && n % 16 == 0);
    const int64_t blocks = k / QK_K;
    const auto * packed = static_cast<const q6_k_ime1_decode_block *>(weights);
    const auto * a = static_cast<const block_q8_K *>(activations);
    for (int64_t col = 0; col < n; col += 16) {
        const auto * b = packed + col / 16 * blocks;
        auto * c = output + col;
        // Scale group dots in INT32 before multiplying the two per-block
        // scales. This preserves the RVV floating-point accumulation order.
        asm volatile(
            "vsetvli t6, zero, e32, m4            \n\t"
            "vmv.v.i v28, 0                       \n\t"
            "mv t0, %[B]                          \n\t"
            "mv t1, %[A]                          \n\t"
            "mv t2, %[K]                          \n\t"
            "Q6_BLOCK%=:                          \n\t"
            "flw f0, 0(t1)                        \n\t"
            "addi t1, t1, %[Q8_OFFSET]            \n\t"
            "li t4, %[SCALES]                     \n\t"
            "add t4, t0, t4                       \n\t"
            "vsetvli t6, zero, e32, m4            \n\t"
            "vmv.v.i v24, 0                       \n\t"
            "li t5, 16                            \n\t"
            "Q6_PAIR%=:                           \n\t"
            "vl4re8.v v8, (t0)                    \n\t"
            "addi t0, t0, 128                     \n\t"
            "vl4re8.v v12, (t0)                   \n\t"
            "addi t0, t0, 128                     \n\t"
            "vsetvli t6, zero, e32, m8            \n\t"
            "vmv.v.i v16, 0                       \n\t"
            "vsetvli t6, zero, e8, mf4            \n\t"
            "vle8.v v0, (t1)                      \n\t"
            "addi t1, t1, 8                       \n\t"
            "vle8.v v1, (t1)                      \n\t"
            "addi t1, t1, 8                       \n\t"
            "vsetvli t6, zero, e8, m1             \n\t"
            "vmadot v16, v0, v8                   \n\t"
            "vmadot v18, v0, v9                   \n\t"
            "vmadot v20, v0, v10                  \n\t"
            "vmadot v22, v0, v11                  \n\t"
            "vmadot v16, v1, v12                  \n\t"
            "vmadot v18, v1, v13                  \n\t"
            "vmadot v20, v1, v14                  \n\t"
            "vmadot v22, v1, v15                  \n\t"
            "vsetvli t6, zero, e32, mf2           \n\t"
            "vlseg4e8.v v0, (t4)                  \n\t"
            "addi t4, t4, 16                      \n\t"
            "vsext.vf4 v8, v0                     \n\t"
            "vsext.vf4 v9, v1                     \n\t"
            "vsext.vf4 v10, v2                    \n\t"
            "vsext.vf4 v11, v3                    \n\t"
            "vmacc.vv v24, v8, v16                \n\t"
            "vmacc.vv v25, v9, v18                \n\t"
            "vmacc.vv v26, v10, v20               \n\t"
            "vmacc.vv v27, v11, v22               \n\t"
            "addi t5, t5, -1                      \n\t"
            "bnez t5, Q6_PAIR%=                   \n\t"
            "vsetvli t6, zero, e16, mf4           \n\t"
            "vlseg4e16.v v0, (t4)                 \n\t"
            "vfwcvt.f.f.v v4, v0                  \n\t"
            "vfwcvt.f.f.v v5, v1                  \n\t"
            "vfwcvt.f.f.v v6, v2                  \n\t"
            "vfwcvt.f.f.v v7, v3                  \n\t"
            "vsetvli t6, zero, e32, mf2           \n\t"
            "vfmul.vf v4, v4, f0                  \n\t"
            "vfcvt.f.x.v v24, v24                 \n\t"
            "vfmacc.vv v28, v24, v4               \n\t"
            "vfmul.vf v5, v5, f0                  \n\t"
            "vfcvt.f.x.v v25, v25                 \n\t"
            "vfmacc.vv v29, v25, v5               \n\t"
            "vfmul.vf v6, v6, f0                  \n\t"
            "vfcvt.f.x.v v26, v26                 \n\t"
            "vfmacc.vv v30, v26, v6               \n\t"
            "vfmul.vf v7, v7, f0                  \n\t"
            "vfcvt.f.x.v v27, v27                 \n\t"
            "vfmacc.vv v31, v27, v7               \n\t"
            "addi t1, t1, %[Q8_SUMS]              \n\t"
            "addi t0, t4, %[D_BYTES]                      \n\t"
            "addi t2, t2, -1                      \n\t"
            "bnez t2, Q6_BLOCK%=                  \n\t"
            "vse32.v v28, (%[C])                  \n\t"
            "addi t3, %[C], 16                    \n\t"
            "vse32.v v29, (t3)                    \n\t"
            "addi t3, %[C], 32                    \n\t"
            "vse32.v v30, (t3)                    \n\t"
            "addi t3, %[C], 48                    \n\t"
            "vse32.v v31, (t3)                    \n\t"
            :
            : [B] "r"(b), [A] "r"(a), [C] "r"(c), [K] "r"(blocks),
              [SCALES] "i"(offsetof(q6_k_ime1_decode_block, scales)), [Q8_OFFSET] "i"(offsetof(block_q8_K, qs)),
              [Q8_SUMS] "i"(sizeof(a->bsums)), [D_BYTES] "i"(sizeof(b->d))
            : "cc", "memory", "f0", "t0", "t1", "t2", "t3", "t4", "t5", "t6",
              "v0", "v1", "v2", "v3", "v4", "v5", "v6", "v7",
              "v8", "v9", "v10", "v11", "v12", "v13", "v14", "v15",
              "v16", "v17", "v18", "v19", "v20", "v21", "v22", "v23",
              "v24", "v25", "v26", "v27", "v28", "v29", "v30", "v31");
    }
}

size_t gemm_kernel_i8q4_k_decode(size_t blk_len, const uint8_t * quant_a_ptr,
                               const uint8_t * quant_b_data, const uint8_t * quant_b_zp,
                               float * c_ptr, size_t count_m, size_t count_n,
                               size_t k_blks, size_t ldc) {
    GGML_ASSERT(blk_len == 32 && count_m == 1);
    GGML_UNUSED(quant_b_zp);
    SQ4BitGemmM1Kernel_CompInt8_ScaleFp16_Impl<false, true, false>(
        blk_len, quant_a_ptr, quant_b_data, c_ptr, count_n, k_blks, ldc);
    return 1;
}

size_t gemm_kernel_i8i4(size_t          blk_len,
                        const uint8_t * quant_a_ptr,
                        const uint8_t * quant_b_data,
                        const uint8_t * quant_b_zp,
                        float *         c_ptr,
                        size_t          count_m,
                        size_t          count_n,
                        size_t          k_blks,
                        size_t          ldc) {
    if (count_m >= 4) {
        if (quant_b_zp != nullptr) {
            SQ4BitGemmM4Kernel_CompInt8_ScaleFp16_Impl<true>(blk_len, quant_a_ptr, quant_b_data, c_ptr, count_n, k_blks,
                                                             ldc);
        } else {
            SQ4BitGemmM4Kernel_CompInt8_ScaleFp16_Impl<false>(blk_len, quant_a_ptr, quant_b_data, c_ptr, count_n,
                                                              k_blks, ldc);
        }
        return 4;
    } else {
        if (quant_b_zp != nullptr) {
            SQ4BitGemmM1Kernel_CompInt8_ScaleFp16_Impl<true>(blk_len, quant_a_ptr, quant_b_data, c_ptr, count_n, k_blks,
                                                             ldc);
        } else {
            SQ4BitGemmM1Kernel_CompInt8_ScaleFp16_Impl<false>(blk_len, quant_a_ptr, quant_b_data, c_ptr, count_n,
                                                              k_blks, ldc);
        }
        return 1;
    }
}

size_t gemm_kernel_i8q4_k(size_t blk_len, const uint8_t * quant_a_ptr,
                        const uint8_t * quant_b_data, const uint8_t * /* quant_b_zp */,
                        float * c_ptr, size_t count_m, size_t count_n,
                        size_t k_blks, size_t ldc) {
    GGML_ASSERT(blk_len == 32 && k_blks > 0 && count_m > 0);
    const size_t rows = count_m >= 4 ? 4 : 1;
    if (rows == 4) {
        SQ4BitGemmM4Kernel_CompInt8_ScaleFp16_Impl<false, true>(
            blk_len, quant_a_ptr, quant_b_data, c_ptr, count_n, k_blks, ldc);
    } else {
        SQ4BitGemmM1Kernel_CompInt8_ScaleFp16_Impl<false, true>(
            blk_len, quant_a_ptr, quant_b_data, c_ptr, count_n, k_blks, ldc);
    }
    // Affine correction is fused into the IME1 block loop above.
    return rows;
}
}  // namespace ime1
}  // namespace spacemit_kernels
